using System.IO;
using System.Net.Http;
using System.Text;
using System.Text.Json.Nodes;
using System.Windows;
using System.Windows.Controls;
using RobotFactory.Admin.Services;
using RobotFactory.Admin.ViewModels;
using RobotFactory.Admin.Views;

static partial class Program
{
    static async Task RunSettlementDetails()
    {
        using var wire=new SettlementDetailsWire();
        using var http=new HttpClient(wire);
        var model=new SettlementViewModel(new SettlementService(new FactoryApiClient(http)),
            ()=>new Uri("http://localhost/"),()=>"test-only",()=>true,()=>{});
        model.From=model.To=new DateTime(2026,12,9);
        await model.QueryAsync();
        Check(model.CanSave && model.Report!.DailyActivity!.Count==1 && model.Report.ErrorHistory!.Count==1,
            "typed chart and error history extensions are accepted");
        Check(model.PdfContents.Contains("1 / 전체 3건"),"PDF summary identifies included versus total errors");
        var folder=Path.Combine(Path.GetTempPath(),"mobot-pdf-details-"+Guid.NewGuid());
        Directory.CreateDirectory(folder);
        try
        {
            var path=Path.Combine(folder,"details.pdf");
            Check(await model.SaveAsync(path) && model.Status.Contains(path),"save success identifies the actual local output");
            _=CreateManagementView(new DashboardViewModel(new FactoryApiClient(http)));
            var view=new SettlementView{DataContext=model};
            view.Measure(new Size(1000,900));view.Arrange(new Rect(0,0,1000,900));view.UpdateLayout();
            Check(((TextBlock)view.FindName("SettlementStatus")).Text.Contains(path),"save result is shown in the existing report status");
            Check(view.FindName("SettlementPdfContents") is null && view.FindName("SettlementSaveStatus") is null, "removed report footer is absent");
        }
        finally{Directory.Delete(folder,true);}
        foreach(var invalid in new[]{"negative","outside-period","too-many","partial"})
        {
            wire.Invalid=invalid;await model.QueryAsync();
            Check(!model.CanSave && model.Report is null,"invalid report details cannot be exported: "+invalid);
        }
        wire.Invalid="";wire.Legacy=true;await model.QueryAsync();
        Check(model.CanSave && model.Report!.DailyActivity is null,"older server responses without detail extensions remain supported");
        await RunSettlementPolling();
    }

    static async Task RunSettlementPolling()
    {
        using var wire=new SettlementDetailsWire();using var http=new HttpClient(wire);
        var dashboard=new DashboardViewModel(new FactoryApiClient(http)){AdminToken="test-only",IsSuperAdmin=true,CameraTabVisible=false};
        var folder=Path.Combine(Path.GetTempPath(),"mobot-pdf-polling-"+Guid.NewGuid());Directory.CreateDirectory(folder);
        try
        {
            await dashboard.StartAsync();
            var report=dashboard.Settlement;report.From=report.To=new DateTime(2026,12,9);
            wire.QueryGate=new(TaskCreationOptions.RunContinuationsAsynchronously);
            var query=report.QueryAsync();await Until(()=>wire.QueryWaiting);
            wire.PlantGate=new(TaskCreationOptions.RunContinuationsAsynchronously);
            var refresh=dashboard.RefreshAsync();await Until(()=>wire.PlantWaiting);
            wire.QueryGate.SetResult();await query;
            Check(report.Report is not null && report.CanSave,"background plant polling cannot discard a successful report query");
            wire.PlantGate.SetResult();await refresh;
            wire.QueryGate=wire.PlantGate=null;wire.PlantWaiting=false;

            wire.PdfGate=new(TaskCreationOptions.RunContinuationsAsynchronously);
            var path=Path.Combine(folder,"while-polling.pdf");var saving=report.SaveAsync(path);
            await Until(()=>wire.PdfWaiting);
            wire.PlantGate=new(TaskCreationOptions.RunContinuationsAsynchronously);
            refresh=dashboard.RefreshAsync();await Until(()=>wire.PlantWaiting);
            wire.PdfGate.SetResult();
            Check(await saving && File.Exists(path),"background plant polling cannot silently discard a complete PDF download");
            wire.PlantGate.SetResult();await refresh;
            wire.PlantGate=null;
            dashboard.IsSuperAdmin=false;report.RefreshAccess();
            Check(!report.CanSave && !report.CanQuery,"removing polling from read access does not bypass administrator authorization");
            foreach(var logout in new[]{false,true})
            {
                dashboard.IsSuperAdmin=true;await report.QueryAsync();
                wire.PdfWaiting=false;wire.PdfGate=new(TaskCreationOptions.RunContinuationsAsynchronously);
                var rejected=Path.Combine(folder,logout?"logged-out.pdf":"permission-revoked.pdf");
                saving=report.SaveAsync(rejected);await Until(()=>wire.PdfWaiting);
                if(logout)dashboard.ClearSession();else dashboard.IsSuperAdmin=false;
                wire.PdfGate.SetResult();
                Check(!await saving && !File.Exists(rejected),"late PDF cannot be saved after "+(logout?"logout":"permission removal"));
            }
        }
        finally
        {
            wire.QueryGate?.TrySetResult();wire.PdfGate?.TrySetResult();wire.PlantGate?.TrySetResult();
            dashboard.Stop();Directory.Delete(folder,true);
        }
    }
}

