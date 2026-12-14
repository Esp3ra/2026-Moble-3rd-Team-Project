using System;
using System.Collections.Generic;
using System.Drawing;
using System.Linq;

class Detection
{
    public int ClassId;
    public float Score;
    public RectangleF Box;
}

static class InspectionEngine
{
    public const int MinimumFrames = 3;
    public const float SeenThreshold = 0.60f;
    public const int PatchSize = 32;
    /// <summary>A 32x32 patch cell counts as changed when its mean BGR difference to the empty photo exceeds this.</summary>
    public const double CellChangeThreshold = 30.0;
    /// <summary>
    /// At most this share of cells may differ from the empty photo. A slightly shifted or tilted body edge
    /// changes a thin band (measured 7-8%); a part or an occluding object changes far more (measured 29-58%).
    /// </summary>
    public const double ChangedCellsLimit = 0.15;
    /// <summary>
    /// Parts are strongly coloured (lime, yellow, blue, orange, red); body, background and pallet are not.
    /// An empty slot must have fewer coloured pixels than this share (measured empty ≤0.2%, parts 24-39%).
    /// </summary>
    public const double ColoredLimit = 0.01;
    public const int ColorSaturationMin = 90;
    public const int ColorValueMin = 60;
    public static readonly string[] Slots = { "head", "left", "right" };
    public static readonly string[] SlotNames = { "머리", "왼팔", "오른팔" };
    public static readonly string[][] Choices = {
        new[] { "H1", "H2" }, new[] { "L1", "L2", "L3" }, new[] { "R1", "R2", "R3" }
    };
    static readonly Dictionary<string, string> Codes = new Dictionary<string, string> {
        { "lime_dual_camera_head", "H1" }, { "yellow_infrared_monoeye_head", "H2" },
        { "left_blue_gripper_arm", "L1" }, { "right_blue_gripper_arm", "R1" },
        { "left_orange_welding_arm", "L2" }, { "right_orange_welding_arm", "R2" },
        { "left_red_fastening_arm", "L3" }, { "right_red_fastening_arm", "R3" }
    };

    public static string[] MapClasses(string[] names)
    {
        if (names.Length != Codes.Count || names.Distinct().Count() != Codes.Count || names.Any(name => !Codes.ContainsKey(name)))
            throw new ArgumentException("기존 8개 클래스 이름을 가진 model\\classes.txt가 필요합니다.");
        return names.Select(name => Codes[name]).ToArray();
    }

    public static void ValidateRegions(IList<RectangleF> regions)
    {
        if (regions.Count != Slots.Length)
            throw new ArgumentException("머리·로봇 기준 왼팔·오른팔 영역을 순서대로 지정하세요.");
        for (int i = 0; i < regions.Count; i++)
        {
            var area = regions[i];
            if (!(area.Left >= 0 && area.Top >= 0 && area.Right <= 1 && area.Bottom <= 1 &&
                  area.Width > 0 && area.Height > 0))
                throw new ArgumentException(SlotNames[i] + " 영역은 영상 안에 있어야 합니다.");
            for (int j = 0; j < i; j++)
                if (area.IntersectsWith(regions[j]))
                    throw new ArgumentException("검사 영역은 서로 겹칠 수 없습니다.");
        }
    }

    static double? MaxOrNull(IEnumerable<double> values, int count, int? digits = null)
    {
        var known = values.Where(value => !Double.IsNaN(value)).ToArray();
        if (known.Length != count || known.Length == 0) return null;
        return digits.HasValue ? Math.Round(known.Max(), digits.Value) : known.Max();
    }

    public static InspectionResult CaptureFailure(string[] expected, int frameCount)
    {
        var result = new InspectionResult(expected, frameCount) { verdict = "INDETERMINATE" };
        var hold = frameCount == 0 ? ObservationHold.NoFrame : ObservationHold.InsufficientFrames;
        result.reasons.Add(frameCount == 0 ? "NO_FRAME" : "INSUFFICIENT_FRAMES");
        foreach (string slot in Slots)
            result.observations.Add(slot, new PartObservation { observation = "UNKNOWN", Hold = hold });
        return result;
    }

