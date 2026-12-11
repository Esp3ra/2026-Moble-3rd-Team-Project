using RobotFactory.Admin.Services;

namespace RobotFactory.Admin.ViewModels;

public sealed record CycleStatusBadge(string Label, string Status, string Tone = "", string Time = "—");

public sealed partial class DashboardViewModel
{
    private InspectionV1? observedInspection;
    private InspectionV1? previousInspection;

    public string HeaderSummary { get; private set; } = "공정 상태 확인 중";
    public string HeaderConnectionDetail { get; private set; } = "서버·DB 연결 확인 중";
    public string HeaderWarning { get; private set; } = "";

    private HistoryV1? liveInspectionRecovery;
    private HistoryV1? CurrentInspectionRecovery =>
        plantFresh && liveInspectionState == LiveInspectionState.Ready &&
        Plant is { Stage: "INSPECTING" } plant && liveInspection is { } inspection &&
        inspection.CycleId == plant.CycleId && liveInspectionRecovery?.CycleId == plant.CycleId &&
        liveInspectionRecovery.InspectionId == inspection.InspectionId ? liveInspectionRecovery : null;

    public string OperatingModeLabel => IsConveyorTrial ? "컨베이어 시험" : IsSimulation ? "모의 모드" : "실물 모드";

    private string ReadHeaderConnectionDetail()
    {
        var connection = connected ? "서버·DB 연결 정상" :
            plantFresh ? "서버 응답 정상 · 일부 데이터 조회 실패" : "서버·DB 연결 확인 필요";
        return lastConnectedTime is { } received
            ? $"{connection} · 마지막 수신 {received}"
            : connection;
    }

    private void PublishHeaderStatus(bool waiting = false)
    {
        HeaderSummary = waiting ? "공정 상태 확인 중" : ReleaseStatusTitle();
        HeaderConnectionDetail = waiting ? "서버·DB 연결 확인 중" : ReadHeaderConnectionDetail();
        var warning = waiting ? "" : Alert;
        if (warning == "현재 공정 경고 없음")
            warning = "";
        if (!waiting && connected && Plant?.State is ("RUNNING" or "PAUSED") &&
            CurrentInspectionRecovery is { } recovery)
            warning = recovery.Message;
        HeaderWarning = ReleaseWarning(warning);
        Notify(nameof(HeaderSummary));
        Notify(nameof(HeaderConnectionDetail));
        Notify(nameof(HeaderWarning));
    }

    private string ReleaseStatusTitle()
    {
        if (!plantFresh || Plant is not { } plant)
            return "공정 상태 확인 중";
        if (IsConveyorTrial && plant is { Stage: "CLOSED", State: "READY" })
            return "컨베이어 시험 완료";
        if (IsConveyorTrial && plant is { Stage: "PICKING_UP", State: "PAUSED" })
            return "시험 결과 저장 중";
        return plant.State switch
        {
            "NOT_READY" => "설비 준비 대기",
            "PAUSING" => "공정 정지 중",
            "PAUSED" => "공정 일시정지",
            "RESUMING" => "공정 재개 중",
            "RECOVERY_REQUIRED" => "현장 확인 필요",
            _ => plant.Stage switch
            {
                "DISPENSING" => "팔레트 배출 중",
                "WAIT_FEED_QR" => plant.FeedQr?.State switch
                {
                    "UNREADABLE" => "QR 재판독 대기",
                    "SAVE_FAILED" => "주문 연결 저장 대기",
                    "SAVING" => "주문 연결 저장 중",
                    "BOUND" => "주문 연결 완료",
                    _ => "QR 판독·주문 연결 중"
                },
                "TO_ASSEMBLY" => IsConveyorTrial ? "시험 위치로 이송 중" : "조립 위치로 이송 중",
                "ASSEMBLING" => IsConveyorTrial ? "모의 조립 시험 중" :
                    IsSimulation ? "로봇팔 모의 조립 중" : "로봇팔 조립 중",
                "INSPECTING" => CurrentInspectionRecovery is { } recovery
                    ? recovery.Kind == "INSPECTION_RECAPTURE_PENDING" ? "검사 재촬영 중" : "검사 확인 필요"
                    : liveInspectionState switch
                    {
                        LiveInspectionState.ReadFailed => "검사 결과 조회 실패",
                        LiveInspectionState.ReworkPending => "재검사 대기",
                        LiveInspectionState.Ready when liveInspection?.CycleId == plant.CycleId &&
                            liveInspection?.Verdict is not (null or "PASS") => "검사 확인 필요",
                        LiveInspectionState.Ready when liveInspection?.CycleId == plant.CycleId => "검사 완료",
                        _ => "검사 결과 확인 중"
                    },
                "TO_PICKUP" => "AGV 인수 위치로 이송 중",
                "PICKING_UP" => IsConveyorTrial ? "시험 위치 정차 확인 중" :
                    AgvPickupAccepted ? "AGV 인수 중" : "AGV 인수 대기",
                "TO_INSPECTION" => "이전 검사 기록",
                "DELIVERING" => "AGV 배송 중",
                "UNLOADING" => "AGV 하역 중",
                "RETURNING" => "AGV 복귀 중",
                _ => ShowingLastCompletion ? "작업 완료 · 다음 주문 대기" : "생산 대기"
            }
        };
    }

