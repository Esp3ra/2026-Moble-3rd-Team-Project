using System.IO;
using System.Net;
using System.Net.Http;
using System.Text.Json;
using RobotFactory.Admin.Services;

namespace RobotFactory.Admin.ViewModels;

public sealed record PalletReturnContext(string PalletId,string Stage,DateTimeOffset UpdatedAt,Guid? ReturnCycleId,bool CanReturn=false);
public sealed record PalletReturnEntry(Guid RequestId,string PalletId,Guid ReturnCycleId,DateTimeOffset ExpectedUpdatedAt);
public sealed record PalletReturnReceipt(Guid RequestId,string PalletId,string Stage,Guid ReturnCycleId,DateTimeOffset UpdatedAt);

public sealed partial class DashboardViewModel
{
    private PalletDisplay? returnSelection;
    private PalletReturnContext? returnContext;
    private PalletReturnEntry? returnPending;
    private bool returnConfirmed, returnUnknown, returnReading, returnContextFailed;
    private int returnGeneration;
    private string returnStatus="회수 대기 팔레트를 선택하세요.";
    private bool stockFresh;
    private DateTimeOffset? stockReceivedAt;
    public string StockStatus=>stockFresh ? $"서버 재고 · {stockReceivedAt:HH:mm:ss} 갱신" :
        stockReceivedAt.HasValue ? $"재고 갱신 미확인 · 마지막 수신 {stockReceivedAt:HH:mm:ss} (이전 수량)" : "재고 조회 대기 · 수량 미확인";
    public string PalletReturnStatus=>returnStatus;
    public PalletDisplay? SelectedReturnPallet
    {
        get=>returnSelection;
        set {
            if(returnSelection?.Pallet==value?.Pallet)return;
            returnSelection=value;returnConfirmed=false;returnContext=null;returnContextFailed=false;returnGeneration++;
            // Keep an uncertain request until its own result is checked. Never repeat it on selection.
            NotifyReturn();
            _=ReadReturnContextAsync();
        }
    }
    public bool PalletReturnConfirmed {get=>returnConfirmed;set{returnConfirmed=value;NotifyReturn();}}
    public bool CanConfirmPalletReturn=>connected && !busy && !returnUnknown && returnContext is {Stage:"AWAIT_MANUAL_RETURN",ReturnCycleId:not null,CanReturn:true}
        && returnSelection?.Pallet.PalletId==returnContext.PalletId && returnSelection.Pallet.UpdatedAt==returnContext.UpdatedAt;
    public bool CanRegisterPalletReturn=>CanConfirmPalletReturn && returnConfirmed;
    public bool CanCheckPalletReturn=>connected && !busy && returnPending is not null && returnUnknown;
    public bool ShowCheckPalletReturn=>HasSession && !busy && returnPending is not null && returnUnknown;
    public bool CanRefreshPalletReturnContext=>connected && !busy && !returnReading && !returnUnknown && polling is not null
        && returnSelection?.Pallet.Stage=="AWAIT_MANUAL_RETURN";
    public bool ShowRefreshPalletReturnContext=>HasSession && returnContextFailed && !returnUnknown
        && returnSelection?.Pallet.Stage=="AWAIT_MANUAL_RETURN";
    private void NotifyReturn()
    {
        foreach(var name in new[]{nameof(SelectedReturnPallet),nameof(PalletReturnConfirmed),nameof(PalletReturnStatus),nameof(CanConfirmPalletReturn),nameof(CanRegisterPalletReturn),nameof(CanCheckPalletReturn),nameof(ShowCheckPalletReturn),nameof(CanRefreshPalletReturnContext),nameof(ShowRefreshPalletReturnContext),nameof(StockStatus)})Notify(name);
    }
    private void ClearReturnSession()
    {
        returnGeneration++;returnSelection=null;returnContext=null;returnPending=null;returnConfirmed=returnUnknown=returnReading=returnContextFailed=false;
        stockFresh=false;stockReceivedAt=null;returnStatus="회수 대기 팔레트를 선택하세요.";NotifyReturn();
    }
    private async Task ReadReturnContextAsync()
    {
        var selection=returnSelection;var generation=returnGeneration;
        if(selection?.Pallet.Stage!="AWAIT_MANUAL_RETURN" || polling is null){returnReading=returnContextFailed=false;returnStatus="회수 대기 팔레트를 선택하세요.";NotifyReturn();return;}
        var ct=polling.Token;
        returnReading=true;returnContextFailed=false;NotifyReturn();
        try {
            var result=await api.RequestAsync<PalletReturnContext>(new Uri(ServerAddress),AdminToken,
                "pallets/"+Uri.EscapeDataString(selection.Pallet.PalletId)+"/return",null,ct);
            ct.ThrowIfCancellationRequested();if(generation!=returnGeneration)return;
            if(result.PalletId!=selection.Pallet.PalletId)throw new JsonException("회수 조회의 팔레트가 다릅니다.");
            returnContext=result;returnStatus=!result.CanReturn ? "등록 가능한 회수 대기·종료 회차가 아닙니다. 상태를 대조하세요." : "팔레트를 실제 회수·재적재한 뒤 확인하세요.";
        }
        catch(OperationCanceledException)when(ct.IsCancellationRequested){}
        catch(Exception e)when(e is HttpRequestException or JsonException or IOException or OperationCanceledException){if(generation==returnGeneration){returnStatus="회수 상태 조회 실패 · "+e.Message;returnContext=null;returnContextFailed=true;}if(e is HttpRequestException{StatusCode:HttpStatusCode.Unauthorized})SessionExpired?.Invoke();}
        finally{if(generation==returnGeneration){returnReading=false;NotifyReturn();}}
    }
    public async Task RefreshPalletReturnContextAsync()
    {
        if(!CanRefreshPalletReturnContext)return;
        returnGeneration++;returnContext=null;returnConfirmed=false;
        returnStatus="회수 상태 다시 조회 중…";NotifyReturn();
        await ReadReturnContextAsync();
    }
    public PalletReturnEntry? GetPalletReturnEntry()
    {
        if(!CanRegisterPalletReturn || returnContext?.ReturnCycleId is not Guid cycle)return null;
        if(returnPending is {} pending && pending.PalletId==returnContext.PalletId && pending.ReturnCycleId==cycle && pending.ExpectedUpdatedAt==returnContext.UpdatedAt)return pending;
        return new(Guid.NewGuid(),returnContext.PalletId,cycle,returnContext.UpdatedAt);
    }
    private static void VerifyReturn(PalletReturnReceipt result,PalletReturnEntry entry)
    {
        if(result.RequestId!=entry.RequestId || result.PalletId!=entry.PalletId || result.ReturnCycleId!=entry.ReturnCycleId || result.Stage!="READY")
            throw new JsonException("회수 결과의 요청·팔레트·회차가 일치하지 않습니다.");
    }
    private async Task<bool> CheckReturnAsync(PalletReturnEntry entry,CancellationToken ct)
    {
        try {
            var receipt=await api.RequestAsync<PalletReturnReceipt>(new Uri(ServerAddress),AdminToken,
                $"pallets/{Uri.EscapeDataString(entry.PalletId)}/return?request_id={entry.RequestId:D}",null,ct);
            ct.ThrowIfCancellationRequested();VerifyReturn(receipt,entry);
            returnPending=null;returnUnknown=false;returnStatus=$"{entry.PalletId} · 회수 등록 READY 결과 확인. 현재 상태를 갱신합니다.";
            return true;
        }
        catch(HttpRequestException e)when(e.StatusCode==HttpStatusCode.NotFound){returnUnknown=false;returnStatus="등록 결과가 없습니다. 상태를 다시 조회하고 실제 회수 확인 후 같은 요청으로 재시도할 수 있습니다.";return false;}
    }
    public async Task RegisterPalletReturnAsync(PalletReturnEntry entry)
    {
        if(!CanRegisterPalletReturn || returnContext is not {} context || entry.PalletId!=context.PalletId ||
           entry.ReturnCycleId!=context.ReturnCycleId || entry.ExpectedUpdatedAt!=context.UpdatedAt || polling is null)return;
        var ct=polling.Token;busy=true;returnConfirmed=false;returnPending=entry;returnUnknown=true;NotifyAll();
        try {
            var receipt=await api.RequestAsync<PalletReturnReceipt>(new Uri(ServerAddress),AdminToken,
                "pallets/"+Uri.EscapeDataString(entry.PalletId)+"/return",new {
                    request_id=entry.RequestId,return_cycle_id=entry.ReturnCycleId,
                    expected_updated_at=entry.ExpectedUpdatedAt.UtcDateTime.ToString("yyyy-MM-dd'T'HH:mm:ss.fff'Z'"),confirmed=true},ct);
            ct.ThrowIfCancellationRequested();VerifyReturn(receipt,entry);
            await CheckReturnAsync(entry,ct);await RefreshAsync();
        }
        catch(OperationCanceledException)when(ct.IsCancellationRequested){}
        catch(Exception e)when(e is HttpRequestException or JsonException or IOException or OperationCanceledException){
            if(e is HttpRequestException{StatusCode:HttpStatusCode.Unauthorized}){SessionExpired?.Invoke();return;}
            returnStatus="등록 결과 미확인 · 쓰기를 반복하지 않고 조회합니다.";
            try{await CheckReturnAsync(entry,ct);await RefreshAsync();}
            catch(OperationCanceledException)when(ct.IsCancellationRequested){}
            catch(Exception queryError)when(queryError is HttpRequestException or JsonException or IOException or OperationCanceledException){returnUnknown=true;returnStatus="결과 조회 실패 · 등록 결과 확인 버튼으로 다시 조회하세요. "+queryError.Message;if(queryError is HttpRequestException{StatusCode:HttpStatusCode.Unauthorized})SessionExpired?.Invoke();}
        }
        finally{busy=false;NotifyAll();}
    }
    public async Task CheckPalletReturnAsync()
    {
        if(!CanCheckPalletReturn || returnPending is not {} entry || polling is null)return;
        var ct=polling.Token;busy=true;NotifyAll();
        try{await CheckReturnAsync(entry,ct);await RefreshAsync();await ReadReturnContextAsync();}
        catch(OperationCanceledException)when(ct.IsCancellationRequested){}
        catch(Exception e)when(e is HttpRequestException or JsonException or IOException or OperationCanceledException){returnStatus="결과 조회 실패 · "+e.Message;if(e is HttpRequestException{StatusCode:HttpStatusCode.Unauthorized})SessionExpired?.Invoke();}
        finally{busy=false;NotifyAll();}
    }
}
