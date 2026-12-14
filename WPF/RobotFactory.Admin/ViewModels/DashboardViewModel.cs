using System.Collections.ObjectModel;
using System.ComponentModel;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using System.Diagnostics;
using System.Text.Json;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Threading;
using RobotFactory.Admin.Services;

namespace RobotFactory.Admin.ViewModels;

public sealed record ConveyorStep(string Label,bool Active,bool Completed);

public sealed partial class DashboardViewModel : INotifyPropertyChanged
{
    private readonly FactoryApiClient api;
    public SettlementViewModel Settlement {get;}
    private readonly DispatcherTimer timer=new(){Interval=TimeSpan.FromSeconds(1)};
    private readonly Dictionary<string,string?> frameStamps=[];
    private byte[]? inspectionFrameBytes;
    private readonly Stopwatch frameClock=Stopwatch.StartNew();
    private int qrFrameCount;
    private double qrDisplayFps;
    private Task frameLoop=Task.CompletedTask;
    private bool frameAdvanced;
    private int pollingGeneration;
    private CancellationTokenSource? polling;
    private bool refreshing,framesRefreshing,busy,connected,plantFresh;
    private int pageCount=1,ticks;
    private string? nextCursor,ticketId,lastConnectedTime;
    private sealed class QrRetry(Guid requestId,Guid cycleId,Guid previousReadId,string action)
    {
        public Guid RequestId {get;}=requestId;
        public Guid CycleId {get;}=cycleId;
        public Guid PreviousReadId {get;}=previousReadId;
        public string Action {get;}=action;
        public Guid? ReadId {get;private set;}
        public bool InFlight {get;set;}
        public string Path=>$"cycles/{CycleId}/qr-retry";

        public void CheckTicket(QrTicketV1 ticket)
        {
            if(ticket.RequestId!=RequestId || ticket.CycleId!=CycleId || ticket.ReadId is not Guid read ||
                (ReadId.HasValue && ReadId!=read) || (Action=="SAVE_BINDING")!=(read==PreviousReadId))
                throw new JsonException("QR 재시도 응답의 요청·회차·판독 묶음이 일치하지 않습니다.");
            ReadId=read;
        }
    }
    private QrRetry? pendingQr,retryAfterNotFound;
    private string? qrActionStatus;
    private string actionStatus="제작 수락 후 전체 준비 상태를 확인하세요.";
    private string? completedConveyorCycle;
    private readonly Dictionary<string,Guid> requestIds=[];
    private AdminOrderV1? selected;
    private string adminToken = "";
    public string ServerAddress {get;set;}=Environment.GetEnvironmentVariable("MOBOT_API_URL") ?? "http://127.0.0.1:8000";
    public string AdminToken
    {
        get => adminToken;
        set
        {
            if (adminToken == value) return;
            adminToken = value;
            Notify(nameof(HasSession));
            Notify(nameof(HasSelectedOrder));
            Notify(nameof(CanOpenManagement));
            Notify(nameof(CanEditRestock));
        }
    }
    public bool IsSuperAdmin {get;set;}
    internal bool HasSession => !string.IsNullOrWhiteSpace(AdminToken);
    public bool CanOpenManagement => IsSuperAdmin && HasSession;
    public event Action? SessionExpired;
    public void ReportSessionExpired()=>SessionExpired?.Invoke();
    public ObservableCollection<AdminOrderV1> Orders {get;}=[];
    public ObservableCollection<PalletV1> Pallets {get;}=[];
    public ObservableCollection<StockV1> Stock {get;}=[];
    public ObservableCollection<HistoryV1> History {get;}=[];
    public ObservableCollection<AdminAccount> Accounts {get;}=[];
    public PlantV1? Plant {get;private set;}
    public InspectionV1? Inspection {get;private set;}
    public ImageSource? Cam1 {get;private set;}
    public ImageSource? Cam3 {get;private set;}
    public ImageSource? Cam4 {get;private set;}
    public string Cam1Status {get;private set;}="카메라 연결 대기";
    public string Cam3Status {get;private set;}="카메라 연결 대기";
    public string Cam4Status {get;private set;}="카메라 연결 대기";
    public bool CameraTabVisible {get;set;}=true;
    public string ConnectionStatus {get;private set;}="로그인 후 연결합니다.";
    public string ActionStatus {get=>qrActionStatus is null ? actionStatus : $"{actionStatus}\n{qrActionStatus}";private set=>actionStatus=value;}
    private bool IsSimulation => api.Environment=="SIMULATION";
    public bool IsConveyorTrial { get; init; }
    public string EnvironmentLabel => IsConveyorTrial ? "컨베이어 시험 · 시험 주문" :
        IsSimulation ? "모의 검증 · 실물 장비 미사용" : "실물 모드 · 준비·완료 증거 확인";
    public string StartButtonText => IsConveyorTrial ? "처음부터 시작" : "자동 운전 시작";
    public string QrPanelTitle => "CAM 01 · QR 판독 ROI";
    private const string QrLocation = "CAM1 QR";
    public string QrCameraTitle=>$"CAM 01 · 전체 영상 · {qrDisplayFps:0} fps · 90°";
    public string InspectionCameraTitle=>"CAM 03 · YOLO 검사 영상";
    public string ProcessCaption => IsConveyorTrial ?
        "팔레트 배출 → IR1 감지 후 5.80초 이송 → CAM1 정차·QR 배정 → 모의 조립 3초 → IR2 감지 후 1.75초 이송·정차" :
        "규약 0.3.0 · IR1 정차 후 QR 배정 · 조립/검사 합격 후 IR2 이송 · AGV 하역 및 복귀";
    public IReadOnlyList<DeviceV1> HeaderDevices =>
        IsConveyorTrial ? Plant?.Devices.Where(device => device.DeviceId == "LINE").ToArray() ?? [] : Plant?.Devices ?? [];
    public string ProcessDetail => Plant is { } plant
        ? $"공정 상태 {plant.UpdatedAt.ToLocalTime():HH:mm:ss}{(plantFresh ? "" : " · 마지막 수신")}"
        : "공정 상태 대기";
    private static readonly string[] ConveyorLabels =
        ["팔레트 배출", "QR 인식", "조립/검사", "AGV 인수", "AGV 하역 완료"];
    private static readonly string[] TrialLabels =
        ["팔레트 배출", "IR1 · 카메라 이송", "CAM1 QR·DB 배정", "모의 조립 3초", "IR2 이송·정차", "시험 완료"];

