using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;

static class Program
{
    static void Main()
    {
        var regions = new[] {
            new RectangleF(.4f, 0, .2f, .25f),
            new RectangleF(.7f, .3f, .25f, .4f),
            new RectangleF(.05f, .3f, .25f, .4f),
        };
        var expected = new[] { "H1", "L1", "R1" };
        var classes = File.ReadAllLines(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "classes.txt"));
        var empty = new[] { Frame("a", null), Frame("b", null), Frame("c", null) };
        var matching = new[] { Frame("a", .92f), Frame("b", .93f), Frame("c", .94f) };
        var weak = new[] { Frame("a", .32f), Frame("b", .41f), Frame("c", null) };
        var unstable = new[] { Frame("a", .91f), Frame("b", null), Frame("c", .93f) };

        Expect(InspectionEngine.Evaluate(matching, regions, expected, classes, true).verdict == "PASS", "matching parts");
        var wrong = InspectionEngine.Evaluate(matching, regions, new[] { "H1", "L2", "R1" }, classes, true);
        Expect(wrong.verdict == "MISMATCH" && wrong.defects.Count == 1 &&
            wrong.defects[0].reason == "WRONG_PART" && wrong.defects[0].observed_id == "L1", "wrong left part");
        var waiting = InspectionEngine.Evaluate(empty, regions, expected, classes, false);
        Expect(waiting.verdict == "INDETERMINATE" &&
            waiting.observations["left"].Hold == ObservationHold.VisibilityUnconfirmed, "empty region without confirmation");
        var missing = InspectionEngine.Evaluate(empty, regions, expected, classes, true);
        Expect(missing.verdict == "PART_MISSING" && missing.defects.Count == 1 &&
            missing.defects[0].slot == "left", "confirmed left part missing");
        var repeated = new[] { empty[0], empty[0], empty[0] };
        Expect(InspectionEngine.Evaluate(repeated, regions, expected, classes, true)
            .observations["left"].Hold == ObservationHold.InsufficientFrames, "repeated frames");
        Expect(InspectionEngine.Evaluate(weak, regions, expected, classes, true)
            .observations["left"].Hold == ObservationHold.WeakSignal, "weak detection");
        Expect(InspectionEngine.Evaluate(unstable, regions, expected, classes, true)
            .observations["left"].Hold == ObservationHold.UnstableSignal, "unstable detection");
        var combined = InspectionEngine.Evaluate(empty, regions, new[] { "H2", "L1", "R1" }, classes, true);
        Expect(combined.verdict == "PART_MISSING" && combined.defects.Count == 2, "both defect types reported");
        var noFrame = InspectionEngine.CaptureFailure(expected, 0);
        Expect(noFrame.verdict == "INDETERMINATE" && noFrame.reasons.Count == 1 &&
            noFrame.reasons[0] == "NO_FRAME" && noFrame.frame_count == 0, "capture without frames");
        var incomplete = InspectionEngine.CaptureFailure(expected, 2);
        Expect(incomplete.verdict == "INDETERMINATE" && incomplete.reasons.Count == 1 &&
            incomplete.reasons[0] == "INSUFFICIENT_FRAMES" && incomplete.frame_count == 2, "capture with missing frames");
        Expect(incomplete.expected["left"] == "L1" && incomplete.defects.Count == 0 &&
            incomplete.observations["left"].observation == "UNKNOWN", "incomplete capture retains order and unknown observation");
        CheckEmptyReference(regions, expected, classes);
        CheckPatchSignature();
        CheckRotationGeometry();
        Console.WriteLine("Inspection smoke tests passed.");
    }

    static void CheckEmptyReference(RectangleF[] regions, string[] expected, string[] classes)
    {
        var usable = new EmptyReference { Usable = new[] { true, true, true } };
        // A shifted body edge changes a thin band of cells (field test: 7-8%); still an empty slot.
        var near = new[] { Frame("a", null, .03), Frame("b", null, .08), Frame("c", null, .15) };
        var missing = InspectionEngine.Evaluate(near, regions, expected, classes, false, usable);
        Expect(missing.verdict == "PART_MISSING" && missing.defects.Count == 1 && missing.defects[0].slot == "left" &&
            missing.empty_evidence["left"].matched && missing.empty_evidence["left"].max_changed_cells == .15 &&
            missing.empty_evidence["left"].max_colored == 0, "empty reference confirms missing left part");
        Expect(!missing.empty_evidence["head"].matched && missing.empty_evidence["head"].usable, "seen slot keeps evidence unmatched");

        // Large change without colour (e.g. the white gripper covering the slot) stays unknown.
        var occluded = new[] { Frame("a", null, .03), Frame("b", null, .40), Frame("c", null, .04) };
        var held = InspectionEngine.Evaluate(occluded, regions, expected, classes, false, usable);
        Expect(held.verdict == "INDETERMINATE" && held.observations["left"].observation == "UNKNOWN" &&
            held.observations["left"].Hold == ObservationHold.NotEmptyLike && !held.empty_evidence["left"].matched,
            "occluded or changed slot stays unknown");

        // Part colour without a detection (e.g. a part YOLO missed) stays unknown.
        var tinted = new[] { Frame("a", null, .02, .30), Frame("b", null, .02, .30), Frame("c", null, .02, .30) };
        Expect(InspectionEngine.Evaluate(tinted, regions, expected, classes, false, usable)
            .observations["left"].Hold == ObservationHold.NotEmptyLike, "coloured slot without detection stays unknown");
        var speck = new[] { Frame("a", null, .02, .0099), Frame("b", null, .02, .01), Frame("c", null, .02, 0) };
        Expect(InspectionEngine.Evaluate(speck, regions, expected, classes, false, usable)
            .observations["left"].observation == "UNKNOWN", "colour share at the limit is not empty");

        // Preserve decision precision on the wire: 249/25000 is below 1%, 250/25000 is not.
        var boundaryPixels = new byte[200 * 125 * 3];
        for (int i = 0; i < boundaryPixels.Length; i++) boundaryPixels[i] = 90;
        for (int i = 0; i < 249; i++) {
            boundaryPixels[i * 3] = boundaryPixels[i * 3 + 1] = 20;
            boundaryPixels[i * 3 + 2] = 220;
        }
        double belowLimit = SlotPatch.ColoredShare(boundaryPixels, 200 * 3, new Rectangle(0, 0, 200, 125));
        Expect(belowLimit == 249.0 / 25000, "249 coloured pixels in the 200x125 ROI");
        var boundary = new[] { Frame("a", null, .02, belowLimit),
            Frame("b", null, .02, belowLimit), Frame("c", null, .02, belowLimit) };
        var precise = InspectionEngine.Evaluate(boundary, regions, expected, classes, false, usable);
        Expect(precise.observations["left"].observation == "MISSING" &&
            precise.empty_evidence["left"].max_colored == 249.0 / 25000,
            "below-limit colour evidence keeps its original precision");
        boundaryPixels[249 * 3] = boundaryPixels[249 * 3 + 1] = 20;
        boundaryPixels[249 * 3 + 2] = 220;
        double atLimit = SlotPatch.ColoredShare(boundaryPixels, 200 * 3, new Rectangle(0, 0, 200, 125));
        Expect(atLimit == 250.0 / 25000, "250 coloured pixels reach exactly 1%");
        foreach (var frame in boundary) frame.Colored[1] = atLimit;
        Expect(InspectionEngine.Evaluate(boundary, regions, expected, classes, false, usable)
            .observations["left"].observation == "UNKNOWN", "exactly 1% does not confirm missing");

        var unusable = new EmptyReference { Usable = new[] { true, false, true } };
        Expect(InspectionEngine.Evaluate(near, regions, expected, classes, true, unusable)
            .observations["left"].Hold == ObservationHold.EmptyReferenceUnusable, "empty photo with a part cannot confirm");

        var repeated = new[] { near[0], near[0], near[0] };
        Expect(InspectionEngine.Evaluate(repeated, regions, expected, classes, false, usable)
            .observations["left"].Hold == ObservationHold.InsufficientFrames, "three copies of one frame are not enough");
        var two = new[] { near[0], near[1] };
        Expect(InspectionEngine.Evaluate(two, regions, expected, classes, false, usable).verdict == "INDETERMINATE",
            "two frames cannot confirm missing");
        var unmeasured = new[] { Frame("a", null, .02, Double.NaN), Frame("b", null, .02), Frame("c", null, .02) };
        var noColour = InspectionEngine.Evaluate(unmeasured, regions, expected, classes, false, usable);
        Expect(noColour.observations["left"].observation == "UNKNOWN" && noColour.empty_evidence["left"].max_colored == null,
            "unmeasured colour is neither evidence nor missing");
        Expect(InspectionEngine.Evaluate(new[] { Frame("a", .92f, .02), Frame("b", .93f, .02), Frame("c", .94f, .02) },
            regions, expected, classes, false, usable).verdict == "PASS", "detected part wins over empty-like patch");
    }

    static void CheckPatchSignature()
    {
        const int width = 70, height = 40, stride = width * 3 + 2;
        var pixels = new byte[stride * height];
        for (int y = 0; y < height; y++)
            for (int x = 0; x < width; x++)
            {
                int at = y * stride + x * 3;
                pixels[at] = (byte)(x * 3); pixels[at + 1] = (byte)(y * 5); pixels[at + 2] = 200;
            }
        var box = SlotPatch.PixelBox(RectangleF.FromLTRB(.105f, .11f, .895f, .94f), new Size(width, height));
        Expect(box == Rectangle.FromLTRB(7, 4, 63, 38), "pixel box rounding");
        var first = SlotPatch.Signature(pixels, stride, box);
        Expect(first.Length == 32 * 32 * 3 && Near(first[2], 200), "patch size and constant channel");
        Expect(SlotPatch.Distance(first, first) == 0, "identical patches");
        var brighter = (byte[])pixels.Clone();
        for (int y = 0; y < height; y++)
            for (int x = 0; x < width; x++) brighter[y * stride + x * 3 + 2] = 210;
        Expect(Math.Abs(SlotPatch.Distance(first, SlotPatch.Signature(brighter, stride, box)) - 10.0 / 3) < 1e-4, "channel shift distance");
        var shifted = (float[])first.Clone();
        for (int cell = 0; cell < 32 * 4; cell++)  // 4 of 32 rows: 12.5% of cells, mean change 31 > 30
            for (int channel = 0; channel < 3; channel++) shifted[cell * 3 + channel] += 31;
        Expect(Math.Abs(SlotPatch.ChangedCells(first, shifted) - 0.125) < 1e-9, "changed cell share");
        Expect(SlotPatch.ChangedCells(first, first) == 0, "no changed cells");
        // pixels: B=x*3, G=y*5, R=200 -> saturated where B and G are low.
        var grey = new byte[stride * height];
        for (int i = 0; i < grey.Length; i++) grey[i] = 128;
        Expect(SlotPatch.ColoredShare(grey, stride, box) == 0, "grey has no part colour");
        var blue = (byte[])grey.Clone();
        for (int y = 4; y < 38; y++) for (int x = 7; x < 35; x++) { int at = y * stride + x * 3; blue[at] = 220; blue[at + 1] = 60; blue[at + 2] = 20; }
        Expect(Math.Abs(SlotPatch.ColoredShare(blue, stride, box) - 0.5) < 1e-9, "half the box is part-coloured");
        var dark = (byte[])blue.Clone();
        for (int i = 0; i < dark.Length; i++) dark[i] = (byte)(dark[i] / 4);
        Expect(SlotPatch.ColoredShare(dark, stride, box) == 0, "dark pixels are not part colour");
        var tiny = SlotPatch.Signature(pixels, stride, new Rectangle(0, 0, 24, 40));
        Expect(tiny == null, "a narrow ROI disables only its empty patch comparison");
        Expect(Double.IsNaN(SlotPatch.Distance(tiny, first)) &&
            Double.IsNaN(SlotPatch.ChangedCells(first, tiny)), "unmeasurable patch is not empty evidence");
        var smallRegions = new[] { RectangleF.FromLTRB(0, 0, .1f, .1f),
            RectangleF.FromLTRB(.2f, .2f, .2375f, .28333334f), RectangleF.FromLTRB(.6f, .2f, .8f, .5f) };
        InspectionEngine.ValidateRegions(smallRegions);
        var usable = new EmptyReference { Usable = new[] { true, false, true } };
        var frames = new[] { Frame("small-a", null, .01), Frame("small-b", null, .01), Frame("small-c", null, .01) };
        foreach (var frame in frames) {
            frame.Hits = new List<Detection>();
            frame.EmptyDistance = new[] { 0.0, Double.NaN, 0.0 };
            frame.EmptyChanged = new[] { 0.0, Double.NaN, 0.0 };
            frame.Colored = new double[3];
        }
        var result = InspectionEngine.Evaluate(frames, smallRegions, new[] { "H1", "L1", "R1" },
            File.ReadAllLines(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "classes.txt")), false, usable);
        Expect(result.observations["left"].observation == "UNKNOWN" &&
            result.observations["head"].observation == "MISSING" &&
            result.observations["right"].observation == "MISSING", "small slot does not discard other slots");
        foreach (var frame in frames) frame.Hits.Add(new Detection { ClassId = 2, Score = .95f,
            Box = new RectangleF(frame.Size.Width * .21f, frame.Size.Height * .21f, 1, 1) });
        Expect(InspectionEngine.Evaluate(frames, smallRegions, new[] { "H1", "L1", "R1" },
            File.ReadAllLines(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "classes.txt")), false, usable).observations["left"].observation == "SEEN",
            "small ROI still allows YOLO detection");
    }

    static void CheckRotationGeometry()
    {
        var source = new SizeF(40, 24);
        var box = RectangleF.FromLTRB(5, 3, 12, 10);
        // Same rectangle seen after rotating the 40x24 source clockwise (verified against OpenCV rotation).
        var rotated = new Dictionary<int, RectangleF> {
            { 0, RectangleF.FromLTRB(5, 3, 12, 10) },
            { 90, RectangleF.FromLTRB(14, 5, 21, 12) },
            { 180, RectangleF.FromLTRB(28, 14, 35, 21) },
            { 270, RectangleF.FromLTRB(3, 28, 10, 35) },
        };
        foreach (var pair in rotated)
        {
            Expect(FrameGeometry.ToRotated(box, pair.Key, source) == pair.Value, "rotate source box " + pair.Key);
            Expect(FrameGeometry.ToSource(pair.Value, pair.Key, source) == box, "map rotated box back " + pair.Key);
        }
        Expect(FrameGeometry.RotatedSize(new Size(1920, 1080), 90) == new Size(1080, 1920), "rotated frame size");
        var shown = RectangleF.FromLTRB(.1f, .2f, .3f, .4f);
        var mapped = FrameGeometry.ToSource(shown, 90, new SizeF(1, 1));
        Expect(Near(mapped.Left, .2f) && Near(mapped.Top, .7f) && Near(mapped.Right, .4f) && Near(mapped.Bottom, .9f), "normalized display region");
        try { FrameGeometry.ParseRotation("45"); Expect(false, "invalid rotation accepted"); }
        catch (ArgumentException) { }
    }

    static InspectionFrame Frame(string id, float? leftScore, double leftChanged, double leftColored = 0)
    {
        var frame = Frame(id, leftScore);
        frame.EmptyDistance = new[] { 60.0, 10.0, 55.0 };
        frame.EmptyChanged = new[] { .5, leftChanged, .4 };
        frame.Colored = new[] { .35, leftColored, .25 };
        return frame;
    }

    static InspectionFrame Frame(string id, float? leftScore)
    {
        var hits = new List<Detection> {
            new Detection { ClassId = 0, Score = .94f, Box = new RectangleF(45, 5, 10, 10) },
            new Detection { ClassId = 3, Score = .94f, Box = new RectangleF(15, 45, 10, 10) },
        };
        if (leftScore.HasValue)
            hits.Add(new Detection { ClassId = 2, Score = leftScore.Value, Box = new RectangleF(75, 45, 10, 10) });
        return new InspectionFrame { Size = new Size(100, 100), Fingerprint = id, Hits = hits };
    }

    static bool Near(float actual, float expected) { return Math.Abs(actual - expected) < 1e-5f; }

    static void Expect(bool condition, string description)
    {
        if (!condition) throw new InvalidOperationException(description);
    }
}