    private string ReleaseWarning(string warning)
    {
        if (warning.Length == 0)
            return "";
        if (!connected)
            return "서버·DB 조회에 실패했습니다. 마지막 수신 정보를 표시합니다. 연결 상태를 확인하세요.";
        if (Plant?.State == "RECOVERY_REQUIRED")
            return "작업 결과를 확인할 수 없습니다. 장비 상태와 실물을 대조하세요.";
        if (Plant?.State is ("RUNNING" or "PAUSED") && CurrentInspectionRecovery is { } recovery)
            return recovery.Kind switch
            {
                "INSPECTION_QR_UNREADABLE" => "검사 QR을 읽지 못했습니다. 팔레트 QR의 위치와 가림을 확인하세요.",
                "INSPECTION_QR_MISMATCH" => "검사 QR이 배정된 팔레트와 다릅니다. 실물 팔레트를 확인하세요.",
                "INSPECTION_POSITION_UNVERIFIED" => "조립 위치 정차와 조립 완료를 확인할 수 없습니다. 장비 상태를 확인하세요.",
                "REWORK_NOT_ELIGIBLE" => "자동 재조립 조건을 충족하지 않습니다. 검사 결과와 실물을 확인하세요.",
                "REWORK_ROUTE_UNAVAILABLE" => "해당 사양·부위의 재조립 경로가 등록되지 않았습니다. 관리자에게 문의하세요.",
                "REWORK_OUT_OF_STOCK" => "재조립용 부품 재고가 부족합니다. 재고를 확인하세요.",
                "INSPECTION_RECAPTURE_PENDING" => "새 검사 결과를 기다리고 있습니다. 컨베이어는 정차 상태입니다.",
                _ => recovery.Message
            };
        if (Plant?.State == "PAUSING")
            return "장비별 정지 응답을 기다리고 있습니다.";
        if (Plant?.FeedQr?.State == "UNREADABLE")
            return "팔레트 QR을 3회 읽지 못했습니다. QR을 확인한 뒤 재판독하세요.";
        if (Plant?.FeedQr?.State == "SAVE_FAILED")
            return "QR은 읽었지만 주문 연결을 저장하지 못했습니다. 저장을 다시 시도하세요.";
        if (Plant?.State == "NOT_READY")
            return "장비 연결, 카메라와 구동 설정을 확인하세요.";
        if (Plant?.Stage == "INSPECTING")
        {
            if (liveInspectionState == LiveInspectionState.ReadFailed)
            {
                if (liveInspection is { } last && last.CycleId == Plant.CycleId)
                {
                    var verdict = InspectionChoice.DescribeVerdict(last.Verdict, last.Reasons);
                    return $"검사 결과를 갱신하지 못했습니다. 마지막 판정은 ‘{verdict}’입니다. 컨베이어는 정차 상태입니다.";
                }
                return "검사 결과를 불러오지 못했습니다. 연결 상태를 확인하세요. 컨베이어는 정차 상태입니다.";
            }
            if (liveInspectionState == LiveInspectionState.ReworkPending)
                return "재검사 결과를 기다리고 있습니다. 컨베이어는 정차 상태입니다.";
            if (liveInspectionState == LiveInspectionState.Ready && liveInspection?.CycleId == Plant.CycleId)
                return "검사에서 이상이 확인됐습니다. 검사 결과와 실물을 확인하세요.";
            return "검사 결과를 확인하고 있습니다. 컨베이어는 정차 상태입니다.";
        }
        return warning;
    }