    private bool AgvPickupAccepted => Plant?.CycleId is string cycle &&
        Plant.Devices.Any(device => device.DeviceId == "AGV" && device.CycleId == cycle && device.ActiveCommandId != null);

    private bool ShowingLastCompletion => plantFresh && Plant is { State:"READY", CycleId:null }
        && completedConveyorCycle is not null;

    private int ConveyorStepIndex => !plantFresh ? -1 : Plant?.Stage switch
    {
        "DISPENSING" => 0,
        "WAIT_FEED_QR" => IsConveyorTrial ? 2 : 1,
        "TO_ASSEMBLY" => 1,
        "ASSEMBLING" or "INSPECTING" => IsConveyorTrial ? 3 : 2,
        "TO_PICKUP" => IsConveyorTrial ? 4 : 2,
        "PICKING_UP" => IsConveyorTrial ? 5 : AgvPickupAccepted ? 3 : 2,
        "DELIVERING" or "UNLOADING" or "TO_INSPECTION" => 3,
        "RETURNING" or "CLOSED" => IsConveyorTrial ? TrialLabels.Length : ConveyorLabels.Length,
        _ when ShowingLastCompletion => IsConveyorTrial ? TrialLabels.Length : ConveyorLabels.Length,
        _ => -1
    };

    public IReadOnlyList<ConveyorStep> ProcessSteps
    {
        get
        {
            var step=ConveyorStepIndex;
            var labels = IsConveyorTrial ? TrialLabels : ConveyorLabels;
            bool inDelivery=plantFresh && !IsConveyorTrial && Plant?.Stage is ("DELIVERING" or "UNLOADING");
            return labels.Select((label,index)=>new ConveyorStep(label,index==step && !inDelivery,
                index<step || (inDelivery && index==3))).ToArray();
        }
    }

    public string Summary
    {
        get
        {
            if(!plantFresh || Plant is not { } plant)return "공정 상태 연결 대기";
            if (IsConveyorTrial && plant is { Stage: "CLOSED", State:"READY" })
                return "IR2 정차 완료 · 다음 회차 시작 가능";
            if (IsConveyorTrial && plant is { Stage: "PICKING_UP", State: "PAUSED" })
                return "IR2 정차 · 회차 기록 저장 중";
            return plant.State switch
            {
                "NOT_READY" => "설비 준비 대기",
                "PAUSING" => "장비 정지 확인 중",
                "PAUSED" => "공정 일시정지",
                "RESUMING" => "정지 해제 확인 중",
                "RECOVERY_REQUIRED" => "현장 확인 필요",
                _ => plant.Stage switch
                {
                    "DISPENSING" => "팔레트 배출 확인 중",
                    "WAIT_FEED_QR" => plant.FeedQr?.State switch
                    {
                        "UNREADABLE" => $"{QrLocation} 재판독 대기",
                        "SAVE_FAILED" => "DB 배정 저장 재시도 대기",
                        _ => $"{QrLocation} 판독·DB 배정 중"
                    },
                    "TO_ASSEMBLY" => IsConveyorTrial ? "IR1 감지 후 카메라 위치까지 이송" : "IR1까지 이송 · 정차 확인 대기",
                    "ASSEMBLING" => IsConveyorTrial ? "QR 배정 완료 · 모의 조립 3초 정차" :
                        IsSimulation ? "로봇팔 모의 조립 중" : "로봇팔 조립·대기 자세 확인 중",
                    "TO_PICKUP" => "IR2까지 이송 · 정차 확인 대기",
                    "PICKING_UP" => IsConveyorTrial ? "IR2 도착 · 최종 정지 응답 대기" :
                        AgvPickupAccepted ? "AGV 인수 중" : "IR2 정차 · AGV 명령 접수 대기",
                    "INSPECTING" => LiveInspectionWarning ?? "조립 위치 정차 · YOLO 검사",
                    "TO_INSPECTION" => "이전 회차의 검사 이력",
                    "DELIVERING" or "UNLOADING" => "AGV 배송·하역 중",
                    "RETURNING" => "AGV 하역 완료 · 대기 위치 복귀 중",
                    _ => ShowingLastCompletion ? "AGV 하역 완료 · 다음 작업 대기" : "자동 운전 대기"
                }
            };
        }
    }

