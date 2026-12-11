using System.IO;
using System.Net;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using RobotFactory.Admin.Services;
using RobotFactory.Admin.ViewModels;
using RobotFactory.Admin.Views;
using UglyToad.PdfPig;
using UglyToad.PdfPig.Core;
using UglyToad.PdfPig.Writer;
using UglyToad.PdfPig.Fonts.Standard14Fonts;

static partial class Program
{
    static async Task RunStockSettlement()
    {
        using var wire=new StockSettlementWire();using var http=new HttpClient(wire);
        var model=new DashboardViewModel(new FactoryApiClient(http)){AdminToken="test-only",CameraTabVisible=false};
        await model.StartAsync();
        try {
            model.SelectedReturnPallet=model.PalletRows.Single();
            await Until(()=>model.CanConfirmPalletReturn);
            Check(!model.CanRegisterPalletReturn,"selection alone is not physical confirmation");
            Check(!model.ShowRefreshPalletReturnContext && !model.ShowCheckPalletReturn,
                "successful initial context read hides both recovery-only actions");
            var normalReturnView=CreateManagementView(model);
            normalReturnView.Measure(new Size(2000,1056));
            normalReturnView.Arrange(new Rect(0,0,2000,1056));
            await normalReturnView.Dispatcher.InvokeAsync(()=>{},System.Windows.Threading.DispatcherPriority.DataBind);
            normalReturnView.UpdateLayout();
            Check(((Button)normalReturnView.FindName("RefreshPalletReturnContext")).Visibility==Visibility.Collapsed &&
                ((Button)normalReturnView.FindName("CheckPalletReturn")).Visibility==Visibility.Collapsed,
                "normal pallet UI does not show failure recovery buttons");
            model.PalletReturnConfirmed=true;var target=model.GetPalletReturnEntry()!;
            CaptureStockModel(model,"pallet-return-confirm.png","SelectedOrderColumn");
            CaptureStockModel(model,"pallet-return-controls.png","PalletRecoveryPanel");
            CaptureStockModel(model,"pallet-return-row.png","PalletList");
            CaptureStockModel(model,"stock-fresh.png","StockSummaryWidget");
            wire.DropReturnReply=true;
            await model.RegisterPalletReturnAsync(target);
            Check(wire.ReturnPosts==1 && wire.ReturnQueries==1 && wire.Ready,"lost POST response is resolved by GET without a duplicate POST");
            Check(!model.PalletReturnConfirmed && !model.CanRegisterPalletReturn,"confirmed selection is cleared after return");
            Check(!model.Settlement.CanQuery,"ordinary admin cannot query settlements");
            wire.Base.Fail="stock";await model.RefreshAsync();
            Check(model.StockStatus.Contains("이전 수량") && !model.CanAdminister,"stock failure is explicit and disables writes");
            CaptureStockModel(model,"stock-stale.png","StockSummaryWidget");
            wire.Base.Fail="";await model.RefreshAsync();
            Check(model.StockStatus.Contains("서버 재고"),"successful stock read clears stale status");
            model.IsSuperAdmin=true;
            var report=model.Settlement;report.From=report.To=new DateTime(2026,12,9);
            await report.QueryAsync();
            Check(wire.LastFrom=="2026-12-08T15:00:00.000Z" && wire.LastTo=="2026-12-09T15:00:00.000Z","inclusive KST calendar dates map to UTC half-open bounds");
            Check(report.CanSave && report.Metrics.Count==16,"successful typed report enables PDF");
            CaptureSettlement(model,report,"settlement-operations.png");
            report.To=report.To.Value.AddDays(1);
            Check(!report.CanSave && report.Status.Contains("기간 변경"),"date changes require requery before export");
            CaptureSettlement(model,report,"settlement-period-changed.png");
            report.To=report.From;await report.QueryAsync();
            wire.FailQuery=true;await report.QueryAsync();
            Check(report.Report is null && !report.CanSave,"503 cannot leave an old result exportable");
            wire.FailQuery=false;await report.QueryAsync();
            var folder=Path.Combine(Path.GetTempPath(),"mobot-settlement-"+Guid.NewGuid());Directory.CreateDirectory(folder);
            try {
                var path=Path.Combine(folder,"report.pdf");
                Check(await report.SaveAsync(path) && File.ReadAllText(path).StartsWith("%PDF-"),"same report ID PDF saved");
                File.WriteAllText(path,"preserve-me");
                Check(!await report.SaveAsync(path) && File.ReadAllText(path)=="preserve-me","overwrite requires confirmation");
                wire.BadPdf=true;
                Check(!await report.SaveAsync(path,true) && File.ReadAllText(path)=="preserve-me","bad PDF preserves existing file");
                wire.BadPdf=false;
                Check(await report.SaveAsync(path,true),"confirmed overwrite works");
                var intact=File.ReadAllBytes(path);
                foreach(var cut in new[]{128,wire.PdfBytes.Length/2,wire.PdfBytes.Length-8})
                {
                    wire.PdfOverride=wire.PdfBytes[..cut];
                    Check(!await report.SaveAsync(path,true) && File.ReadAllBytes(path).SequenceEqual(intact),
                        $"truncated real PDF ({cut} bytes) cannot replace the original");
                    var absent=Path.Combine(folder,"truncated-new.pdf");
                    Check(!await report.SaveAsync(absent) && !File.Exists(absent),"truncated PDF creates no final file");
                }
                wire.PdfOverride=wire.PdfBytes[..128].Concat(Encoding.ASCII.GetBytes("\n%%EOF\n")).ToArray();
                Check(!await report.SaveAsync(path,true) && File.ReadAllBytes(path).SequenceEqual(intact),
                    "a fake EOF does not make a truncated document valid");
                wire.PdfOverride=null;
                Check(await report.SaveAsync(path,true) && File.ReadAllBytes(path).SequenceEqual(wire.PdfBytes),"complete PDF is preserved byte for byte");
                using var parsed=PdfDocument.Open(File.ReadAllBytes(path),new ParsingOptions{UseLenientParsing=false});
                Check(parsed.NumberOfPages==2 && parsed.GetPage(2).Text.Contains("page 2"),"saved fixture is a readable two-page PDF");
                Check(Directory.GetFiles(folder,"*.tmp").Length==0,"failed downloads leave no temporary output");
            }finally{Directory.Delete(folder,true);}
            _=CreateManagementView(model); // Load the real application theme, also in focused runs.
            var ui=new SettlementView {DataContext=report};
            ui.Measure(new Size(1000,900));ui.Arrange(new Rect(0,0,1000,900));ui.UpdateLayout();
            Check(((Button)ui.FindName("SettlementQuery")).IsEnabled && ((Button)ui.FindName("SaveSettlementPdf")).IsEnabled,"real XAML query/export bindings");
            wire.HoldQuery=new(TaskCreationOptions.RunContinuationsAsynchronously);
            var request=report.QueryAsync();await Until(()=>wire.QueryWaiting);
            model.ClearSession();wire.HoldQuery.SetResult();await request;
            Check(report.Report is null && !report.CanSave && model.SelectedReturnPallet is null && !model.PalletReturnConfirmed,"logout invalidates late results and clears physical confirmation");
        }finally{model.Stop();}
        using var uncertainWire=new StockSettlementWire{DropReturnReply=true,FailReturnGet=true};
        using var uncertainHttp=new HttpClient(uncertainWire);
        var uncertain=new DashboardViewModel(new FactoryApiClient(uncertainHttp)){AdminToken="test-only",CameraTabVisible=false};
        await uncertain.StartAsync();
        try {
            uncertain.SelectedReturnPallet=uncertain.PalletRows.Single();await Until(()=>uncertain.CanConfirmPalletReturn);
            uncertain.PalletReturnConfirmed=true;var entry=uncertain.GetPalletReturnEntry()!;
            await uncertain.RegisterPalletReturnAsync(entry);
            Check(uncertain.CanCheckPalletReturn && uncertain.ShowCheckPalletReturn && !uncertain.ShowRefreshPalletReturnContext &&
                !uncertain.CanRegisterPalletReturn,"uncertain result offers result lookup and blocks another write");
            var uncertainView=CreateManagementView(uncertain);
            uncertainView.Measure(new Size(2000,1056));
            uncertainView.Arrange(new Rect(0,0,2000,1056));
            await uncertainView.Dispatcher.InvokeAsync(()=>{},System.Windows.Threading.DispatcherPriority.DataBind);
            uncertainView.UpdateLayout();
            Check(((Button)uncertainView.FindName("CheckPalletReturn")).Visibility==Visibility.Visible &&
                ((Button)uncertainView.FindName("CheckPalletReturn")).IsEnabled,
                "uncertain result reveals its GET-only recovery action in the actual UI");
            await uncertain.RegisterPalletReturnAsync(entry);Check(uncertainWire.ReturnPosts==1,"uncertain return is never reposted");
            uncertainWire.FailReturnGet=false;await uncertain.CheckPalletReturnAsync();
            Check(uncertainWire.ReturnPosts==1 && !uncertain.CanCheckPalletReturn && !uncertain.ShowCheckPalletReturn,
                "manual check resolves receipt with GET only and hides the recovery action");
        }finally{uncertain.ClearSession();}
        using var retryWire=new StockSettlementWire{FailReturnContext=true};using var retryHttp=new HttpClient(retryWire);
        var retry=new DashboardViewModel(new FactoryApiClient(retryHttp)){AdminToken="test-only",CameraTabVisible=false};
        await retry.StartAsync();
        try
        {
            retry.SelectedReturnPallet=retry.PalletRows.Single();
            await Until(()=>retry.PalletReturnStatus.Contains("조회 실패"));
            Check(retryWire.ReturnContextGets==1 && !retry.CanConfirmPalletReturn && retry.CanRefreshPalletReturnContext &&
                retry.ShowRefreshPalletReturnContext && !retry.ShowCheckPalletReturn,
                "failed initial context read offers a GET retry on the same pallet");
            retryWire.FailReturnContext=false;await retry.RefreshAsync();await retry.RefreshAsync();
            var retryView=CreateManagementView(retry);
            retryView.Measure(new Size(2000,1056));
            retryView.Arrange(new Rect(0,0,2000,1056));
            await retryView.Dispatcher.InvokeAsync(()=>{},System.Windows.Threading.DispatcherPriority.DataBind);
            retryView.UpdateLayout();
            var retryButton=(Button)retryView.FindName("RefreshPalletReturnContext");
            Check(retryButton.IsEnabled && retryButton.Visibility==Visibility.Visible,
                $"measured XAML reveals a failed context GET retry: enabled={retryButton.IsEnabled}, visibility={retryButton.Visibility}, show={retry.ShowRefreshPalletReturnContext}");
            await retry.RefreshPalletReturnContextAsync();
            Check(retryWire.ReturnContextGets==2 && retry.CanConfirmPalletReturn && !retry.CanRegisterPalletReturn &&
                !retry.ShowRefreshPalletReturnContext && retryWire.ReturnPosts==0,
                "context retry recovers selection with GET only and still requires physical confirmation");
            retry.PalletReturnConfirmed=true;await retry.RefreshPalletReturnContextAsync();
            Check(!retry.PalletReturnConfirmed && !retry.CanRegisterPalletReturn && retryWire.ReturnPosts==0,
                "explicit context refresh resets physical confirmation and never registers automatically");
            retry.PalletReturnConfirmed=true;await retry.RegisterPalletReturnAsync(retry.GetPalletReturnEntry()!);
            Check(retryWire.ReturnPosts==1 && retryWire.Ready,"recovered pallet can be registered after separate physical confirmation");
            retry.ClearSession();
            Check(!retry.ShowCheckPalletReturn && !retry.ShowRefreshPalletReturnContext,
                "clearing the session hides all previous pallet recovery actions");
        }
        finally{retry.ClearSession();}
    }
    static void SaveStockCapture(FrameworkElement surface,string fileName,int width,int height)
    {
        if(Environment.GetEnvironmentVariable("MOBOT_UI_CAPTURE_DIR") is not {Length:>0} output)return;
        Directory.CreateDirectory(output);
        var visual=new DrawingVisual();
        using(var context=visual.RenderOpen()){
            context.DrawRectangle(Brushes.White,null,new Rect(0,0,width,height));
            var brush=new VisualBrush(surface){Stretch=Stretch.Uniform,AlignmentX=AlignmentX.Left,AlignmentY=AlignmentY.Top};
            context.DrawRectangle(brush,null,new Rect(0,0,width,height));
        }
        var bitmap=new RenderTargetBitmap(width,height,96,96,PixelFormats.Pbgra32);bitmap.Render(visual);
        var png=new PngBitmapEncoder();png.Frames.Add(BitmapFrame.Create(bitmap));using var file=File.Create(Path.Combine(output,fileName));png.Save(file);
    }
    static void CaptureStockModel(DashboardViewModel model,string name,string element)
    {
        if(Environment.GetEnvironmentVariable("MOBOT_UI_CAPTURE_DIR") is null)return;
        var view=CreateManagementView(model);view.Measure(new Size(2000,1056));view.Arrange(new Rect(0,0,2000,1056));view.UpdateLayout();
        var surface=(FrameworkElement)view.FindName(element);
        if(surface is ListBox list && list.ItemContainerGenerator.ContainerFromIndex(0) is FrameworkElement item)surface=item;
        SaveStockCapture(surface,name,(int)Math.Ceiling(surface.ActualWidth),(int)Math.Ceiling(surface.ActualHeight));
    }
    static void CaptureSettlement(DashboardViewModel model,SettlementViewModel report,string name)
    {
        if(Environment.GetEnvironmentVariable("MOBOT_UI_CAPTURE_DIR") is null)return;
        _=CreateManagementView(model);var view=new SettlementView{DataContext=report};
        view.Measure(new Size(1000,1150));view.Arrange(new Rect(0,0,1000,1150));view.UpdateLayout();SaveStockCapture(view,name,1000,1150);
        if(name=="settlement-period-changed.png"){
            var status=(FrameworkElement)view.FindName("SettlementStatus");var save=(FrameworkElement)view.FindName("SaveSettlementPdf");
            SaveStockCapture(status,"settlement-period-status.png",(int)Math.Ceiling(status.ActualWidth),(int)Math.Ceiling(status.ActualHeight));
            SaveStockCapture(save,"settlement-save-disabled.png",(int)Math.Ceiling(save.ActualWidth),(int)Math.Ceiling(save.ActualHeight));
        }
    }
}