    public static InspectionResult Evaluate(
        IList<InspectionFrame> frames, IList<RectangleF> regions, string[] expected,
        string[] classNames, bool visibilityConfirmed)
    {
        return Evaluate(frames, regions, expected, classNames, visibilityConfirmed, null);
    }

    /// <summary>
    /// MISSING needs three distinct frames without any detection in the slot and, when an empty-slot
    /// reference is given, every frame's slot patch must match that reference. Anything else stays UNKNOWN.
    /// </summary>
    public static InspectionResult Evaluate(
        IList<InspectionFrame> frames, IList<RectangleF> regions, string[] expected,
        string[] classNames, bool visibilityConfirmed, EmptyReference empty)
    {
        ValidateRegions(regions);
        if (expected.Length != Slots.Length || expected.Where((code, index) => !Choices[index].Contains(code)).Any())
            throw new ArgumentException("주문 부품 코드를 확인하세요.");
        var codes = MapClasses(classNames);
        if (frames.Any(frame => frame.Size.Width <= 0 || frame.Size.Height <= 0 ||
                                frame.Size != frames[0].Size || String.IsNullOrEmpty(frame.Fingerprint)))
            throw new ArgumentException("프레임 크기와 식별값을 확인하세요.");
        bool enoughDistinctFrames =
            frames.Select(frame => frame.Fingerprint).Distinct().Count() >= MinimumFrames;
        if (empty != null && (empty.Usable == null || empty.Usable.Length != Slots.Length ||
                              frames.Any(frame => frame.EmptyDistance == null || frame.EmptyDistance.Length != Slots.Length ||
                                                  frame.EmptyChanged == null || frame.EmptyChanged.Length != Slots.Length ||
                                                  frame.Colored == null || frame.Colored.Length != Slots.Length)))
            throw new ArgumentException("빈 슬롯 기준 비교값이 모든 프레임에 필요합니다.");
        var result = new InspectionResult(expected, frames.Count);
        if (empty != null) result.empty_evidence = new Dictionary<string, EmptyEvidence>();

        for (int i = 0; i < Slots.Length; i++)
        {
            var region = regions[i];
            string slot = Slots[i];
            var evidence = frames.Select(frame => frame.Hits.Where(hit =>
                region.Contains(
                    (hit.Box.Left + hit.Box.Width / 2) / frame.Size.Width,
                    (hit.Box.Top + hit.Box.Height / 2) / frame.Size.Height
                )).ToArray()).ToArray();
            var strong = evidence.Select(hits => hits.Where(hit => hit.Score >= SeenThreshold)
                .Select(hit => hit.ClassId).Distinct().ToArray()).ToArray();
            var observed = new PartObservation { observation = "UNKNOWN" };
            if (strong.Length > 0 && strong[0].Length == 1 &&
                strong.All(group => group.Length == 1 && group[0] == strong[0][0]))
            {
                int id = strong[0][0];
                observed.observation = "SEEN";
                observed.observed_id = codes[id];
                observed.confidence = Math.Round(evidence.Min(hits =>
                    hits.Where(hit => hit.ClassId == id).Max(hit => (double)hit.Score)), 4);
            }
            else if (frames.Count == 0)
            {
                observed.Hold = ObservationHold.NoFrame;
            }
            else if (evidence.All(hits => hits.Length == 0))
            {
                if (!enoughDistinctFrames) observed.Hold = ObservationHold.InsufficientFrames;
                else if (empty != null)
                {
                    if (!empty.Usable[i]) observed.Hold = ObservationHold.EmptyReferenceUnusable;
                    else if (frames.All(frame => frame.EmptyChanged[i] <= ChangedCellsLimit && frame.Colored[i] < ColoredLimit))
                        observed.observation = "MISSING";
                    else observed.Hold = ObservationHold.NotEmptyLike;
                }
                else if (visibilityConfirmed) observed.observation = "MISSING";
                else observed.Hold = ObservationHold.VisibilityUnconfirmed;
            }
            else if (strong.All(group => group.Length == 0))
            {
                observed.Hold = ObservationHold.WeakSignal;
                observed.PeakScore = evidence.SelectMany(hits => hits).Max(hit => hit.Score);
            }
            else
            {
                observed.Hold = ObservationHold.UnstableSignal;
            }
            result.observations.Add(slot, observed);
            if (empty != null)
            {
                result.empty_evidence.Add(slot, new EmptyEvidence {
                    usable = empty.Usable[i],
                    matched = observed.observation == "MISSING",
                    max_distance = MaxOrNull(frames.Select(frame => frame.EmptyDistance[i]), frames.Count, 3),
                    max_changed_cells = MaxOrNull(frames.Select(frame => frame.EmptyChanged[i]), frames.Count),
                    max_colored = MaxOrNull(frames.Select(frame => frame.Colored[i]), frames.Count),
                });
            }

            string reason = null;
            if (observed.observation == "MISSING") reason = "PART_MISSING";
            else if (observed.observation == "SEEN" && expected[i] != observed.observed_id)
                reason = "WRONG_PART";
            if (reason != null)
                result.defects.Add(new PartDefect {
                    slot = slot, reason = reason, expected_id = expected[i], observed_id = observed.observed_id,
                });
        }

        result.reasons.AddRange(result.defects.Select(defect => defect.reason).Distinct());
        if (frames.Count == 0) result.reasons.Add("NO_FRAME");
        else if (result.observations.Values.Any(value => value.observation == "UNKNOWN"))
            result.reasons.Add("LOW_CONFIDENCE");
        if (result.reasons.Contains("PART_MISSING")) result.verdict = "PART_MISSING";
        else if (result.reasons.Contains("WRONG_PART")) result.verdict = "MISMATCH";
        else result.verdict = result.reasons.Count == 0 ? "PASS" : "INDETERMINATE";
        return result;
    }
}