    public string CycleInfo => Plant?.CycleId is {} cycle ? $"운전 회차 {cycle}"
        : ShowingLastCompletion ? $"완료한 컨베이어 회차 {completedConveyorCycle}"
        : "회차 대기";
    public string PalletCount => $"팔레트 {Pallets.Count}개";
    public string Alert => !connected ? "서버 연결 끊김 · 마지막 수신 상태 표시 · 조작 차단" :
        Plant?.State=="RECOVERY_REQUIRED" ? "결과 미확인 · 상태와 실물을 대조한 후 현장 확인이 필요합니다." :
        Plant?.State=="PAUSING" ? "정지 확인 중 · 장비별 연결 및 정지 응답을 확인하세요." :
        Plant?.FeedQr?.State=="UNREADABLE" ? $"{QrLocation} 3회 실패 · 벨트 정차 · 재판독이 필요합니다." :
        Plant?.FeedQr?.State=="SAVE_FAILED" ? "QR 판독 성공 · DB 저장 실패 · 저장만 재시도하세요." :
        Plant?.State=="NOT_READY" ? "상단에서 장비 연결을 확인하세요. 카메라와 구동 설정도 준비되어야 시작할 수 있습니다." :
        Plant?.Stage=="INSPECTING" ? LiveInspectionWarning ?? "현재 공정 경고 없음" : "현재 공정 경고 없음";
    public string InspectionSummary => Inspection is null ? "" :
        $"{(Inspection.AttemptNumber is int attempt ? $"{attempt}차 검사 · " : "")}{Inspection.Verdict}" +
        $"{(Inspection.DispatchStation is int station ? $" · {HubNames.Label(station)}" : "")}\n{string.Join(", ",Inspection.Reasons)}";
    public string StartUnavailableReason => CanStart ? "" : !connected ? "서버·DB 상태 확인 대기" :
        Plant?.State=="RECOVERY_REQUIRED" ? "현장 확인 필요" : Plant?.State=="NOT_READY" ?
        "장비·카메라·보정 준비 확인" : "현재 회차 또는 정지 상태 확인";
    public string QrSummary
    {
        get
        {
            if(!plantFresh)return $"{QrLocation} · 공정 상태 확인 대기";
            if(Plant?.CycleId is not string cycle)return $"{QrLocation} · 회차 대기";
            if(Plant.FeedQr is not {} qr)return $"현재 회차 · {QrLocation} 판독 대기";
            if(qr.State=="BOUND")
            {
                var pallet=Pallets.FirstOrDefault(item=>item.CycleId==cycle);
                return $"현재 회차 · DB 배정 완료 · {pallet?.PalletId ?? "팔레트 번호 조회 대기"}";
            }
            var status=qr.State switch
            {
                "READING"=>"판독 중", "UNREADABLE"=>"판독 실패", "SAVING"=>"DB 배정 중",
                "SAVE_FAILED"=>"DB 배정 저장 실패", _=>qr.State
            };
            return $"현재 회차 · {QrLocation} {status} · 시도 {qr.Attempt}/3";
        }
    }
    public bool HasSelectedOrder => HasSession && !publishingOrders && selected is not null;
    public bool CanAccept => HasSelectedOrder && connected && !busy && selected?.FactoryStatus=="PENDING";
    public bool CanCancel => HasSelectedOrder && connected && !busy && selected is { CycleId:null } && selected.FactoryStatus is "PENDING" or "QUEUED";
    public bool CanStart => connected && !busy && Plant?.State=="READY";
    public bool CanPause => plantFresh && !busy && Plant?.State is "READY" or "RUNNING" or "NOT_READY";
    public bool CanResume => connected && !busy && Plant?.State=="PAUSED" && !(IsConveyorTrial && Plant.Stage=="PICKING_UP");
    private bool CanRetryQr => pendingQr is null && connected && !busy && Plant is {State:"RUNNING",Stage:"WAIT_FEED_QR",CycleId:not null};
    public bool CanReadQr => CanRetryQr && Plant?.FeedQr?.State=="UNREADABLE";
    public bool CanSaveQr => CanRetryQr && Plant?.FeedQr?.State=="SAVE_FAILED";
    public bool CanLoadMore => connected && !busy && !refreshing && nextCursor is not null && pageCount < MaxOrderPages;
    public bool CanAdminister => connected && !busy && IsSuperAdmin;
    // Polling briefly clears connected between responses. Keep local form edits available;
    // submitting the form still requires the fresh-snapshot CanAdminister guard.
    public bool CanEditRestock => HasSession && polling is not null && IsSuperAdmin && !busy;
    public string StockKey {get;set;}="ARM_1";
    public string AddedUnits {get;set;}="1";
    public string NewLoginId {get;set;}="";
    public string NewDisplayName {get;set;}="";
    public string NewRole {get;set;}="ADMIN";
    public IReadOnlyList<string> Roles {get;}=["ADMIN","SUPER_ADMIN"];
    public AdminOrderV1? OrderShownInDetails { get; private set; }