sealed class StockSettlementWire:HttpMessageHandler
{
    public readonly MockServer Base=new();
    private readonly HttpMessageInvoker fallback;
    private readonly Guid cycle=Guid.NewGuid();
    private readonly DateTimeOffset stamp=new(2026,12,9,0,0,0,TimeSpan.Zero);
    private object? receipt;
    public bool Ready,DropReturnReply,BadPdf,QueryWaiting,FailQuery,FailReturnGet,FailReturnContext;
    public int ReturnPosts,ReturnQueries,ReturnContextGets;
    public byte[] PdfBytes {get;}=CreatePdf();
    public byte[]? PdfOverride;
    private static byte[] CreatePdf()
    {
        var builder=new PdfDocumentBuilder();var font=builder.AddStandard14Font(Standard14Font.Helvetica);
        for(var page=1;page<=2;page++)builder.AddPage(UglyToad.PdfPig.Content.PageSize.A4)
            .AddText($"Isolated operations report - page {page}",12,new PdfPoint(30,700),font);
        return builder.Build();
    }
    public string? LastFrom,LastTo;
    public TaskCompletionSource? HoldQuery;
    public StockSettlementWire()=>fallback=new(Base,false);
    private static HttpResponseMessage Json(object value)=>new(HttpStatusCode.OK){Content=new StringContent(JsonSerializer.Serialize(value),Encoding.UTF8,"application/json")};
    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,CancellationToken ct)
    {
        var path=request.RequestUri!.AbsolutePath.Replace("/api/v1/","");
        if(path=="stock" && Base.Fail!="stock")return Json(new{items=new[]{
            new{stock_key="H1",available_units=4},new{stock_key="H2",available_units=4},
            new{stock_key="ARM_1",available_units=8},new{stock_key="ARM_2",available_units=0},
            new{stock_key="ARM_3",available_units=8},new{stock_key="BODY",available_units=8}},next_cursor=(string?)null});
        if(path=="pallets")return Json(new {pallets=new[]{new {pallet_id="PALLET-01",stage=Ready?"READY":"AWAIT_MANUAL_RETURN",updated_at=stamp,cycle_id=(string?)null}},next_cursor=(string?)null});
        if(path=="pallets/PALLET-01/return"){
            if(request.Method==HttpMethod.Post){
                ReturnPosts++;var data=JsonDocument.Parse(await request.Content!.ReadAsStringAsync(ct)).RootElement;
                Ready=true;receipt=new {request_id=data.GetProperty("request_id").GetString(),pallet_id="PALLET-01",stage="READY",return_cycle_id=cycle,updated_at=stamp};
                if(DropReturnReply)throw new HttpRequestException("test response lost after commit");return Json(receipt);
            }
            if(request.RequestUri.Query.Contains("request_id")){ReturnQueries++;if(FailReturnGet)throw new HttpRequestException("test result query failed");return Json(receipt!);}
            ReturnContextGets++;
            if(FailReturnContext)return new(HttpStatusCode.ServiceUnavailable){Content=new StringContent("{}",Encoding.UTF8,"application/json")};
            return Json(new {pallet_id="PALLET-01",stage=Ready?"READY":"AWAIT_MANUAL_RETURN",updated_at=stamp,return_cycle_id=cycle,can_return=!Ready});
        }
        if(path=="settlements/query"){
            if(FailQuery)return new(HttpStatusCode.ServiceUnavailable){Content=new StringContent("{}",Encoding.UTF8,"application/json")};
            var data=JsonDocument.Parse(await request.Content!.ReadAsStringAsync(ct)).RootElement;
            LastFrom=data.GetProperty("from_utc").GetString();LastTo=data.GetProperty("to_utc").GetString();
            if(HoldQuery is {} held){QueryWaiting=true;await held.Task;} // Deliberately ignore cancellation to test identity guards.
            var keys=new[]{"orders_received","orders_cancelled","production_started","assembly_completed","inspections","inspection_pass","inspection_missing","inspection_mismatch","inspection_unknown","reinspection","rework_requested","unloaded","returned","faults","qr_unreadable","qr_save_failed"};
            var labels=new[]{"접수 주문","취소 기록","생산 시작 회차","조립 동작 완료 회차","검사 시도","검사 합격","부품 누락 판정","오장착·불일치 판정","판정 보류","재검사 시도","재작업 요청","하역 완료 회차","AGV 복귀 완료 회차","복구 필요 발생","QR 판독 실패","QR 배정 저장 실패"};
            var values=new[]{12,2,8,8,10,7,1,1,1,2,2,6,6,1,1,0};
            var units=new[]{"건","건","회차","회차","회","회","회","회","회","회","회","회차","회차","건","건","건"};
            return Json(new {report_id=Guid.NewGuid(),report_kind="OPERATIONS",policy_version="operations-events-kst-v1",timezone="Asia/Seoul",environment="SIMULATION",from_utc=LastFrom,to_utc=LastTo,generated_at=stamp,
                metrics=keys.Select((k,i)=>new {key=k,label=labels[i],unit=units[i],value=values[i]}).ToArray(),
                hubs=new[]{new{destination=3,count=3},new{destination=4,count=2},new{destination=5,count=1}},
                errors=new[]{new{kind="RECOVERY_REQUIRED",count=1},new{kind="INSPECTION_PART_MISSING",count=1}},
                daily_orders=Array.Empty<object>(),notes=new[]{"격리 시험 데이터 · 운영 실적 아님 / 실제 장비 미사용","접수·생산·검사·하역의 각 기록 시각으로 집계. 시작 포함·종료 제외.","검사는 시도별 집계이며 재검사를 별도 제품으로 더하지 않습니다. 금액은 집계하지 않습니다."}});
        }
        if(path.StartsWith("settlements/") && path.EndsWith("/pdf")){
            var result=new HttpResponseMessage(HttpStatusCode.OK){Content=new ByteArrayContent(BadPdf?Encoding.ASCII.GetBytes("not-pdf"):PdfOverride??PdfBytes)};
            result.Content.Headers.ContentType=new("application/pdf");result.Headers.Add("X-Mobot-Report-Id",path.Split('/')[1]);return result;
        }
        return await fallback.SendAsync(request,ct);
    }
    protected override void Dispose(bool disposing){if(disposing){fallback.Dispose();Base.Dispose();}base.Dispose(disposing);}
}