sealed class InspectionFrame
{
    public Size Size;
    public string Fingerprint;
    public List<Detection> Hits;
    /// <summary>Per-slot patch distance to the empty-slot reference (NaN when not measurable).</summary>
    public double[] EmptyDistance;
    /// <summary>Per-slot share (0-1) of 32x32 cells that differ from the empty photo.</summary>
    public double[] EmptyChanged;
    /// <summary>Per-slot share (0-1) of strongly coloured pixels.</summary>
    public double[] Colored;
}

/// <summary>
/// Body-only photo taken at the same CAM1 pose; Usable[i] is false when the slot shows a detection or
/// coloured pixels there (the photo then cannot show what an empty slot looks like).
/// </summary>
sealed class EmptyReference
{
    public bool[] Usable;
}

sealed class EmptyEvidence
{
    public bool usable { get; set; }
    public bool matched { get; set; }
    public double? max_distance { get; set; }
    public double? max_changed_cells { get; set; }
    public double? max_colored { get; set; }
}

static class SlotPatch
{
    /// <summary>Pixel box of a normalized region, matching the Python Box rounding (floor/ceil, clipped).</summary>
    public static Rectangle PixelBox(RectangleF region, Size size)
    {
        int left = Math.Max(0, (int)Math.Floor(region.Left * size.Width));
        int top = Math.Max(0, (int)Math.Floor(region.Top * size.Height));
        int right = Math.Min(size.Width, (int)Math.Ceiling(region.Right * size.Width));
        int bottom = Math.Min(size.Height, (int)Math.Ceiling(region.Bottom * size.Height));
        return Rectangle.FromLTRB(left, top, right, bottom);
    }

