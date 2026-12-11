using System.Net;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Windows;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Threading;
using RobotFactory.Admin.Services;
using RobotFactory.Admin.ViewModels;

static partial class Program
{
    [STAThread]
    static int Main(string[] args)
    {
        // Each scenario opens and closes its own windows. Only the harness ends the WPF lifetime.
        var application=new Application { ShutdownMode=ShutdownMode.OnExplicitShutdown };
        var dispatcher=Dispatcher.CurrentDispatcher;
        SynchronizationContext.SetSynchronizationContext(new DispatcherSynchronizationContext(dispatcher));
        var exit=0;
        dispatcher.BeginInvoke(async()=>
        {
            try
            {
                if (args is ["--cameras-inspection"])
                    await RunCameraInspection();
                else if(args is ["--layout"])
                    await RunLayout();
                else if(args is ["--stock-selection"])
                    await RunStockSelection();
                else if(args is ["--stock-settlement"])
                {
                    await RunStockSettlement();
                    await RunSettlementDetails();
                }
                else
                {
                    CheckRotation();await Run();await RunQr();await RunReadOnlyQr();await RunStandardCameraQr();await RunVideoMapping();await RunPlant();await RunQrTickets();await RunOrderHistory();await RunOrderDetailsRetention();await RunResilience();await RunInspectionManagement();await RunCameraInspection();await RunReviewFixes();await RunSecondReviewFixes();await RunThirdReviewFixes();await RunStockSettlement();await RunSettlementDetails();await RunStockSelection();await RunLayout();
                }
                Console.WriteLine(args is ["--cameras-inspection"]
                    ? "WPF regression: camera/inspection checks passed (mock HTTP/JPEG, no hardware)."
                    : args is ["--layout"] ? "WPF regression: layout, window lifecycle and operator controls passed (mock HTTP/JPEG, no hardware)."
                    : args is ["--stock-selection"] ? "WPF regression: stock selection polling and permission checks passed (mock HTTP, no hardware)."
                    : args is ["--stock-settlement"] ? "WPF regression: stock, pallet return, operations report and PDF checks passed (mock HTTP, no hardware)."
                    : "WPF regression: dashboard, cameras/inspection, QR ROI, video mapping, history, resilience, permissions, stock/settlement and layout passed (mock HTTP/JPEG, no hardware).");
            }
            catch(Exception error){Console.Error.WriteLine(error);exit=1;}
            finally{application.Shutdown(exit);dispatcher.BeginInvokeShutdown(DispatcherPriority.Background);}
        });
        Dispatcher.Run();return exit;
    }
    static void Check(bool condition,string message){if(!condition)throw new Exception(message);}
    static void CheckRotation()
    {
        Check(HubNames.Label(3)=="3번 서울 HUB" && HubNames.Label(4)=="4번 대전 HUB" && HubNames.Label(5)=="5번 천안 HUB","updated hub display names");
        var source=new Rect(.2,.6,.4,.3);var display=VideoOrientation.ToDisplay(source);
        Check(Math.Abs(display.X-.1)<1e-9 && Math.Abs(display.Y-.2)<1e-9 && Math.Abs(display.Width-.3)<1e-9 && Math.Abs(display.Height-.4)<1e-9,"clockwise ROI rectangle");
        var a=VideoOrientation.ToSource(display.TopLeft);var b=VideoOrientation.ToSource(display.BottomRight);
        Check(Math.Abs(a.X-source.X)<1e-9 && Math.Abs(a.Y-source.Bottom)<1e-9 && Math.Abs(b.X-source.Right)<1e-9 && Math.Abs(b.Y-source.Y)<1e-9,"rotated selection maps back to original ROI");
        var bounds=VideoOrientation.ImageBounds(new Size(1000,500),1920,1080);
        Check(Math.Abs(bounds.Height-500)<1e-9 && Math.Abs(bounds.Width-281.25)<1e-9 && Math.Abs(bounds.X-359.375)<1e-9,"portrait rotated image letterbox geometry");
    }
    static async Task RunVideoMapping()
    {
        using var wire=new MockServer{VideoReady=true};using var http=new HttpClient(wire);
        var view=new DashboardViewModel(new FactoryApiClient(http)){AdminToken="test-only",OrderState="전체"};
        try
        {
            await view.StartAsync();await Until(()=>view.Cam1 is not null && view.Cam3 is not null && view.Cam4 is not null);
            Check(((BitmapSource)view.Cam1!).PixelWidth==8 && ((BitmapSource)view.Cam3!).PixelWidth==8,"CAM1 and CAM3 both show their full assigned camera");
            Check(new[]{1,3,4}.All(index=>wire.SeenFrames.Contains($"cameras/CAM{index}/frame")) &&
                !wire.SeenFrames.Contains("cameras/CAM2/frame") && !wire.SeenFrames.Contains("qr-roi/frame"),
                "camera snapshots use CAM1/CAM3/CAM4 only (CAM2 removed); ROI has a dedicated reader");

            var raw = view.Cam3;
            var qr = view.Cam1;
            // The mock camera always replies with the same X-Captured-At value.
            wire.InspectionBoxes = true;
            await Until(() => view.Cam3 is not null && !ReferenceEquals(view.Cam3, raw));
            var annotated = view.Cam3;
            Check(ReferenceEquals(view.Cam1, qr), "inspection boxes do not refresh CAM1");
            wire.InspectionBoxes = false;
            await Until(() => view.Cam3 is not null && !ReferenceEquals(view.Cam3, annotated));
        }
        finally{view.Stop();}
    }
    static async Task RunPlant()
    {
        using var wire=new MockServer{HistoricalOrderCycle="00000000-0000-4000-8000-000000000009"};using var http=new HttpClient(wire);
        var view=new DashboardViewModel(new FactoryApiClient(http)){AdminToken="test-only",OrderState="전체"};
        try
        {
            await view.StartAsync();
            Check(view.SelectedOrder?.PalletId=="PALLET-08" && view.QrSummary.Contains("회차 대기"),"the selected historical order does not supply the live feed QR");
            Check(view.CanStart,"WPF starts through normal plant readiness");
            Check(view.HeaderDevices.Single().DeviceId=="LINE","LINE readiness comes from the plant snapshot");
            await view.PlantActionAsync("START");
            Check(wire.LastAction=="START" && wire.LastPostPath=="plant/actions","top start uses the standard plant API");
            wire.State="RUNNING";
            wire.CycleId="00000000-0000-4000-8000-000000000010";
            foreach(var (stage,index) in new[]{("DISPENSING",0),("TO_ASSEMBLY",1),("WAIT_FEED_QR",1),
                ("ASSEMBLING",2),("INSPECTING",2),("TO_PICKUP",2)})
            {
                wire.Stage=stage;
                await view.RefreshAsync();
                Check(view.ProcessSteps.Count==5 && view.ProcessSteps[index].Active,"plant progress highlights "+stage);
                Check(view.ProcessSteps.Take(index).All(step=>step.Completed),"previous stages completed before "+stage);
                Check(!view.ProcessSteps[^1].Completed,"conveyor waits for IR2 stop evidence");
                Check(!view.CanStart && view.CanPause && !view.CanResume,"running cycle permits pause and blocks duplicate start");
                if(stage=="WAIT_FEED_QR")
                {
                    wire.FeedState="UNREADABLE";await view.RefreshAsync();
                    Check(view.Summary.Contains("재판독") && view.CanReadQr && !view.ProcessSteps[2].Active,"QR reader failure holds the QR step");
                    Check(view.QrSummary.Contains("판독 실패") && !view.QrSummary.Contains("PALLET-08"),"the current read failure never displays another cycle's pallet");
                    var posts=wire.Posts;
                    await view.RetryQrAsync("SAVE_BINDING");
                    wire.State="PAUSED";await view.RefreshAsync();
                    await view.RetryQrAsync("READ_QR");
                    Check(!view.CanReadQr && wire.Posts==posts,"paused or incompatible QR retries must not be submitted");
                    wire.State="RUNNING";
                    wire.FeedState="SAVE_FAILED";await view.RefreshAsync();
                    Check(view.Summary.Contains("저장") && view.CanSaveQr && !view.ProcessSteps[1].Completed,"DB save failure holds the QR step");
                    wire.FeedState=null;
                }
                if(stage=="TO_ASSEMBLY")
                {
                    wire.FeedState="BOUND";wire.PalletCycle=wire.HistoricalOrderCycle;await view.RefreshAsync();
                    Check(view.QrSummary.Contains("번호 조회 대기") && !view.QrSummary.Contains("PALLET-"),"a stale pallet snapshot cannot be matched to the new cycle");
                    wire.PalletCycle=wire.CycleId;await view.RefreshAsync();
                    Check(view.QrSummary.Contains("PALLET-01") && !view.QrSummary.Contains("PALLET-08"),"the live QR uses the pallet assigned to the active cycle");
                }
                if(stage=="ASSEMBLING")
                {
                    Check(view.Summary.Contains("대기 자세"),"hardware waits for actual arm standby");
                    wire.EnvironmentName="SIMULATION";await view.RefreshAsync();
                    Check(view.ProcessSteps[2].Label=="조립/검사" && view.Summary.Contains("모의"),"simulation labels its arm work in detailed status");
                    wire.EnvironmentName="HARDWARE";
                }
            }
            foreach (var completedStage in new[] { "TO_PICKUP", "PICKING_UP", "DELIVERING", "UNLOADING", "RETURNING" })
            {
                wire.Stage = completedStage;
                await view.RefreshAsync();
                Check(view.CycleBadges[2] is { Status: "검사 완료", Tone: "Passed" },
                    "post-inspection stages retain the completed YOLO badge: " + completedStage);
                Check(view.HeaderSummary.Length < 24, "release title stays concise at " + completedStage);
            }
            wire.Stage="PICKING_UP";await view.RefreshAsync();
            Check(view.ProcessSteps[2].Active && !view.ProcessSteps[3].Active,"AGV pickup waits for command acceptance");
            wire.AgvAccepted=true;await view.RefreshAsync();
            Check(view.ProcessSteps[3].Active,"AGV receipt activates the pickup step");
            wire.Stage="UNLOADING";await view.RefreshAsync();
            Check(view.ProcessSteps[3].Completed && !view.ProcessSteps[4].Completed,"unload waits for completion evidence");
            wire.Stage="RETURNING";await view.RefreshAsync();
            Check(view.ProcessSteps.All(step=>step.Completed && !step.Active),"return stage confirms unload completion");
            await view.PlantActionAsync("PAUSE");
            Check(wire.LastAction=="PAUSE" && wire.LastPostPath=="plant/actions","top stop uses the standard plant API");
            wire.State="PAUSED";await view.RefreshAsync();
            await view.PlantActionAsync("RESUME");
            Check(wire.LastAction=="RESUME" && wire.LastPostPath=="plant/actions","top resume uses the standard plant API");
            wire.State="READY";wire.Stage="READY";wire.CycleId=null;
            await view.RefreshAsync();
            Check(view.Summary.Contains("다음 작업 대기") && view.ProcessSteps.All(step=>step.Completed),"last confirmed conveyor completion remains visible at ready");
            wire.State="RUNNING";wire.Stage="DISPENSING";wire.CycleId="00000000-0000-4000-8000-000000000011";
            await view.RefreshAsync();
            Check(view.ProcessSteps[0].Active && view.ProcessSteps.All(step=>!step.Completed),"the next cycle clears completion");
            wire.Fail="plant";await view.RefreshAsync();
            Check(!view.CanStart && !view.CanPause && view.ProcessSteps.All(step=>!step.Active && !step.Completed),"failed plant snapshot clears live progress and blocks actions");
            Check(view.QrSummary.Contains("공정 상태 확인 대기"),"failed plant snapshots clear the live QR summary");
            Check(!wire.RequestedBench,"the WPF must never request the legacy bench endpoints");
        }
        finally{view.Stop();}
    }
    static async Task Until(Func<bool> condition)
    {
        for(var i=0;i<150;i++){if(condition())return;await Task.Delay(20);}
        throw new Exception("Timed out waiting for live QR state");
    }
    static async Task RunQrTickets()
    {
        using var wire=new MockServer{CycleId=Guid.NewGuid().ToString(),State="RUNNING",Stage="WAIT_FEED_QR",FeedState="UNREADABLE"};
        using var http=new HttpClient(wire);
        var view=new DashboardViewModel(new FactoryApiClient(http)){AdminToken="test-only",OrderState="전체"};
        view.SessionExpired+=view.ClearSession;
        try
        {
            await view.StartAsync();
            wire.DropQrPostReply=true;wire.QrGetStatus=HttpStatusCode.ServiceUnavailable;
            await view.RetryQrAsync("READ_QR");
            Check(wire.QrPosts.Count==1 && wire.QrGets>0 && !view.CanReadQr && view.ActionStatus.Contains("미확인"),"a lost POST reply polls the original ticket without repeating the POST");
            wire.Company="ticket-outage";await view.RefreshAsync();await view.RetryQrAsync("READ_QR");
            Check(view.Orders.Single().Company=="ticket-outage" && wire.QrPosts.Count==1,"ticket failure neither blocks snapshots nor resends the command");
            wire.DropQrPostReply=false;wire.QrGetStatus=HttpStatusCode.OK;wire.QrTicketState="RUNNING";
            await view.RefreshAsync();Check(view.ActionStatus.Contains("진행 중"),"the lookup recovers the read ID for the accepted request");
            wire.Fail="pallets";wire.QrTicketState="COMPLETED";
            foreach(var field in new[]{"request","cycle","read"})
            {
                wire.QrMismatch=field;await view.RefreshAsync();
                Check(view.ActionStatus.Contains("미확인") && !view.ActionStatus.Contains("QR 재시도 완료"),"tickets with unrelated "+field+" cannot finish the retry");
            }
            wire.QrMismatch="";wire.QrTicketState="UNKNOWN";await view.RefreshAsync();
            Check(view.ActionStatus.Contains("미확인") && !view.CanReadQr,"UNKNOWN remains queued for lookup");
            wire.QrTicketState="COMPLETED";await view.RefreshAsync();
            Check(view.ActionStatus.Contains("QR 재시도 완료") && wire.QrPosts.Count==1,"a confirmed ticket completes even with the pallet endpoint offline");
            var gets=wire.QrGets;await view.RefreshAsync();Check(wire.QrGets==gets,"completed tickets stop polling");

            wire.Fail="";wire.FeedState="SAVE_FAILED";await view.RefreshAsync();
            wire.DropQrPostReply=true;wire.QrGetStatus=HttpStatusCode.NotFound;
            await view.RetryQrAsync("SAVE_BINDING");
            Check(view.CanSaveQr && view.ActionStatus.Contains("접수 기록 없음"),"a missing record allows the operator to retry explicitly");
            wire.DropQrPostReply=false;wire.QrGetStatus=HttpStatusCode.OK;wire.QrTicketState="FAILED";
            await view.RetryQrAsync("SAVE_BINDING");
            Check(wire.QrPosts.Count==3 && wire.QrPosts[1]==wire.QrPosts[2] && view.ActionStatus.Contains("QR 재시도 실패"),"a manual replay keeps its original request ID and displays the failure");
            wire.QrGetStatus=HttpStatusCode.Unauthorized;await view.RetryQrAsync("SAVE_BINDING");
            Check(view.AdminToken=="" && !view.CanSaveQr && !view.ActionStatus.Contains("QR 재시도"),"ticket authentication failure clears session-owned tracking");
            gets=wire.QrGets;view.AdminToken="new-session";await view.StartAsync();
            Check(wire.QrGets==gets,"a new session does not poll the previous session's ticket");
        }
        finally{view.Stop();}
    }
    static async Task RunQr()
    {
        using var wire=new MockServer{VideoReady=true};using var http=new HttpClient(wire);var expired=false;
        using var view=new QrRoiViewModel(new Uri("http://127.0.0.1:8000"),"test-only",()=>expired=true,new FactoryApiClient(http),canConfigure:true);
        view.Start();await Until(()=>view.QrText=="PALLET-01" && view.FullFrame is not null);
        Check(view.CanSetRoi && view.Details.Contains("CLAHE"),"live ROI and correction metadata");
        await view.SetRoiAsync([.1,.2,.5,.4]);Check(wire.Revision==1 && view.Roi[0]==.1,"ROI saves revision and normalized coordinates");
        wire.QrState="NO_FRAME";await Until(()=>view.QrText=="—");
        Check(view.FullFrame is not null,"missing decoder evidence clears the QR text while the standard JPEG is still available");
        wire.VideoReady=false;await Until(()=>view.FullFrame is null && view.RoiFrame is null);
        wire.Fail="qr-roi/status";wire.Unauthorized=true;await Until(()=>expired);Check(!view.CanSetRoi,"401 disables ROI operations");
    }
    static async Task RunReadOnlyQr()
    {
        using var wire=new MockServer{VideoReady=true};using var http=new HttpClient(wire);
        using var view=new QrRoiViewModel(new Uri("http://127.0.0.1:8000"),"test-only",()=>{},new FactoryApiClient(http));
        view.Start();await Until(()=>view.QrText=="PALLET-01" && view.RoiFrame is not null);
        Check(!view.CanSetRoi,"the ordinary admin can view the configured ROI");
        await view.SetRoiAsync([.25,0,.5,.5]);
        Check(wire.RoiWrites==0 && view.Roi.SequenceEqual(new double[]{0,0,1,1}),"the ordinary admin cannot change the configured ROI");
    }
    static async Task RunStandardCameraQr()
    {
        using var wire=new MockServer{VideoReady=true,StandardCameraOnly=true};
        using var http=new HttpClient(wire);var expired=false;
        using var view=new QrRoiViewModel(new Uri("http://127.0.0.1:8000"),"test-only",()=>expired=true,new FactoryApiClient(http));
        view.Start();
        await Until(()=>wire.MissingRoiStatus && view.FullFrame is BitmapSource{PixelWidth:8,PixelHeight:6} && view.CanSetRoi);
        await view.SetRoiAsync([.25,0,.5,.5]);
        await Until(()=>view.RoiFrame is BitmapSource{PixelWidth:4,PixelHeight:3});
        var full=(BitmapSource)view.FullFrame!;var roi=(BitmapSource)view.RoiFrame!;
        var expected=ReadPixels(full,new Int32Rect(2,0,4,3));
        var actual=ReadPixels(roi,new Int32Rect(0,0,4,3));
        Check(actual.SequenceEqual(expected) && !actual.SequenceEqual(ReadPixels(full,new Int32Rect(0,0,4,3))),
            "the preview shows pixels from the selected region of the displayed CAM1 frame");
        Check(wire.RoiWrites==0 && wire.SeenFrames.All(path=>path=="cameras/CAM1/frame"),
            "a local preview never sends an ROI write or requests another camera");
        wire.Fail="cameras/CAM1/frame";wire.Unauthorized=true;
        await Until(()=>expired);
        Check(!view.CanSetRoi,"an unauthorized standard JPEG ends the session");
    }
    static byte[] ReadPixels(BitmapSource image,Int32Rect area)
    {
        var converted=new FormatConvertedBitmap(image,PixelFormats.Bgra32,null,0);
        var stride=area.Width*4;
        var pixels=new byte[stride*area.Height];
        converted.CopyPixels(area,pixels,stride,0);
        return pixels;
    }
    static async Task Run()
    {
        using var wire=new MockServer();using var http=new HttpClient(wire);
        var view=new DashboardViewModel(new FactoryApiClient(http)){AdminToken="test-only",OrderState="전체"};
        view.SessionExpired+=view.ClearSession;
        try
        {
            await view.StartAsync();Check(view.Orders.Single().Company=="old" && view.CanAccept,"initial snapshots");
            var headerWarnings = new List<string>();
            view.PropertyChanged += (_, change) =>
            {
                if (change.PropertyName == nameof(view.HeaderWarning))
                    headerWarnings.Add(view.HeaderWarning);
            };
            await view.RefreshAsync();
            Check(headerWarnings.Count > 0 && headerWarnings.All(string.IsNullOrEmpty),
                "successful refreshes do not flash a connection warning while controls are gated");
            wire.Company="new";wire.Fail="pallets";await view.RefreshAsync();
            Check(view.HeaderWarning.Contains("서버·DB 조회에 실패"), "confirmed refresh failures are still displayed");
            Check(view.Orders.Single().Company=="new" && view.Pallets.Count==1,"pallet failure must preserve pallets and update orders");
            Check(!view.CanAccept && !view.CanStart,"stale required data must block process controls");
            await view.AcceptAsync();Check(wire.Posts==0,"direct action must also be blocked");
            Check(view.CanPause,"standard plant pause stays available with a fresh plant snapshot");
            await view.PlantActionAsync("PAUSE");Check(wire.LastAction=="PAUSE","plant pause survives pallet failure");
            wire.Fail="orders";wire.Stage="TO_ASSEMBLY";wire.Units=17;await view.RefreshAsync();
            Check(view.Plant?.Stage=="TO_ASSEMBLY" && view.Stock.Single().AvailableUnits==17 && view.Orders.Single().Company=="new","order failure must not block plant or stock");
            wire.Fail="stock";wire.Company="stock-failure";await view.RefreshAsync();
            Check(view.Orders.Single().Company=="stock-failure" && !view.CanAccept,"stock failure independent update");
            wire.Fail="plant";wire.Company="plant-failure";await view.RefreshAsync();
            Check(view.Orders.Single().Company=="plant-failure" && !view.CanStart,"plant failure independent update");
            wire.Fail="";await view.RefreshAsync();Check(view.CanAccept,"recovery unlocks only after fresh snapshots");
            Check(view.HeaderWarning == "", "successful recovery clears the header warning");
            wire.Fail="pallets";wire.Unauthorized=true;await view.RefreshAsync();
            Check(view.Orders.Count==0 && !view.CanAccept && !view.CanPause && view.AdminToken=="","401 must revoke the whole UI session");
        }
        finally{view.Stop();}
    }
    static async Task RunOrderDetailsRetention()
    {
        using var wire = new MockServer();
        using var http = new HttpClient(wire);
        var view = new DashboardViewModel(new FactoryApiClient(http)) { AdminToken = "test-only", CameraTabVisible = false };
        try
        {
            await view.StartAsync();
            var orderId = view.SelectedOrder?.OrderId;
            Check(orderId is not null && view.CanAccept, "pending order is selected");
            wire.OrderFactoryStatus = "QUEUED";
            await view.AcceptAsync();
            Check(wire.LastPostPath?.EndsWith("/accept") == true && view.Orders.Count == 0 && view.SelectedOrder is null &&
                view.OrderShownInDetails is { FactoryStatus: "QUEUED" } && view.OrderShownInDetails.OrderId == orderId &&
                !view.CanAccept && !view.CanCancel, "accept keeps only the details visible outside the pending filter");
            wire.OrderFactoryStatus = "IN_PROGRESS";
            await view.PlantActionAsync("START");
            Check(wire.LastAction == "START" && view.OrderShownInDetails is { FactoryStatus: "IN_PROGRESS" } &&
                view.OrderShownInDetails.OrderId == orderId, "start keeps the same order visible with its new status");
            view.OrderState = "전체";
            Check(view.OrderShownInDetails is null, "an explicit filter change clears the retained order details");
        }
        finally { view.Stop(); }
    }

