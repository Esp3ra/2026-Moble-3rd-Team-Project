using System.ComponentModel;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Runtime.CompilerServices;
using System.Text.Json;
using RobotFactory.Admin.Services;

namespace RobotFactory.Admin.ViewModels;

public sealed class SettlementViewModel(SettlementService service,Func<Uri> server,Func<string> token,
    Func<bool> allowed,Action expired):INotifyPropertyChanged
{
    public static DateTime KoreaToday=>DateTimeOffset.UtcNow.ToOffset(TimeSpan.FromHours(9)).Date;
    private DateTime? from=KoreaToday,to=KoreaToday;
    private bool working;
    private int generation;
    private CancellationTokenSource lifetime=new();
    private string status="기간을 선택한 뒤 공정 실적을 조회하세요. 금액은 집계하지 않습니다.";
    private OperationReport? report;
    public DateTime? From {get=>from;set{from=value;Changed();}}
    public DateTime? To {get=>to;set{to=value;Changed();}}
    public OperationReport? Report=>report;
    public IReadOnlyList<OperationMetric> Metrics=>report?.Metrics ?? [];
    public IReadOnlyList<OperationHub> Hubs=>report?.Hubs ?? [];
    public IReadOnlyList<OperationError> Errors=>report?.Errors ?? [];
    public IReadOnlyList<OperationDay> DailyOrders=>report?.DailyOrders ?? [];
    public string Notes=>string.Join("\n",report?.Notes ?? []);
    public string PdfContents=>report?.DailyActivity is not {} activity ? "조회 후 PDF를 저장할 수 있습니다. 새 보고서에는 날짜별 그래프와 상세 오류 이력이 포함됩니다." :
        $"PDF 포함: {(activity.Count>62?"월별 합계":"날짜별")} 실적 그래프 · 오류 상세 {report.ErrorHistory!.Count} / 전체 {report.ErrorHistoryTotal}건 (최신 200건까지)";
    public string Status=>!TryPeriod(out _,out _) ? "시작·종료일을 확인하세요. 최대 366일까지 조회할 수 있습니다." : Dirty ? "기간 변경 · 다시 조회해야 PDF를 저장할 수 있습니다." : status;
    private bool TryPeriod(out DateTimeOffset start,out DateTimeOffset end)
    {
        start=end=default;
        if(from is not {} first || to is not {} last)return false;
        try {
            start=new(DateTime.SpecifyKind(first.Date,DateTimeKind.Unspecified),TimeSpan.FromHours(9));
            end=new(DateTime.SpecifyKind(last.Date.AddDays(1),DateTimeKind.Unspecified),TimeSpan.FromHours(9));
            return end>start && end-start<=TimeSpan.FromDays(366);
        }catch(ArgumentException){return false;}
    }
    private bool Dirty=>report is not null && (!TryPeriod(out var a,out var b) || report.FromUtc!=a || report.ToUtc!=b);
    public bool CanQuery=>allowed() && !working && TryPeriod(out _,out _);
    public bool CanSave=>allowed() && !working && report is not null && !Dirty;
    public void RefreshAccess()=>Changed();
    private void Changed([CallerMemberName]string? property=null)
    {
        PropertyChanged?.Invoke(this,new(property));
        foreach(var name in new[]{nameof(From),nameof(To),nameof(CanQuery),nameof(CanSave),nameof(Status),nameof(Report),nameof(Metrics),nameof(Hubs),nameof(Errors),nameof(DailyOrders),nameof(Notes),nameof(PdfContents)})
            PropertyChanged?.Invoke(this,new(name));
    }
    public void SetPeriod(string period)
    {
        var today=KoreaToday;
        From=period switch {"WEEK"=>today.AddDays(-((int)today.DayOfWeek+6)%7),"MONTH"=>new(today.Year,today.Month,1),_=>today};
        To=today;
    }
    public void Clear()
    {
        generation++;lifetime.Cancel();lifetime.Dispose();lifetime=new();
        report=null;working=false;from=to=KoreaToday;status="새 세션에서 기간을 선택하고 다시 조회하세요.";Changed();
    }
    public async Task QueryAsync()
    {
        if(!CanQuery || !TryPeriod(out var start,out var end))return;
        var session=token();var address=server();var version=generation;var ct=lifetime.Token;
        working=true;report=null;status="실제 DB 실적 조회 중…";Changed();
        try {
            var result=await service.QueryAsync(address,session,start,end,ct);
            ct.ThrowIfCancellationRequested();
            if(version!=generation || session!=token() || !allowed())return;
            if(!TryPeriod(out var currentStart,out var currentEnd) || start!=currentStart || end!=currentEnd){status="조회 중 기간이 변경됐습니다. 다시 조회하세요.";return;}
            report=result;status=$"조회 완료 · {(result.Environment=="SIMULATION"?"모의/시험 DB · 운영 실적 아님":"업무 DB 기록")} · {result.GeneratedAt.ToOffset(TimeSpan.FromHours(9)):yyyy-MM-dd HH:mm:ss} KST";
        }
        catch(OperationCanceledException)when(ct.IsCancellationRequested){}
        catch(Exception error)when(error is HttpRequestException or JsonException or IOException or OperationCanceledException){status=error.Message;if(error is HttpRequestException{StatusCode:HttpStatusCode.Unauthorized})expired();}
        finally{if(version==generation){working=false;Changed();}}
    }
    public async Task<bool> SaveAsync(string path,bool overwriteConfirmed=false)
    {
        if(!CanSave || report is not {} snapshot)return false;
        var version=generation;var session=token();var address=server();var ct=lifetime.Token;
        working=true;status="조회 당시 결과로 PDF 준비 중…";Changed();string? temporary=null;
        try {
            var data=await service.PdfAsync(address,session,snapshot.ReportId,ct);
            ct.ThrowIfCancellationRequested();
            if(version!=generation || session!=token() || !allowed() || Dirty || report?.ReportId!=snapshot.ReportId)return false;
            var full=Path.GetFullPath(path);
            if(File.Exists(full) && !overwriteConfirmed){status="기존 파일 덮어쓰기를 확인하세요.";return false;}
            temporary=Path.Combine(Path.GetDirectoryName(full)!,"."+Guid.NewGuid()+".tmp");
            await File.WriteAllBytesAsync(temporary,data,ct);
            ct.ThrowIfCancellationRequested();
            if(version!=generation || session!=token() || !allowed() || Dirty)return false;
            File.Move(temporary,full,overwriteConfirmed);temporary=null;status="PDF 저장 완료 · "+full;return true;
        }
        catch(OperationCanceledException)when(ct.IsCancellationRequested){return false;}
        catch(Exception error)when(error is HttpRequestException or JsonException or IOException or UnauthorizedAccessException or ArgumentException or OperationCanceledException){status="PDF 저장 실패 · "+error.Message;if(error is HttpRequestException{StatusCode:HttpStatusCode.Unauthorized})expired();return false;}
        finally{if(temporary is not null){try{File.Delete(temporary);}catch(IOException){}catch(UnauthorizedAccessException){}}if(version==generation){working=false;Changed();}}
    }
    public event PropertyChangedEventHandler? PropertyChanged;
}
