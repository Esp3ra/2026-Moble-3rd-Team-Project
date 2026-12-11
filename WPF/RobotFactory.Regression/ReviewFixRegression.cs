using System.Net;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Threading;
using RobotFactory.Admin.Services;
using RobotFactory.Admin.ViewModels;
using RobotFactory.Admin.Views;

static partial class Program
{
    static async Task RunReviewFixes()
    {
        using var wire = new LiveInspectionWire();
        using var http = new HttpClient(wire);
        var model = new DashboardViewModel(new FactoryApiClient(http))
            { AdminToken = "test-only", CameraTabVisible = false };
        try
        {
            await model.StartAsync();
            Check(model.OrderState == "PENDING" && model.Orders.Count == 0 &&
                model.Alert.Contains("검사 결과 확인 필요") && model.Summary.Contains("정차 유지"),
                $"empty initial PENDING filter still warns about the running cycle's failed inspection: {model.OrderState}, {model.Orders.Count}, {model.Alert}, {model.Summary}, {model.ConnectionStatus}");
            wire.ReworkHold = true;
            await model.RefreshAsync();
            Check(model.HeaderSummary == "검사 확인 필요" && model.HeaderWarning.Contains("검사 QR을 읽지 못했습니다"),
                "existing current-cycle history supplies the blocked rework reason");
            wire.ReworkHold = false;
            await model.RefreshAsync();
            Check(!model.HeaderWarning.Contains("검사 QR을 읽지 못했습니다"),
                "old rework warning clears when it is no longer in the current inspection history");
            wire.PendingOrder = true;
            await model.RefreshAsync();
            model.SelectedOrder = model.Orders.Single();
            await model.RefreshAsync();
            Check(model.SelectedOrder?.CycleId is null && model.Alert.Contains("검사 결과 확인 필요"),
                "selecting another order cannot clear the live cycle warning");
            wire.Pass = true;
            await model.RefreshAsync();
            Check(model.Alert == "현재 공정 경고 없음", "new current-cycle PASS clears the older failure");
            wire.Cycle = Guid.NewGuid();
            wire.Pass = false;
            await model.RefreshAsync();
            Check(model.Alert.Contains("검사 결과 확인 필요"), "new cycle refreshes independently of the selected order");
        }
        finally { model.Stop(); }

        await RunInspectionFailureAndRework();

        using var management = new ManagementWire();
        using var managementHttp = new HttpClient(management);
        var admin = new DashboardViewModel(new FactoryApiClient(managementHttp))
            { AdminToken = "test-only", IsSuperAdmin = true, CameraTabVisible = false };
        var screen = CreateManagementView(admin);
        try
        {
            await admin.StartAsync();
            // Six production stock types exercise the retained management view at small sizes.
            admin.Stock.Clear();
            foreach (var key in new[] { "H1", "H2", "BODY", "ARM_1", "ARM_2", "ARM_3" })
                admin.Stock.Add(new(key, 5));
            screen.ShowManagementWindow();
            var tabs = (TabControl)screen.FindName("ManagementTabs");
            var window = Window.GetWindow(tabs)!;
            Check(tabs.Items.Cast<TabItem>().Select(tab => tab.Header?.ToString()).SequenceEqual(new[] { "재고", "결산" }),
                "management retains only stock and settlement tabs");
            Check(screen.FindName("AccountList") is null && screen.FindName("ChangeAccountRole") is null,
                "removed account actions are not reachable from the operator screen");
            foreach (var size in new[] { new Size(1024, 640), new Size(800, 540), new Size(640, 420) })
            {
                window.Width = size.Width;
                window.Height = size.Height;
                tabs.SelectedIndex = 0;
                await window.Dispatcher.InvokeAsync(() => window.UpdateLayout(), DispatcherPriority.ContextIdle);
                Check(((Button)screen.FindName("RegisterRestock")).IsEnabled, "restock action keeps its existing permission binding");
                Reveal(screen, "StockScroll", (Button)screen.FindName("RegisterRestock"), size);
            }
            window.Close();
        }
        finally { screen.RaiseEvent(new RoutedEventArgs(FrameworkElement.UnloadedEvent)); admin.Stop(); }
    }

