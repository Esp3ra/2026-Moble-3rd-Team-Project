using System.Text.Json;
using System.Text.Json.Serialization;

namespace MyCobotControl;

internal static class Wire
{
    internal static readonly JsonSerializerOptions Json = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower,
        PropertyNameCaseInsensitive = true,
        WriteIndented = false
    };
}

internal sealed class RobotState
{
    public bool Connected { get; set; }
    public bool Simulated { get; set; }
    public double[]? Angles { get; set; }
    public double[]? Coords { get; set; }
    public double[]? Temps { get; set; }
    public JsonElement ServoStatus { get; set; }
    public int? Error { get; set; }
    public double? Gripper { get; set; }
    public int? Moving { get; set; }
    public string Torque { get; set; } = "상태 미확인";
    public bool BodyLiftPending { get; set; }
    public bool Busy { get; set; }
}

internal sealed class PoseItem
{
    public string Id { get; set; } = "";
    public string Name { get; set; } = "";
    public double[] Angles { get; set; } = [];
    public double[]? Coords { get; set; }
    public double? Gripper { get; set; }
    public string? Purpose { get; set; }
    public bool NeedsReteach { get; set; }
    public bool Simulated { get; set; }
    [JsonIgnore] public string Condition => NeedsReteach ? "재설정 필요" : "저장됨";
    public override string ToString() => Name + (NeedsReteach ? " [재설정 필요]" : "");
}

internal sealed class SequenceStep
{
    public string Kind { get; set; } = "pose";
    public string Label { get; set; } = "위치 이동";
    public string? PoseId { get; set; }
    public double Value { get; set; }
}

internal sealed class SequenceDocument
{
    public int Version { get; set; } = 1;
    public int Speed { get; set; } = 25;
    public int Cycles { get; set; } = 1;
    public List<SequenceStep> Steps { get; set; } = [];
}