    public AdminOrderV1? SelectedOrder
    {
        get => selected;
        set
        {
            if (publishingOrders || (value is not null && !Orders.Contains(value))) return;
            if (value is null && selected is null && OrderShownInDetails is not null) return;
            SetSelectedOrder(value, value);
        }
    }

    private void SetSelectedOrder(AdminOrderV1? listSelection, AdminOrderV1? details)
    {
        var changed = selected?.OrderId != listSelection?.OrderId;
        selected = listSelection;
        OrderShownInDetails = details;
        if (changed)
        {
            ResetInspection();
            ResetOrderHistory();
        }
        Notify(nameof(SelectedOrder));
        Notify(nameof(OrderShownInDetails));
        Notify(nameof(HasSelectedOrder));
        NotifyAll();
    }
    public DashboardViewModel(FactoryApiClient? client=null)
    {
        api=client ?? new();
        // A background snapshot refresh is not a permission change. Report responses and
        // downloaded PDFs remain valid while that unrelated poll is still in flight.
        Settlement=new(new SettlementService(api),()=>new Uri(ServerAddress),()=>AdminToken,
            ()=>CanOpenManagement,()=>SessionExpired?.Invoke());
        timer.Tick+=async(_,_)=>await RefreshAsync();
    }
    internal QrRoiViewModel? CreateQrViewer() =>
        HasSession && Uri.TryCreate(ServerAddress, UriKind.Absolute, out var address) && address.Scheme is "http" or "https"
            ? new QrRoiViewModel(address, AdminToken, ReportSessionExpired, api, IsSuperAdmin)
            : null;

    public async Task StartAsync()
    {
        Stop();
        var generation=pollingGeneration;
        await frameLoop;
        if(generation!=pollingGeneration)return;
        if(!Uri.TryCreate(ServerAddress,UriKind.Absolute,out var address) || address.Scheme is not ("http" or "https") || string.IsNullOrWhiteSpace(AdminToken))return;
        polling=new();var cancellation=polling.Token;timer.Start();await RefreshAsync();
        if(generation!=pollingGeneration || cancellation.IsCancellationRequested)return;
        frameLoop=ReadFramesAsync(cancellation);
    }
    public void Stop()
    {
        ClearReturnSession();Settlement.Clear();
        pollingGeneration++;timer.Stop();polling?.Cancel();polling?.Dispose();polling=null;connected=plantFresh=false;completedConveyorCycle=null;
        PublishHeaderStatus(waiting: true);
        pendingQr=retryAfterNotFound=null;qrActionStatus=null;
        inspectionFrameBytes=null;
        frameStamps.Clear();qrFrameCount=0;qrDisplayFps=0;frameClock.Restart();Notify(nameof(QrCameraTitle));NotifyAll();
    }
    public void ClearSession()
    {
        Stop();AdminToken="";IsSuperAdmin=false;Pallets.Clear();PalletRows.Clear();Stock.Clear();ResetAccounts();liveInspection=null;
        liveInspectionState = LiveInspectionState.Waiting;
        liveInspectionRecovery = null;
        ClearOrderHistorySession();
        previousInspection=observedInspection=null;
        Cam1=Cam3=Cam4=null;Cam1Status=Cam3Status=Cam4Status="카메라 연결 대기";
        Plant=null;ticketId=null;lastConnectedTime=null;requestIds.Clear();NotifyAll();
    }
    private static void Replace<T>(ObservableCollection<T> target,IEnumerable<T> values)
    {
        var array=values.ToArray();if(target.SequenceEqual(array))return;
        target.Clear();foreach(var item in array)target.Add(item);
    }
    private void UpdatePlant(PlantV1 plant)
    {
        if (Plant?.CycleId != plant.CycleId || (plant.Stage == "INSPECTING" && Plant?.Stage != "INSPECTING"))
        {
            liveInspection = null;
            liveInspectionState = LiveInspectionState.Waiting;
            liveInspectionRecovery = null;
        }
        if (observedInspection is { } result && result.CycleId != plant.CycleId)
        {
            previousInspection = result;
            observedInspection = null;
        }
        Plant=plant;
        plantFresh=true;
        RetireReconcileAttempt();
        if(plant.CycleId is {} cycle)
            completedConveyorCycle=plant.Stage is "RETURNING" or "CLOSED" ? cycle : null;
    }

    public async Task RefreshAsync()
    {
        if(polling is null)return;
        var cancellation=polling.Token;
        await Task.WhenAll(RefreshSnapshotsAsync(),CheckQrRetryAsync(cancellation));
    }