    /// <summary>
    /// Area-averaged 32x32 BGR patch of a 24-bit BGR pixel buffer (stride bytes per row).
    /// Each output cell averages the source pixels whose index falls in [floor(k*n/32), floor((k+1)*n/32)).
    /// Returns null when the ROI cannot supply a pixel for every cell; YOLO still evaluates that slot.
    /// </summary>
    public static float[] Signature(byte[] bgr, int stride, Rectangle box)
    {
        if (box.Width < PatchCells || box.Height < PatchCells)
            return null;
        var patch = new float[PatchCells * PatchCells * 3];
        for (int cy = 0; cy < PatchCells; cy++)
        {
            int y0 = box.Top + cy * box.Height / PatchCells, y1 = box.Top + (cy + 1) * box.Height / PatchCells;
            for (int cx = 0; cx < PatchCells; cx++)
            {
                int x0 = box.Left + cx * box.Width / PatchCells, x1 = box.Left + (cx + 1) * box.Width / PatchCells;
                double b = 0, g = 0, r = 0;
                for (int y = y0; y < y1; y++)
                {
                    int row = y * stride;
                    for (int x = x0; x < x1; x++)
                    {
                        int at = row + x * 3;
                        b += bgr[at]; g += bgr[at + 1]; r += bgr[at + 2];
                    }
                }
                double count = (double)(y1 - y0) * (x1 - x0);
                int cell = (cy * PatchCells + cx) * 3;
                patch[cell] = (float)(b / count); patch[cell + 1] = (float)(g / count); patch[cell + 2] = (float)(r / count);
            }
        }
        return patch;
    }

    /// <summary>Share of 32x32 cells whose mean BGR difference exceeds the cell threshold.</summary>
    public static double ChangedCells(float[] first, float[] second)
    {
        if (first == null || second == null) return Double.NaN;
        if (first.Length != second.Length) throw new ArgumentException("패치 크기가 다릅니다.");
        int changed = 0, cells = first.Length / 3;
        for (int cell = 0; cell < cells; cell++)
        {
            int at = cell * 3;
            double delta = (Math.Abs(first[at] - second[at]) + Math.Abs(first[at + 1] - second[at + 1]) +
                            Math.Abs(first[at + 2] - second[at + 2])) / 3.0;
            if (delta > InspectionEngine.CellChangeThreshold) changed++;
        }
        return (double)changed / cells;
    }

    /// <summary>Share of pixels in box whose HSV saturation and value pass the part-colour limits (OpenCV scale 0-255).</summary>
    public static double ColoredShare(byte[] bgr, int stride, Rectangle box)
    {
        long colored = 0, total = 0;
        for (int y = box.Top; y < box.Bottom; y++)
        {
            int row = y * stride;
            for (int x = box.Left; x < box.Right; x++)
            {
                int at = row + x * 3;
                int max = Math.Max(bgr[at], Math.Max(bgr[at + 1], bgr[at + 2]));
                int min = Math.Min(bgr[at], Math.Min(bgr[at + 1], bgr[at + 2]));
                total++;
                if (max > InspectionEngine.ColorValueMin &&
                    255.0 * (max - min) / max > InspectionEngine.ColorSaturationMin) colored++;
            }
        }
        return total == 0 ? Double.NaN : (double)colored / total;
    }

    public static double Distance(float[] first, float[] second)
    {
        if (first == null || second == null) return Double.NaN;
        if (first.Length != second.Length) throw new ArgumentException("패치 크기가 다릅니다.");
        double sum = 0;
        for (int i = 0; i < first.Length; i++) sum += Math.Abs(first[i] - second[i]);
        return sum / first.Length;
    }

    const int PatchCells = InspectionEngine.PatchSize;
}

sealed class PartObservation
{
    public string observation { get; set; }
    public string observed_id { get; set; }
    public double? confidence { get; set; }
    internal ObservationHold Hold;
    internal float PeakScore;
}