    private static void Reveal(DashboardView view, string scrollName, FrameworkElement control, Size size)
    {
        var scroll = (ScrollViewer)view.FindName(scrollName);
        control.BringIntoView();
        scroll.UpdateLayout();
        var bounds = control.TransformToAncestor(scroll).TransformBounds(new Rect(control.RenderSize));
        var visible = Rect.Intersect(bounds, new Rect(0, 0, scroll.ViewportWidth, scroll.ViewportHeight));
        Check(visible.Width > 0 && visible.Height >= Math.Min(30, control.ActualHeight),
            $"{control.Name} is reachable by scrolling at {size}: {bounds}, viewport {scroll.ViewportHeight}");
    }

    private static async Task RunInspectionFailureAndRework()
    {
        using var wire = new LiveInspectionWire { FailInspection = true };
        using var http = new HttpClient(wire);
        var model = new DashboardViewModel(new FactoryApiClient(http))
            { AdminToken = "test-only", CameraTabVisible = false };
        try
        {
            await model.StartAsync();
            Check(model.ConnectionStatus.Contains("현재 회차 검사") && model.Alert.Contains("결과 미확인") &&
                model.Summary.Contains("조회 실패") && !model.Alert.Contains("경고 없음"),
                "initial inspection-only 503 is unknown, never no-warning");
            wire.FailInspection = false;
            await model.RefreshAsync();
            Check(model.Alert.Contains("검사 결과 확인 필요") && !model.Summary.Contains("조회 실패"),
                "successful retry replaces unknown with the current failed verdict");
            wire.FailInspection = true;
            await model.RefreshAsync();
            Check(model.Alert.Contains("갱신 실패") && model.Alert.Contains("마지막 판정 PART_MISSING"),
                "inspection-only 503 preserves and labels the last verdict as stale");
            wire.FailInspection = false;
            await model.RefreshAsync();
            Check(!model.Alert.Contains("갱신 실패"), "successful response clears the failed refresh state");

            var reads = wire.InspectionGets;
            wire.ReworkPending = true;
            await model.RefreshAsync();
            Check(model.Alert.Contains("재검사 결과 대기") && model.Summary.Contains("재검사 결과 대기") &&
                !model.Alert.Contains("PART_MISSING") && !model.Alert.Contains("검사 결과 확인 필요") &&
                wire.InspectionGets == reads, "rework boundary clears the first failure without re-reading its ID");
            wire.FailHistory = true;
            await model.RefreshAsync();
            Check(model.Alert.Contains("결과 미확인") && !model.Alert.Contains("마지막 판정"),
                "failed history refresh during reinspection never resurrects the previous attempt");
            wire.FailHistory = false;
            await model.RefreshAsync();
            Check(model.Alert.Contains("재검사 결과 대기"), "history recovery returns to reinspection waiting");
            wire.SecondAttempt = true;
            await model.RefreshAsync();
            Check(model.Alert.Contains("검사 결과 확인 필요") && wire.LastInspection == wire.SecondFailed,
                "second failure becomes current only after its own result is recorded");
            wire.Pass = true;
            await model.RefreshAsync();
            Check(model.Alert == "현재 공정 경고 없음", "new PASS replaces rework waiting and failure");
            wire.FailInspection = true;
            await model.RefreshAsync();
            Check(model.Alert.Contains("갱신 실패") && model.Alert.Contains("마지막 판정 PASS"),
                "failed refresh after PASS is also explicitly stale");
            wire.FailInspection = false;
            await model.RefreshAsync();
            Check(model.Alert == "현재 공정 경고 없음", "PASS refresh recovery clears the stale marker");
        }
        finally { model.Stop(); }
    }