    private async Task RefreshSnapshotsAsync(int? requestedOrderPages = null)
    {
        if(refreshing || polling is null)return;
        var cancellation=polling.Token;refreshing=true;
        try
        {
            var server=new Uri(ServerAddress);
            var failures=new List<string>();bool unauthorized=false;
            async Task<bool> Receive(string label,Func<Task> update)
            {
                try {await update();cancellation.ThrowIfCancellationRequested();return true;}
                catch(OperationCanceledException)when(cancellation.IsCancellationRequested){throw;}
                catch(Exception error)when(error is HttpRequestException or JsonException or IOException or OperationCanceledException)
                {
                    failures.Add(label+": "+error.Message);
                    if(label=="재고")stockFresh=false;
                    if(label=="공정"){plantFresh=false;completedConveyorCycle=null;}
                    if(error is HttpRequestException{StatusCode:HttpStatusCode.Unauthorized})
                    {unauthorized=true;connected=plantFresh=false;SessionExpired?.Invoke();}
                    return false;
                }
                finally {NotifyAll();}
            }
            void CheckSession(){cancellation.ThrowIfCancellationRequested();if(unauthorized)throw new OperationCanceledException(cancellation);}
            async Task<bool> ReadOrders()
            {
                return await Receive("주문",async()=>
                {
                    var orders=new List<AdminOrderV1>();string? cursor=null;
                    var pages = requestedOrderPages ?? pageCount;
                    for (var i = 0; i < pages; i++)
                    {
                        var page=await api.RequestAsync<OrderPageV1>(server,AdminToken,"orders?limit=50"+(cursor is null ? "":"&cursor="+Uri.EscapeDataString(cursor)),null,cancellation);
                        orders.AddRange(page.Orders);cursor=page.NextCursor;if(cursor is null)break;
                    }
                    CheckSession();
                    loadedOrders = orders.DistinctBy(order => order.OrderId).ToArray();
                    UpdatePalletRows();
                    nextCursor = cursor;
                    pageCount = pages;
                    PublishOrders(selectFirst: !ordersLoaded, retainOrderDetails: true);
                    ordersLoaded |= loadedOrders.Count > 0;
                });
            }
            // Each response updates its own list even when another endpoint fails.
            // All required snapshots must succeed in this round before process controls unlock.
            connected=false;
            var ordersTask=ReadOrders();
            var plantTask=Receive("공정",async()=>{var value=await api.RequestAsync<PlantV1>(server,AdminToken,"plant",null,cancellation);CheckSession();UpdatePlant(value);});
            var palletTask=Receive("팔레트",async()=>
            {
                var value=await api.RequestAsync<PalletPageV1>(server,AdminToken,"pallets?limit=100",null,cancellation);
                CheckSession();
                Replace(Pallets,value.Pallets);
                UpdatePalletRows();
            });
            var stockTask=Receive("재고",async()=>{var value=await api.RequestAsync<StockPageV1>(server,AdminToken,"stock?limit=100",null,cancellation);CheckSession();Replace(Stock,value.Items);stockFresh=true;stockReceivedAt=DateTimeOffset.Now;});
            var results=await Task.WhenAll(ordersTask,plantTask,palletTask,stockTask);
            cancellation.ThrowIfCancellationRequested();
            if(unauthorized)return;
            connected=results.All(ok=>ok);plantFresh=results[1];
            if (plantFresh)
            {
                var cycle = Plant?.CycleId;
                var inspectionReceived = await Receive("현재 회차 검사", () => UpdateLiveInspectionAsync(server, cancellation));
                if (!inspectionReceived && Plant?.CycleId == cycle)
                    liveInspectionState = LiveInspectionState.ReadFailed;
            }
            if (unauthorized) return;
            if(failures.Count==0)lastConnectedTime=DateTime.Now.ToString("HH:mm:ss");
            var lastStamp=lastConnectedTime is not null ? $" (마지막 갱신 {lastConnectedTime})" : "";
            ConnectionStatus=failures.Count==0 ? $"서버·DB 연결 · {lastConnectedTime} 갱신" : $"일부 조회 실패 · 마지막 수신 상태 유지{lastStamp} · "+string.Join(" / ",failures);
            if(plantFresh && ticketId is not null)
            {
                try
                {
                    var ticket=await api.RequestAsync<TicketV1>(server,AdminToken,"plant/actions/"+ticketId,null,cancellation);
                    cancellation.ThrowIfCancellationRequested();
                    ActionStatus=$"공정 요청 {ticket.State} · {ticket.PlantState}";
                    if(ticket.State is "COMPLETED" or "FAILED" or "STOPPED")
                    {
                        foreach(var key in requestIds.Where(pair=>pair.Value.ToString("D")==ticketId).Select(pair=>pair.Key).ToArray())requestIds.Remove(key);
                        ticketId=null;
                    }
                }
                catch(OperationCanceledException)when(cancellation.IsCancellationRequested){throw;}
                catch(HttpRequestException error)when(error.StatusCode==HttpStatusCode.Unauthorized)
                {
                    unauthorized=true;connected=plantFresh=false;SessionExpired?.Invoke();return;
                }
                catch(HttpRequestException error)when(error.StatusCode==HttpStatusCode.NotFound)
                {
                    ticketId=null;
                    ActionStatus="공정 요청 미접수 · 필요 시 다시 요청하세요.";
                }
                catch(Exception error)when(error is HttpRequestException or JsonException or IOException or OperationCanceledException)
                {
                    ActionStatus=$"공정 요청 상태 확인 지연 · 다음 주기 재확인 ({error.Message})";
                }
            }
            ticks++;
            if (selected is not null && (ticks % 2 == 0 || !historyLoaded || historyCursorInvalid))
                await Receive("주문 이력", () => LoadHistoryAsync(server, cancellation));
            if (IsSuperAdmin && (ticks == 1 || ticks % 5 == 0))
                await ReadAccountsAsync(server, cancellation);
        }
        catch(OperationCanceledException) when(cancellation.IsCancellationRequested){}
        catch(Exception error) when(error is HttpRequestException or JsonException or IOException or OperationCanceledException)
        {
            connected=false;
            var lastStamp=lastConnectedTime is not null ? $" · 마지막 갱신 {lastConnectedTime}" : "";
            ConnectionStatus=$"연결 끊김{lastStamp} · "+error.Message;
            if(error is HttpRequestException{StatusCode:HttpStatusCode.Unauthorized})SessionExpired?.Invoke();
        }
        finally
        {
            refreshing=false;
            // Keep the last displayed header while this refresh temporarily blocks controls.
            if (!cancellation.IsCancellationRequested)
                PublishHeaderStatus();
            NotifyAll();
        }
    }
    private async Task LoadHistoryAsync(Uri server,CancellationToken cancellation)
    {
        var id=selected!.OrderId;
        var page = await ReadLatestHistoryAsync(server, id, cancellation);
        if (page is null) return;
        await ReadChosenInspectionAsync();
        cancellation.ThrowIfCancellationRequested();
    }
    private async Task ReadFramesAsync(CancellationToken cancellation)
    {
        try
        {
            while(!cancellation.IsCancellationRequested)
            {
                frameAdvanced=false;await FramesAsync();
                // A single in-flight fetch continues as soon as it finishes. Waiting for
                // the next render tick would halve FPS when HTTP+decode just exceed 16ms.
                if(!frameAdvanced)await Task.Delay(connected?15:100,cancellation);
            }
        }
        catch(OperationCanceledException)when(cancellation.IsCancellationRequested){}
    }
    private async Task FramesAsync()
    {
        if(framesRefreshing || !plantFresh || polling is null)return;
        var cancellation=polling.Token;framesRefreshing=true;
        try
        {
            var server=new Uri(ServerAddress);
            // CAM2 is not used on this line.
            var cameras=new[]{"cam1","cam3","cam4"};
            bool unauthorized=false;

            static ImageSource? Decode(byte[] bytes)
            {
                using var stream=new MemoryStream(bytes);var bitmap=new BitmapImage();
                bitmap.BeginInit();bitmap.CacheOption=BitmapCacheOption.OnLoad;bitmap.StreamSource=stream;bitmap.EndInit();bitmap.Freeze();return bitmap;
            }

            async Task<(CameraFrameV1? Frame,ImageSource? Image,bool Changed,string Status)> FetchCameraAsync(string camera)
            {
                var active=(camera=="cam4" || CameraTabVisible) && Plant?.CameraReady.GetValueOrDefault(camera)==true;
                if(!active)return (null,null,false,"카메라 연결 대기");
                try
                {
                    var frame=await api.LiveFrameAsync(server,AdminToken,camera,cancellation,reportUnavailable:true);
                    cancellation.ThrowIfCancellationRequested();
                    if(frame is null)return (null,null,false,"카메라 연결 대기");
                    // Adding or removing the CAM3 inspection boxes can change the JPEG without a new capture.
                    var changed=frame.CapturedAt is null || !frameStamps.TryGetValue(camera,out var old) || old!=frame.CapturedAt
                        || (camera=="cam3" && !frame.Bytes.AsSpan().SequenceEqual(inspectionFrameBytes));
                    var image=changed ? await Task.Run(()=>Decode(frame.Bytes),cancellation) : null;
                    return (frame,image,changed,"");
                }
                catch(OperationCanceledException)when(cancellation.IsCancellationRequested){throw;}
                catch(HttpRequestException error)when(error.StatusCode==HttpStatusCode.Unauthorized)
                {
                    unauthorized=true;
                    return (null,null,false,"인증 만료");
                }
                catch(Exception error)when(error is HttpRequestException or IOException or JsonException or OperationCanceledException or NotSupportedException or FormatException or COMException)
                {
                    return (null,null,false,"수신 오류 · "+error.Message);
                }
            }

            var results=await Task.WhenAll(cameras.Select(FetchCameraAsync));
            cancellation.ThrowIfCancellationRequested();
            if(unauthorized){SessionExpired?.Invoke();return;}

            frameAdvanced=results.Any(item=>item.Changed);

            void ApplyCamera(int index,string propName,string statusPropName,Action<ImageSource?> setImg,Func<ImageSource?> getImg,Action<string> setStatus)
            {
                var item=results[index];
                setStatus(item.Status);
                Notify(statusPropName);
                if(item.Changed)
                {
                    setImg(item.Image);
                    if(index==0)qrFrameCount++;
                    if(index==1)inspectionFrameBytes=item.Frame!.Bytes;
                    Notify(propName);
                    frameStamps[cameras[index]]=item.Frame!.CapturedAt ?? "";
                }
                else if(item.Frame is null)
                {
                    frameStamps.Remove(cameras[index]);
                    if(index==1)inspectionFrameBytes=null;
                    if(getImg() is not null){setImg(null);Notify(propName);}
                }
            }

            ApplyCamera(0,nameof(Cam1),nameof(Cam1Status),v=>Cam1=v,()=>Cam1,s=>Cam1Status=s);
            ApplyCamera(1,nameof(Cam3),nameof(Cam3Status),v=>Cam3=v,()=>Cam3,s=>Cam3Status=s);
            ApplyCamera(2,nameof(Cam4),nameof(Cam4Status),v=>Cam4=v,()=>Cam4,s=>Cam4Status=s);

            if(frameClock.Elapsed.TotalSeconds>=1){qrDisplayFps=qrFrameCount/frameClock.Elapsed.TotalSeconds;qrFrameCount=0;frameClock.Restart();Notify(nameof(QrCameraTitle));}
        }
        catch(OperationCanceledException)when(cancellation.IsCancellationRequested){}
        finally{framesRefreshing=false;}
    }
    private async Task ActAsync(string key,Func<Guid,CancellationToken,Task> action,bool plantOnly=false)
    {
        if(busy || polling is null || !(plantOnly?plantFresh:connected))return;
        var cancellation=polling.Token;busy=true;
        ActionStatus="요청 전송 중 · 처리 결과를 확인하고 있습니다.";
        NotifyAll();
        if(!requestIds.TryGetValue(key,out var id)){id=Guid.NewGuid();requestIds[key]=id;}
        try{await action(id,cancellation);cancellation.ThrowIfCancellationRequested();requestIds.Remove(key);await RefreshAsync();}
        catch(OperationCanceledException)when(cancellation.IsCancellationRequested){}
        catch(Exception error)when(error is HttpRequestException or IOException or JsonException or OperationCanceledException)
        {
            ActionStatus=error.Message;
            if(error is HttpRequestException{StatusCode:HttpStatusCode.Unauthorized})SessionExpired?.Invoke();
        }
        finally{busy=false;NotifyAll();}
    }
    public Task AcceptAsync()=>CanAccept && selected is { } order ? ActAsync("accept:"+order.OrderId,async(id,ct)=>{await api.RequestAsync<AdminOrderV1>(new Uri(ServerAddress),AdminToken,$"orders/{order.OrderId}/accept",new{request_id=id},ct);ActionStatus="제작 수락을 저장했습니다.";}):Task.CompletedTask;
    public Task CancelAsync() => CancelAsync(selected?.OrderId);

