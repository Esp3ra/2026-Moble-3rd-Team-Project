using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Web.Script.Serialization;
using System.Windows.Forms;

/// <summary>
/// Marks the head and the robot's left/right arm regions on a saved CAM1 frame.
/// The operator sees the clockwise-rotated view; the file stores source-frame coordinates.
/// </summary>
sealed class RegionEditor : Form
{
    readonly Bitmap source;
    readonly Bitmap view;
    readonly string output;
    readonly int rotation;
    readonly PictureBox picture = new PictureBox { Dock = DockStyle.Fill, SizeMode = PictureBoxSizeMode.Zoom, BackColor = Color.Black };
    readonly Label status = new Label { AutoSize = true, Padding = new Padding(6) };
    readonly Button reset = new Button { Text = "다시 지정", AutoSize = true };
    readonly Button save = new Button { Text = "저장", AutoSize = true, Enabled = false };
    readonly List<RectangleF> marked = new List<RectangleF>();
    Point? dragStart;
    Rectangle dragNow;

    public RegionEditor(string framePath, string outputPath, int rotation)
    {
        using (var loaded = new Bitmap(framePath)) source = new Bitmap(loaded);
        view = (Bitmap)source.Clone();
        if (rotation != 0)
            view.RotateFlip(rotation == 90 ? RotateFlipType.Rotate90FlipNone
                : rotation == 180 ? RotateFlipType.Rotate180FlipNone : RotateFlipType.Rotate270FlipNone);
        output = outputPath;
        this.rotation = rotation;
        Text = "YOLO 검사 영역 지정 · CAM1 " + source.Width + "×" + source.Height + " · 화면 " + rotation + "°";
        WindowState = FormWindowState.Maximized;
        picture.Image = view;
        var bar = new FlowLayoutPanel { Dock = DockStyle.Top, AutoSize = true };
        bar.Controls.AddRange(new Control[] { reset, save, status });
        Controls.Add(picture);
        Controls.Add(bar);
        reset.Click += delegate { marked.Clear(); UpdateState(); picture.Invalidate(); };
        save.Click += delegate { Save(); };
        picture.MouseDown += (s, e) => { if (marked.Count < 3) { dragStart = e.Location; dragNow = Rectangle.Empty; } };
        picture.MouseMove += (s, e) => { if (dragStart.HasValue) { dragNow = Span(dragStart.Value, e.Location); picture.Invalidate(); } };
        picture.MouseUp += (s, e) => Finish(e.Location);
        picture.Paint += DrawRegions;
        UpdateState();
    }

    static Rectangle Span(Point a, Point b)
    {
        return Rectangle.FromLTRB(Math.Min(a.X, b.X), Math.Min(a.Y, b.Y), Math.Max(a.X, b.X), Math.Max(a.Y, b.Y));
    }

    RectangleF ImageArea()
    {
        float scale = Math.Min((float)picture.ClientSize.Width / view.Width, (float)picture.ClientSize.Height / view.Height);
        float w = view.Width * scale, h = view.Height * scale;
        return new RectangleF((picture.ClientSize.Width - w) / 2, (picture.ClientSize.Height - h) / 2, w, h);
    }

    void Finish(Point end)
    {
        if (!dragStart.HasValue) return;
        var area = ImageArea();
        var drawn = RectangleF.Intersect(Span(dragStart.Value, end), area);
        dragStart = null;
        dragNow = Rectangle.Empty;
        // Normalized to the rotated view the operator is looking at.
        var normalized = RectangleF.FromLTRB((drawn.Left - area.Left) / area.Width, (drawn.Top - area.Top) / area.Height,
            (drawn.Right - area.Left) / area.Width, (drawn.Bottom - area.Top) / area.Height);
        if (normalized.Width < .02f || normalized.Height < .02f || marked.Any(region => region.IntersectsWith(normalized)))
            status.Text = "겹치지 않게 " + InspectionEngine.SlotNames[marked.Count] + " 영역을 다시 드래그하세요.";
        else
            marked.Add(normalized);
        UpdateState();
        picture.Invalidate();
    }

    void UpdateState()
    {
        save.Enabled = marked.Count == 3;
        if (marked.Count < 3)
            status.Text = "로봇 기준 " + InspectionEngine.SlotNames[marked.Count] + " 영역을 드래그하세요. (머리 → 왼팔 → 오른팔)";
        else
            status.Text = "세 영역을 확인한 뒤 저장하세요. 저장 위치: " + output;
    }

    void DrawRegions(object sender, PaintEventArgs e)
    {
        var area = ImageArea();
        using (var pen = new Pen(Color.Yellow, 3))
        using (var font = new Font(FontFamily.GenericSansSerif, 14, FontStyle.Bold))
        {
            for (int i = 0; i < marked.Count; i++)
            {
                var r = marked[i];
                var box = new RectangleF(area.Left + r.Left * area.Width, area.Top + r.Top * area.Height, r.Width * area.Width, r.Height * area.Height);
                e.Graphics.DrawRectangle(pen, box.X, box.Y, box.Width, box.Height);
                e.Graphics.DrawString(InspectionEngine.SlotNames[i], font, Brushes.Yellow, box.X + 4, box.Y + 4);
            }
            if (!dragNow.IsEmpty) e.Graphics.DrawRectangle(Pens.Cyan, dragNow);
        }
    }

    void Save()
    {
        var unit = new SizeF(1, 1);
        var regions = marked.Select(r => FrameGeometry.ToSource(r, rotation, unit))
            .Select(r => new[] { Math.Round(r.Left, 6), Math.Round(r.Top, 6), Math.Round(r.Right, 6), Math.Round(r.Bottom, 6) })
            .ToArray();
        InspectionEngine.ValidateRegions(regions.Select(r => RectangleF.FromLTRB((float)r[0], (float)r[1], (float)r[2], (float)r[3])).ToArray());
        var profile = new Dictionary<string, object> {
            { "camera_id", "CAM1" },
            { "coordinate_space", "RAW_NORMALIZED_LTRB" },
            { "frame_size", new[] { source.Width, source.Height } },
            { "display_rotation", rotation },
            { "slots", InspectionEngine.Slots },
            { "regions", regions },
        };
        string folder = Path.GetDirectoryName(Path.GetFullPath(output));
        Directory.CreateDirectory(folder);
        string pending = output + ".pending";
        File.WriteAllText(pending, new JavaScriptSerializer().Serialize(profile));
        if (File.Exists(output)) File.Replace(pending, output, output + ".bak");
        else File.Move(pending, output);
        MessageBox.Show(this, "검사 영역을 저장했습니다. 서버를 다시 시작하지 않아도 다음 검사부터 적용됩니다.\n" + output, "저장 완료");
        Close();
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing) { picture.Image = null; view.Dispose(); source.Dispose(); }
        base.Dispose(disposing);
    }
}
