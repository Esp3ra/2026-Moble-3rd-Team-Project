using System.Net.Http;
using System.Text.Json;

namespace RobotFactory.Admin.Services;

public sealed record OperationMetric(string Key,string Label,string Unit,long Value);
public sealed record OperationHub(int? Destination,long Count);
public sealed record OperationError(string Kind,long Count)
{
    public string Label=>Kind switch {"RECOVERY_REQUIRED"=>"통신·장치 장애 / 복구 필요","QR_UNREADABLE"=>"QR 판독 실패","QR_SAVE_FAILED"=>"QR 배정 저장 실패","INSPECTION_PART_MISSING"=>"부품 누락 판정","INSPECTION_MISMATCH"=>"오장착·불일치 판정","INSPECTION_INDETERMINATE" or "INSPECTION_UNKNOWN"=>"검사 판정 보류",_=>Kind};
}
public sealed record OperationDay(string Date,long Count);
public sealed record OperationActivity(string Date,long OrdersReceived,long AssemblyCompleted,long ErrorEvents);
public sealed record OperationErrorEntry(Guid RecordId,DateTimeOffset RecordedAt,string Kind,string Stage,string Message,
    long OrderNumber,Guid? CycleId,Guid? CommandId,string? DeviceId,string? ErrorCode);
public sealed record OperationReport(Guid ReportId,string ReportKind,string PolicyVersion,string Timezone,string Environment,
    DateTimeOffset FromUtc,DateTimeOffset ToUtc,DateTimeOffset GeneratedAt,
    List<OperationMetric> Metrics,List<OperationHub> Hubs,List<OperationError> Errors,List<OperationDay> DailyOrders,List<string> Notes,
    List<OperationActivity>? DailyActivity=null,List<OperationErrorEntry>? ErrorHistory=null,long? ErrorHistoryTotal=null);

public sealed class SettlementService(FactoryApiClient api)
{
    private static readonly HashSet<string> Keys=new(["orders_received","orders_cancelled","production_started","assembly_completed","inspections",
        "inspection_pass","inspection_missing","inspection_mismatch","inspection_unknown","reinspection","rework_requested","unloaded","returned","faults","qr_unreadable","qr_save_failed"]);
    public async Task<OperationReport> QueryAsync(Uri server,string token,DateTimeOffset from,DateTimeOffset to,CancellationToken ct)
    {
        var result=await api.RequestAsync<OperationReport>(server,token,"settlements/query",
            new {from_utc=Stamp(from),to_utc=Stamp(to),report_kind="OPERATIONS"},ct);
        if(result.ReportId==Guid.Empty || result.ReportKind!="OPERATIONS" || result.PolicyVersion!="operations-events-kst-v1" ||
           result.Timezone!="Asia/Seoul" || result.Environment is not ("SIMULATION" or "HARDWARE") || result.FromUtc!=from || result.ToUtc!=to ||
           result.Metrics is null || result.Hubs is null || result.Errors is null || result.DailyOrders is null || result.Notes is null ||
           result.Metrics.Count!=16 || result.Metrics.Any(m=>m is null || m.Value<0 || string.IsNullOrWhiteSpace(m.Label)) ||
           !Keys.SetEquals(result.Metrics.Select(m=>m.Key)) || result.GeneratedAt==default ||
           result.Hubs.Any(m=>m is null || m.Count<0) || result.Errors.Any(m=>m is null || m.Count<0 || string.IsNullOrWhiteSpace(m.Kind)) ||
           result.DailyOrders.Count>367 || result.DailyOrders.Any(m=>m is null || m.Count<0 || !DateOnly.TryParseExact(m.Date,"yyyy-MM-dd",out _)))
            throw new JsonException("실적 응답의 기간·항목·조회 ID를 확인하세요.");
        var extras=result.DailyActivity is not null || result.ErrorHistory is not null || result.ErrorHistoryTotal is not null;
        if(extras && (result.DailyActivity is null || result.ErrorHistory is null || result.ErrorHistoryTotal is null ||
            result.DailyActivity.Count>367 || result.DailyActivity.Any(m=>m is null || m.OrdersReceived<0 || m.AssemblyCompleted<0 || m.ErrorEvents<0 || !DateOnly.TryParseExact(m.Date,"yyyy-MM-dd",out _)) ||
            result.ErrorHistory.Count>200 || result.ErrorHistoryTotal<result.ErrorHistory.Count ||
            result.ErrorHistory.Any(m=>m is null || m.RecordId==Guid.Empty || m.RecordedAt<from || m.RecordedAt>=to ||
                string.IsNullOrWhiteSpace(m.Kind) || string.IsNullOrWhiteSpace(m.Stage) || m.Message is null || m.Message.Length>400 ||
                m.DeviceId?.Length>32 || m.ErrorCode?.Length>80)))
            throw new JsonException("날짜별 실적·오류 이력 응답을 확인하세요.");
        return result;
    }
    private static string Stamp(DateTimeOffset value)=>value.UtcDateTime.ToString("yyyy-MM-dd'T'HH:mm:ss.fff'Z'");
    public Task<byte[]> PdfAsync(Uri server,string token,Guid reportId,CancellationToken ct)=>api.ReportPdfAsync(server,token,reportId,ct);
}