    public Task CancelAsync(string? confirmedOrderId)
    {
        if (!CanCancel || selected is not { } order || order.OrderId != confirmedOrderId)
            return Task.CompletedTask;

        return ActAsync("cancel:" + order.OrderId, async (id, ct) =>
        {
            await api.RequestAsync<AdminOrderV1>(new Uri(ServerAddress), AdminToken,
                $"orders/{order.OrderId}/cancel", new { request_id = id }, ct);
            ActionStatus = "주문 취소·재고 복구를 저장했습니다.";
        });
    }
    public Task PlantActionAsync(string action)
    {
        var permitted=action switch { "START"=>CanStart, "PAUSE"=>CanPause, "RESUME"=>CanResume, _=>false };
        if(!permitted)return Task.CompletedTask;
        return ActAsync("plant:"+action,async(id,ct)=>
        {
            try
            {
                var ticket=await api.RequestAsync<TicketV1>(new Uri(ServerAddress),AdminToken,"plant/actions",new{request_id=id,action},ct);
                ticketId=ticket.RequestId;
                ActionStatus=$"요청 접수 {ticket.State} · 완료 대기";
            }
            catch(OperationCanceledException)when(ct.IsCancellationRequested){throw;}
            catch(HttpRequestException error)when(error.StatusCode is HttpStatusCode.BadRequest or HttpStatusCode.Unauthorized or HttpStatusCode.Forbidden or HttpStatusCode.NotFound or HttpStatusCode.Conflict or HttpStatusCode.UnprocessableEntity)
            {
                throw;
            }
            catch(Exception error)when(!ct.IsCancellationRequested)
            {
                // 접수 여부 불명: 같은 request_id를 유지하고(ActAsync가 키를 지우지 않도록 예외 유지) 다음 주기에 결과를 조회한다.
                ticketId=id.ToString("D");
                throw new HttpRequestException($"요청 응답 유실 · 다음 주기에서 처리 상태 재확인 중 ({error.Message})",error);
            }
        },plantOnly:action=="PAUSE");
    }
    public async Task RetryQrAsync(string action)
    {
        if(!(action switch { "READ_QR"=>CanReadQr, "SAVE_BINDING"=>CanSaveQr, _=>false }))return;
        if(polling is null || !Guid.TryParse(Plant?.CycleId,out var cycle) || !Guid.TryParse(Plant?.FeedQr?.ReadId,out var previousRead))return;
        var ct=polling.Token;
        var prior=retryAfterNotFound;
        var retry=prior is not null && prior.CycleId==cycle && prior.PreviousReadId==previousRead && prior.Action==action
            ? prior : new QrRetry(Guid.NewGuid(),cycle,previousRead,action);
        pendingQr=retry;retryAfterNotFound=null;retry.InFlight=true;
        qrActionStatus="QR 재시도 요청 중";NotifyAll();
        try
        {
            var ticket=await api.RequestAsync<QrTicketV1>(new Uri(ServerAddress),AdminToken,retry.Path,
                new{request_id=retry.RequestId,action,previous_read_id=previousRead},ct);
            ct.ThrowIfCancellationRequested();
            retry.CheckTicket(ticket);
            qrActionStatus="QR 재시도 접수 · 결과 조회 중";
        }
        catch(OperationCanceledException)when(ct.IsCancellationRequested){return;}
        catch(Exception error)when(error is HttpRequestException or IOException or JsonException or OperationCanceledException)
        {
            if(ct.IsCancellationRequested)return;
            if(error is HttpRequestException{StatusCode:HttpStatusCode.Unauthorized})
            {pendingQr=null;SessionExpired?.Invoke();return;}
            if(error is HttpRequestException{StatusCode:HttpStatusCode.BadRequest or HttpStatusCode.Forbidden or HttpStatusCode.NotFound or HttpStatusCode.Conflict or HttpStatusCode.UnprocessableEntity})
            {pendingQr=null;qrActionStatus="QR 재시도 거부 · "+error.Message;return;}
            qrActionStatus="QR 재시도 접수 여부 확인 중 · "+error.Message;
        }
        finally{retry.InFlight=false;NotifyAll();}
        await RefreshAsync();
    }