    static async Task RunResilience()
    {
        using var wire=new MockServer{VideoReady=true,FailCamera="cameras/CAM4/frame"};
        using var http=new HttpClient(wire);
        var view=new DashboardViewModel(new FactoryApiClient(http)){AdminToken="test-only",OrderState="전체"};
        try
        {
            await view.StartAsync();
            // 1. 설비 Mode 표시 확인
            Check(view.HeaderDevices.Any(d=>d.DeviceId=="LINE" && d.DisplayMode=="자동"),"device mode must display Korean label");
            // 2. 카메라 1대(CAM4) 오류 시 다른 카메라(CAM1, CAM3) 정상 유지
            await Until(()=>view.Cam1 is not null && view.Cam3 is not null && view.Cam4Status.StartsWith("수신 오류"));
            Check(view.Cam4 is null && view.Cam4Status.StartsWith("수신 오류"),"failed camera shows isolated error without turning off other cameras");
            Check(view.Cam1 is not null && view.Cam3 is not null,"healthy cameras stay active when one camera fails");
            Check(view.Cam4Status.Contains("camera error [INTERNAL_ERROR] · NONE"),"camera error shows contract code/message/retry");
            // 2-1. 준비된 카메라의 503(DEVICE_UNAVAILABLE)은 대기가 아닌 규약 오류로 표시
            wire.FailCamera="cameras/CAM3/frame";wire.FailCameraStatus=HttpStatusCode.ServiceUnavailable;
            await Until(()=>view.Cam3 is null && view.Cam4 is not null);
            Check(view.Cam3Status.Contains("카메라 영상을 수신하지 못했습니다. [DEVICE_UNAVAILABLE] · QUERY_FIRST"),"ready camera 503 shows contract message instead of waiting");
            Check(view.Cam4Status=="","recovered camera clears its error status");
            wire.FailCamera="";wire.FailCameraStatus=HttpStatusCode.InternalServerError;
            // 3. 통신 끊김 시 마지막 갱신 시각 보존
            wire.Fail="orders";await view.RefreshAsync();
            Check(view.ConnectionStatus.Contains("마지막 갱신"),"partial failure preserves last connected timestamp");
            wire.Fail="";await view.RefreshAsync();
            // 4. 공정 요청 응답 유실 시 다음 주기 자동 복구
            wire.DropPlantPostReply=true;
            await view.PlantActionAsync("START");
            Check(wire.LastAction=="START","plant action reached server before reply dropped");
            Check(view.ActionStatus.StartsWith("요청 응답 유실"),"lost reply shows re-check notice instead of raw error");
            wire.DropPlantPostReply=false;
            // 공정 조회만 성공하고 주문 조회는 실패해도 요청 ID로 결과를 조회한다.
            wire.Fail="orders";
            await view.RefreshAsync();
            Check(view.ActionStatus.Contains("COMPLETED"),"lost plant action reply recovers via ticket polling while only plant snapshot is fresh");
            wire.Fail="";
            // 5. 실제 DashboardView QrPreview 바인딩에서 CAM1 503 DEVICE_UNAVAILABLE 표시 -> CAM3·CAM4 유지 -> 복구 검증
            wire.FailCamera="cameras/CAM1/frame";wire.FailCameraStatus=HttpStatusCode.ServiceUnavailable;
            if(Application.Current is null)_=new Application();
            Application.Current!.Resources.MergedDictionaries.Add(new ResourceDictionary{Source=new Uri("pack://application:,,,/RobotFactory.Admin;component/Resources/Theme.xaml")});
            var viewControl=new RobotFactory.Admin.Views.DashboardView{DataContext=view};
            var qrGrid=(System.Windows.Controls.Grid)viewControl.FindName("QrPreview");
            var qrText=(System.Windows.Controls.TextBlock)qrGrid.Children[0];
            using var qrVm=new QrRoiViewModel(new Uri(view.ServerAddress),view.AdminToken,view.ReportSessionExpired,new FactoryApiClient(http));
            qrGrid.DataContext=qrVm;
            qrVm.Start();
            await Until(()=>qrText.Text.Contains("DEVICE_UNAVAILABLE"));
            Check(qrVm.RoiFrame is null && qrText.Text.Contains("카메라 영상을 수신하지 못했습니다. [DEVICE_UNAVAILABLE] · QUERY_FIRST"),"CAM1 QrPreview bound TextBlock displays 503 DEVICE_UNAVAILABLE");
            Check(view.Cam3 is not null && view.Cam4 is not null,"CAM3 and CAM4 remain active while CAM1 fails");
            Check(viewControl.FindName("CameraGrid") is System.Windows.Controls.Grid grid && grid.Children.Count==3,"dashboard shows CAM1, CAM3 and CAM4 only");
            wire.FailCamera="";wire.FailCameraStatus=HttpStatusCode.InternalServerError;
            await Until(()=>qrVm.RoiFrame is not null && qrText.Text=="");
            Check(qrVm.RoiFrame is not null && qrText.Text=="","CAM1 QrPreview recovers frame and clears error text");
        }
        finally{view.Stop();}
    }
}
sealed class MockServer:HttpMessageHandler
{
    public string Company="old",Fail="",FailCamera="",Stage="READY",State="READY";
    public int Units=8,Posts,Revision,RoiWrites;
    public string QrState="READ";
    public double[] Roi=[0,0,1,1];
    public bool Unauthorized;
    public bool VideoReady,InspectionBoxes;
    public bool AgvAccepted;
    public bool StandardCameraOnly,MissingRoiStatus;
    public bool DropQrPostReply,DropPlantPostReply;
    public HttpStatusCode QrGetStatus=HttpStatusCode.OK;
    public HttpStatusCode FailCameraStatus=HttpStatusCode.InternalServerError;
    public List<Guid> QrPosts=[];
    public List<string> QrActions=[];
    public int QrGets;
    public Guid QrTicketRead;
    public string QrTicketState="RUNNING",QrMismatch="";
    public string EnvironmentName="HARDWARE";
    public DateTimeOffset? PlantUpdatedAt;
    public string OrderFactoryStatus="PENDING";
    public bool RequestedBench;
    public string? LastAction,LastPostPath,CycleId,FeedState,HistoricalOrderCycle,PalletCycle;
    public List<string> SeenFrames=[];
    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,CancellationToken cancellation)
    {
        var path=request.RequestUri!.AbsolutePath.Replace("/api/v1/","");
        RequestedBench|=path.StartsWith("wireless-test/");
        if(path.EndsWith("/frame"))SeenFrames.Add(path);
        if(path=="qr-roi/roi" && request.Method==HttpMethod.Put)RoiWrites++;
        if(StandardCameraOnly && path.StartsWith("qr-roi/"))
        {
            MissingRoiStatus|=path=="qr-roi/status";
            return new HttpResponseMessage(HttpStatusCode.NotFound){Content=new StringContent("<html>Not found</html>",Encoding.UTF8,"text/html")};
        }
        var status=HttpStatusCode.OK;
        object data;
        object Order() => new{order_id="00000000-0000-4000-8000-000000000001",spec=new{target_head_id="H1",target_arm_l_id="L1",target_arm_r_id="R1"},company=Company,phone="test",address="test",target_station=3,cycle_id=HistoricalOrderCycle,pallet_id=HistoricalOrderCycle is null ? null : "PALLET-08",factory_status=HistoricalOrderCycle is null ? OrderFactoryStatus : "COMPLETED",created_at=DateTimeOffset.UtcNow,updated_at=DateTimeOffset.UtcNow};
        if(path==Fail){status=Unauthorized?HttpStatusCode.Unauthorized:HttpStatusCode.ServiceUnavailable;data=new{code="DEVICE_UNAVAILABLE",message="mock failure",retry="QUERY_FIRST",trace_id=Guid.NewGuid()};}
        else if(path==FailCamera)
        {
            status=FailCameraStatus;
            data=status==HttpStatusCode.ServiceUnavailable
                ? new{code="DEVICE_UNAVAILABLE",message="카메라 영상을 수신하지 못했습니다.",retry="QUERY_FIRST",trace_id=Guid.NewGuid()}
                : new{code="INTERNAL_ERROR",message="camera error",retry="NONE",trace_id=Guid.NewGuid()};
        }
        else if(path.Contains("/qr-retry"))
        {
            var parts=path.Split('/');
            var cycle=Guid.Parse(parts[1]);
            Guid id;
            if(request.Method==HttpMethod.Post)
            {
                using var body=JsonDocument.Parse(await request.Content!.ReadAsStringAsync(cancellation));
                var fields=body.RootElement;id=fields.GetProperty("request_id").GetGuid();QrPosts.Add(id);Posts++;
                QrActions.Add(fields.GetProperty("action").GetString()!);
                var previous=fields.GetProperty("previous_read_id").GetGuid();
                QrTicketRead=fields.GetProperty("action").GetString()=="SAVE_BINDING" ? previous : Guid.NewGuid();
                if(DropQrPostReply)throw new HttpRequestException("Response lost after POST");
                status=HttpStatusCode.Accepted;
            }
            else
            {
                id=Guid.Parse(parts[3]);QrGets++;status=QrGetStatus;
                if(!QrPosts.Contains(id) || cycle.ToString()!=CycleId)throw new InvalidOperationException("lookup for unknown QR ticket");
            }
            data=(int)status>=400 ? new{code="MOCK",message="ticket lookup failure",retry="QUERY_FIRST",trace_id=Guid.NewGuid()} :
                new{request_id=QrMismatch=="request"?Guid.NewGuid():id,cycle_id=QrMismatch=="cycle"?Guid.NewGuid():cycle,
                    read_id=QrMismatch=="read"?Guid.NewGuid():QrTicketRead,state=request.Method==HttpMethod.Post?"ACCEPTED":QrTicketState};
        }
        else if(path is "qr-roi/status" or "qr-roi/roi")
        {
            if(request.Method==HttpMethod.Put){var input=JsonDocument.Parse(await request.Content!.ReadAsStringAsync(cancellation));Roi=input.RootElement.GetProperty("roi").EnumerateArray().Select(v=>v.GetDouble()).ToArray();Revision++;}
            data=new{state=QrState,pallet_id=QrState=="READ"?"PALLET-01":null,text=QrState=="READ"?"PALLET-01":"",decoded_values=new[]{"PALLET-01"},method="CLAHE",frame_id="mock-frame",captured_at=DateTimeOffset.UtcNow,revision=Revision,roi=Roi,resolution=new[]{1920,1080},requested_resolution=new[]{1920,1080},requested_fps=30,capture_fps=30,decode_fps=15};
        }
        else if(path.EndsWith("/frame"))
        {
            if(VideoReady)
            {
                var width=path=="qr-roi/frame"?3:8;var height=path=="qr-roi/frame"?4:6;
                var pixels=new byte[width*height*3];
                for(var y=0;y<height;y++)
                    for(var x=0;x<width;x++)
                        Array.Fill(pixels,(byte)(x*20+y*10),(y*width+x)*3,3);
                if(path=="cameras/CAM3/frame" && InspectionBoxes)Array.Fill(pixels,(byte)240,0,width*3);
                var image=BitmapSource.Create(width,height,96,96,PixelFormats.Bgr24,null,pixels,width*3);
                var encoder=new JpegBitmapEncoder();encoder.Frames.Add(BitmapFrame.Create(image));using var stream=new System.IO.MemoryStream();encoder.Save(stream);
                var response=new HttpResponseMessage(HttpStatusCode.OK){Content=new ByteArrayContent(stream.ToArray())};response.Content.Headers.ContentType=new("image/jpeg");response.Headers.Add("X-Captured-At","2026-11-23T00:00:00Z");return response;
            }
            status=HttpStatusCode.ServiceUnavailable;data=new{};
        }
        else if(request.Method!=HttpMethod.Get)
        {
            Posts++;LastPostPath=path;data=new{};
            if(path.EndsWith("/accept",StringComparison.Ordinal))data=Order();
            if(path=="plant/actions")
            {
                using var body=JsonDocument.Parse(await request.Content!.ReadAsStringAsync(cancellation));
                LastAction=body.RootElement.GetProperty("action").GetString();
                if(DropPlantPostReply)throw new HttpRequestException("Response lost after plant POST");
                data=new{request_id=body.RootElement.GetProperty("request_id").GetString(),state="ACCEPTED",plant_state=State};
                status=HttpStatusCode.Accepted;
            }
        }
        else if(path.StartsWith("plant/actions/"))data=new{request_id=path.Split('/').Last(),state="COMPLETED",plant_state=State};
        else data=path switch
        {
            "orders"=>new{orders=new[]{Order()},next_cursor=(string?)null},
            "plant"=>new{state=State,stage=Stage,cycle_id=CycleId,feed_qr=FeedState is null ? null : new{read_id=Guid.Empty,attempt=3,state=FeedState},
                devices=AgvAccepted ? new object[]{new{device_id="LINE",mode="AUTO",state="IDLE",online=true},new{device_id="AGV",mode="AUTO",state="BUSY",online=true,cycle_id=CycleId,active_command_id=Guid.Empty}} : new object[]{new{device_id="LINE",mode="AUTO",state="IDLE",online=true}},
                camera_ready=new{cam1=VideoReady,cam2=VideoReady,cam3=VideoReady,cam4=VideoReady},updated_at=PlantUpdatedAt ?? DateTimeOffset.UtcNow},
            "pallets"=>new{pallets=new[]{new{pallet_id="PALLET-01",cycle_id=PalletCycle,stage=Stage,updated_at=DateTimeOffset.UtcNow}},next_cursor=(string?)null},
            "stock"=>new{items=new[]{new{stock_key="ARM_1",available_units=Units}},next_cursor=(string?)null},
            _=>new{events=Array.Empty<object>(),next_cursor=(string?)null}
        };
        var result=new HttpResponseMessage(status){Content=new StringContent(JsonSerializer.Serialize(data),Encoding.UTF8,"application/json")};
        result.Headers.Add("X-Mobot-Environment",EnvironmentName);return result;
    }
}