sealed class SettlementDetailsWire:HttpMessageHandler
{
    private readonly HttpMessageInvoker inner=new(new StockSettlementWire());
    public string Invalid="";
    public bool Legacy;
    public TaskCompletionSource? QueryGate,PdfGate,PlantGate;
    public bool QueryWaiting,PdfWaiting,PlantWaiting;
    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,CancellationToken ct)
    {
        var path=request.RequestUri!.AbsolutePath;
        if(path=="/api/v1/plant" && PlantGate is {} plant){PlantWaiting=true;await plant.Task.WaitAsync(ct);}
        if(path=="/api/v1/settlements/query" && QueryGate is {} query){QueryWaiting=true;await query.Task.WaitAsync(ct);}
        if(path.StartsWith("/api/v1/settlements/") && path.EndsWith("/pdf") && PdfGate is {} pdf){PdfWaiting=true;await pdf.Task.WaitAsync(ct);}
        var response=await inner.SendAsync(request,ct);
        if(!request.RequestUri!.AbsolutePath.EndsWith("/settlements/query") || Legacy)return response;
        var node=JsonNode.Parse(await response.Content.ReadAsStringAsync(ct))!.AsObject();
        node["daily_activity"]=JsonNode.Parse("""[{"date":"2026-12-09","orders_received":2,"assembly_completed":1,"error_events":3}]""");
        var error=JsonNode.Parse("""{"record_id":"11111111-1111-4111-8111-111111111111","recorded_at":"2026-12-09T00:00:00Z","kind":"RECOVERY_REQUIRED","stage":"ASSEMBLING","message":"관절 응답 확인 실패","order_number":1001,"cycle_id":null,"command_id":null,"device_id":"ARM","error_code":"RECONCILE_REQUIRED"}""")!;
        var history=new JsonArray(error);
        if(Invalid=="negative")node["daily_activity"]![0]!["error_events"]=-1;
        if(Invalid=="outside-period")error["recorded_at"]="2026-12-08T00:00:00Z";
        if(Invalid=="too-many")for(var i=0;i<200;i++)history.Add(error.DeepClone());
        node["error_history"]=history;
        if(Invalid!="partial")node["error_history_total"]=Invalid=="too-many"?201:3;
        response.Content.Dispose();
        response.Content=new StringContent(node.ToJsonString(),Encoding.UTF8,"application/json");
        return response;
    }
    protected override void Dispose(bool disposing){if(disposing)inner.Dispose();base.Dispose(disposing);}
}