    private async Task CheckQrRetryAsync(CancellationToken ct)
    {
        if(pendingQr is not {} retry || retry.InFlight)return;
        retry.InFlight=true;
        try
        {
            var ticket=await api.RequestAsync<QrTicketV1>(new Uri(ServerAddress),AdminToken,
                $"{retry.Path}/{retry.RequestId}",null,ct);
            ct.ThrowIfCancellationRequested();
            retry.CheckTicket(ticket);
            qrActionStatus="QR 재시도 "+(ticket.State switch {
                "COMPLETED"=>"완료", "FAILED"=>"실패", "STOPPED"=>"정지",
                "UNKNOWN"=>"결과 미확인 · 상태 조회 중", "RUNNING"=>"진행 중", _=>"접수 · 결과 조회 중"});
            if(ticket.State is "COMPLETED" or "FAILED" or "STOPPED")pendingQr=null;
        }
        catch(OperationCanceledException)when(ct.IsCancellationRequested){}
        catch(Exception error)when(error is HttpRequestException or IOException or JsonException or OperationCanceledException)
        {
            if(ct.IsCancellationRequested)return;
            if(error is HttpRequestException{StatusCode:HttpStatusCode.Unauthorized})
            {pendingQr=null;SessionExpired?.Invoke();return;}
            if(retry.ReadId is null && error is HttpRequestException{StatusCode:HttpStatusCode.NotFound})
            {
                pendingQr=null;retryAfterNotFound=retry;
                qrActionStatus="QR 재시도 접수 기록 없음 · 같은 회차·판독 묶음은 같은 요청 번호로 다시 시도할 수 있습니다.";
            }
            else qrActionStatus="QR 재시도 결과 미확인 · 상태 재조회 중 · "+error.Message;
        }
        finally{retry.InFlight=false;NotifyAll();}
    }
    public Task LoadMoreAsync() =>
        CanLoadMore ? RefreshSnapshotsAsync(pageCount + 1) : Task.CompletedTask;
    private void NotifyAll()
    {
        Notify(nameof(CanOpenManagement));
        Notify(nameof(CanEditRestock));
        foreach(var name in new[]{nameof(HeaderDevices),nameof(ProcessDetail),nameof(ProcessSteps)})Notify(name);
        Notify(nameof(StartUnavailableReason));
        Notify(nameof(CycleBadges));
        Notify(nameof(PreviousInspectionLabel));
        Notify(nameof(OperatingModeLabel));
        foreach(var name in new[]{nameof(Cam1Status),nameof(Cam3Status),nameof(Cam4Status),nameof(InspectionCameraTitle),nameof(ProcessCaption)})Notify(name);
        foreach(var name in new[]{nameof(Plant),nameof(Summary),nameof(CycleInfo),nameof(EnvironmentLabel),nameof(ConnectionStatus),nameof(ActionStatus),nameof(Alert),nameof(Inspection),nameof(InspectionSummary),nameof(QrSummary),nameof(CanAccept),nameof(CanCancel),nameof(CanStart),nameof(CanPause),nameof(CanResume),nameof(CanReadQr),nameof(CanSaveQr),nameof(CanLoadMore),nameof(CanAdminister),nameof(OrderCount),nameof(PalletCount)})Notify(name);
        Notify(nameof(OrderPagingStatus));
        Notify(nameof(CanLoadMoreHistory));
        NotifyReconcile();
        Notify(nameof(CanViewImage));
        Notify(nameof(CanDeleteImage));
        Notify(nameof(InspectionContext));
        Notify(nameof(InspectionScopeLabel));
        NotifyAccounts();
        NotifyReturn();Settlement.RefreshAccess();
    }
    public event PropertyChangedEventHandler? PropertyChanged;
    private void Notify([CallerMemberName]string? name=null)=>PropertyChanged?.Invoke(this,new(name));
}