    public IReadOnlyList<CycleStatusBadge> CycleBadges
    {
        get
        {
            var current = plantFresh && Plant?.CycleId is not null ? Plant : null;
            var qr = current?.FeedQr?.State;
            var read = qr switch
            {
                "READING" => new CycleStatusBadge("QR 판독", "판독 중", "Active"),
                "UNREADABLE" => new CycleStatusBadge("QR 판독", "판독 실패", "Failed"),
                "SAVING" or "SAVE_FAILED" or "BOUND" => new CycleStatusBadge("QR 판독", "인식 완료", "Passed"),
                _ => new CycleStatusBadge("QR 판독", current is null && !plantFresh ? "상태 확인 대기" : "대기")
            };
            var binding = qr switch
            {
                "SAVING" => new CycleStatusBadge("주문 연결", "저장 중", "Active"),
                "SAVE_FAILED" => new CycleStatusBadge("주문 연결", "저장 실패", "Failed"),
                "BOUND" => new CycleStatusBadge("주문 연결", "연결 완료", "Passed"),
                _ => new CycleStatusBadge("주문 연결", "대기")
            };
            return [read, binding, InspectionBadge(current)];
        }
    }

    private CycleStatusBadge InspectionBadge(PlantV1? current)
    {
        if (current is null)
            return new("YOLO 검사", "대기");
        if (!IsConveyorTrial && current.Stage is ("TO_PICKUP" or "PICKING_UP" or "DELIVERING" or "UNLOADING" or "RETURNING" or "CLOSED"))
        {
            var captured = liveInspection?.CycleId == current.CycleId
                ? liveInspection?.CapturedAt?.ToLocalTime().ToString("HH:mm:ss") ?? "—"
                : "—";
            return new("YOLO 검사", "검사 완료", "Passed", captured);
        }
        if (current.Stage == "INSPECTING" && liveInspectionState == LiveInspectionState.ReadFailed)
            return new("YOLO 검사", "조회 실패", "Review");
        if (current.Stage == "INSPECTING" && liveInspectionState == LiveInspectionState.ReworkPending)
            return new("YOLO 검사", "재검사 대기", "Review");
        if (liveInspection is { } inspection && inspection.CycleId == current.CycleId)
        {
            var time = inspection.CapturedAt?.ToLocalTime().ToString("HH:mm:ss") ?? "—";
            return inspection.Verdict switch
            {
                "PASS" => new("YOLO 검사", "합격", "Passed", time),
                "PART_MISSING" => new("YOLO 검사", "부품 누락", "Failed", time),
                "MISMATCH" => new("YOLO 검사", InspectionChoice.DescribeVerdict(inspection.Verdict, inspection.Reasons), "Failed", time),
                _ => new("YOLO 검사", "확인 필요", "Review", time)
            };
        }
        return current.Stage == "INSPECTING"
            ? new("YOLO 검사", "검사 중", "Active")
            : new("YOLO 검사", "대기");
    }

    public string PreviousInspectionLabel => previousInspection is { } result
        ? $"직전 확인 회차 · {(result.Verdict switch { "PASS" => "검사 합격", "PART_MISSING" or "MISMATCH" => "검사 불합격", _ => "검사 확인 필요" })}"
        : "";
}