enum ObservationHold
{
    None,
    NoFrame,
    InsufficientFrames,
    VisibilityUnconfirmed,
    EmptyReferenceUnusable,
    NotEmptyLike,
    WeakSignal,
    UnstableSignal,
}

sealed class PartDefect
{
    public string slot { get; set; }
    public string reason { get; set; }
    public string expected_id { get; set; }
    public string observed_id { get; set; }
}

sealed class InspectionResult
{
    public InspectionResult(string[] expectedCodes, int frameCount)
    {
        frame_count = frameCount;
        for (int i = 0; i < InspectionEngine.Slots.Length; i++)
            expected.Add(InspectionEngine.Slots[i], expectedCodes[i]);
    }

    public string verdict { get; set; }
    public int frame_count { get; set; }
    public readonly Dictionary<string, string> expected = new Dictionary<string, string>();
    public readonly Dictionary<string, PartObservation> observations = new Dictionary<string, PartObservation>();
    public readonly List<PartDefect> defects = new List<PartDefect>();
    public readonly List<string> reasons = new List<string>();
    /// <summary>Only set when an empty-slot reference was supplied.</summary>
    public Dictionary<string, EmptyEvidence> empty_evidence;

}

/// <summary>
/// Clockwise display rotation of CAM1. Detection runs on the rotated image, while boxes,
/// regions and archived photos stay in the original (source) frame coordinates.
/// </summary>
static class FrameGeometry
{
    public static readonly int[] Rotations = { 0, 90, 180, 270 };

    public static int ParseRotation(string value)
    {
        int rotation;
        if (!Int32.TryParse(value, out rotation) || !Rotations.Contains(rotation))
            throw new ArgumentException("--rotate에는 0, 90, 180, 270 중 하나를 지정하세요.");
        return rotation;
    }

    public static Size RotatedSize(Size source, int rotation)
    {
        return rotation % 180 == 0 ? source : new Size(source.Height, source.Width);
    }

    /// <summary>Maps a rectangle in the clockwise-rotated image back to the source image.</summary>
    public static RectangleF ToSource(RectangleF rotated, int rotation, SizeF source)
    {
        switch (rotation)
        {
            case 0: return rotated;
            case 90: return RectangleF.FromLTRB(rotated.Top, source.Height - rotated.Right, rotated.Bottom, source.Height - rotated.Left);
            case 180: return RectangleF.FromLTRB(source.Width - rotated.Right, source.Height - rotated.Bottom, source.Width - rotated.Left, source.Height - rotated.Top);
            case 270: return RectangleF.FromLTRB(source.Width - rotated.Bottom, rotated.Left, source.Width - rotated.Top, rotated.Right);
            default: throw new ArgumentException("지원하지 않는 회전입니다.");
        }
    }

    /// <summary>Maps a source rectangle into the clockwise-rotated image (inverse of ToSource).</summary>
    public static RectangleF ToRotated(RectangleF source, int rotation, SizeF sourceSize)
    {
        switch (rotation)
        {
            case 0: return source;
            case 90: return RectangleF.FromLTRB(sourceSize.Height - source.Bottom, source.Left, sourceSize.Height - source.Top, source.Right);
            case 180: return RectangleF.FromLTRB(sourceSize.Width - source.Right, sourceSize.Height - source.Bottom, sourceSize.Width - source.Left, sourceSize.Height - source.Top);
            case 270: return RectangleF.FromLTRB(source.Top, sourceSize.Width - source.Right, source.Bottom, sourceSize.Width - source.Left);
            default: throw new ArgumentException("지원하지 않는 회전입니다.");
        }
    }

    public static RectangleF Normalize(RectangleF box, SizeF size)
    {
        return RectangleF.FromLTRB(box.Left / size.Width, box.Top / size.Height, box.Right / size.Width, box.Bottom / size.Height);
    }
}