    private sealed class LiveInspectionWire : HttpMessageHandler
    {
        private readonly HttpMessageInvoker fallback = new(new MockServer());
        private readonly Guid order = Guid.NewGuid(), pending = Guid.NewGuid(), failed = Guid.NewGuid(), passed = Guid.NewGuid();
        public readonly Guid SecondFailed = Guid.NewGuid();
        public Guid LastInspection;
        public string? CustomVerdict;
        public List<string> CustomReasons = [];
        public bool HoldSecondInspection;
        public int InspectionGets;
        public Guid Cycle = Guid.NewGuid();
        public bool PendingOrder, Pass, FailInspection, FailHistory, ReworkPending, SecondAttempt, ReworkHold;
        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        {
            var path = request.RequestUri!.AbsolutePath;
            var now = DateTimeOffset.UtcNow;
            object? payload = null;
            AdminOrderV1 Row(Guid id, string state, string? cycle) => new(id.ToString(), new("H1", "L1", "R1"),
                "대역", "", "", 3, null, state, 1, cycle, null, now, now);
            if (path == "/api/v1/plant")
                payload = new PlantV1("RUNNING", "INSPECTING", Cycle.ToString(), [],
                    new() { ["cam1"] = true, ["cam2"] = true, ["cam3"] = true, ["cam4"] = true }, now, null);
            if (path == "/api/v1/orders")
                payload = request.RequestUri.Query.Contains("cursor=")
                    ? new OrderPageV1([Row(order, "IN_PROGRESS", Cycle.ToString())], null)
                    : new OrderPageV1(PendingOrder ? [Row(pending, "PENDING", null)] : [], "current-cycle-page");
            if (path == $"/api/v1/orders/{order}/history")
            {
                if (FailHistory) return new(HttpStatusCode.ServiceUnavailable);
                HistoryV1 RowHistory(Guid inspection, string kind, int seconds) => new(Guid.NewGuid().ToString(),
                    order.ToString(), Cycle.ToString(), null, inspection.ToString(), now.AddSeconds(seconds),
                    "INSPECTING", kind, "대역 검사");
                var rows = new List<HistoryV1>();
                if (SecondAttempt) rows.Add(RowHistory(Pass ? passed : SecondFailed, Pass ? "INSPECTION_PASS" : "INSPECTION_PART_MISSING", 2));
                if (ReworkPending) rows.Add(RowHistory(failed, "REWORK_REQUESTED", 1));
                rows.Add(RowHistory(!ReworkPending && Pass ? passed : failed,
                    !ReworkPending && Pass ? "INSPECTION_PASS" : "INSPECTION_PART_MISSING", 0));
                if (CustomVerdict is not null)
                    rows = rows.Select(row => row with { Kind = "INSPECTION_" + CustomVerdict }).ToList();
                if (ReworkHold) rows.Add(RowHistory(failed, "INSPECTION_QR_UNREADABLE", 1));
                if (HoldSecondInspection) rows.Add(RowHistory(SecondFailed, "INSPECTION_QR_UNREADABLE", 3));
                payload = new HistoryPageV1(rows, null);
            }
            if (path.StartsWith("/api/v1/inspections/"))
            {
                InspectionGets++;
                if (FailInspection) return new(HttpStatusCode.ServiceUnavailable);
                LastInspection = Guid.Parse(path.Split('/').Last());
                payload = new InspectionV1(order.ToString(), LastInspection.ToString(), Cycle.ToString(),
                    "P-1", CustomVerdict ?? (LastInspection == passed ? "PASS" : "PART_MISSING"), CustomReasons, null, now, null, null);
            }
            return payload is null ? await fallback.SendAsync(request, ct) : new(HttpStatusCode.OK)
            { Content = new StringContent(JsonSerializer.Serialize(payload, FactoryApiClient.Json), Encoding.UTF8, "application/json") };
        }
    }
}
