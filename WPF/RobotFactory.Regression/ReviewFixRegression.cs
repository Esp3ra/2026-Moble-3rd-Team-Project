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

        using var management = new ManagementWire();
        using var managementHttp = new HttpClient(management);
        var admin = new DashboardViewModel(new FactoryApiClient(managementHttp))
            { AdminToken = "test-only", IsSuperAdmin = true, CameraTabVisible = false };
        var screen = CreateManagementView(admin);
        try
        {
            await admin.StartAsync();
            // Six production stock types and a full account page reproduce the review conditions.
            admin.Stock.Clear();
            foreach (var key in new[] { "HEAD_1", "HEAD_2", "HEAD_3", "ARM_1", "ARM_2", "ARM_3" })
                admin.Stock.Add(new(key, 5));
            screen.ShowManagementWindow();
            var tabs = (TabControl)screen.FindName("ManagementTabs");
            var window = Window.GetWindow(tabs)!;
            foreach (var size in new[] { new Size(1024, 640), new Size(800, 540), new Size(640, 420) })
            {
                window.Width = size.Width;
                window.Height = size.Height;
                tabs.SelectedIndex = 2;
                await window.Dispatcher.InvokeAsync(() => window.UpdateLayout(), DispatcherPriority.ContextIdle);
                var list = (ListBox)screen.FindName("AccountList");
                Check(list.Items.Count == 100 && list.ActualHeight >= 140, $"account list keeps usable height at {size}");
                Reveal(screen, "AccountsScroll", list, size);
                list.SelectedIndex = 1;
                Check(Equals(admin.SelectedAccount, list.SelectedItem), "visible account list retains selection binding");
                admin.RoleToSet = "SUPER_ADMIN";
                Check(((Button)screen.FindName("ChangeAccountRole")).IsEnabled, "selected account role action stays enabled");
                Reveal(screen, "AccountsScroll", (Button)screen.FindName("ChangeAccountRole"), size);
                tabs.SelectedIndex = 1;
                window.UpdateLayout();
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

    private sealed class LiveInspectionWire : HttpMessageHandler
    {
        private readonly HttpMessageInvoker fallback = new(new MockServer());
        private readonly Guid order = Guid.NewGuid(), pending = Guid.NewGuid(), failed = Guid.NewGuid(), passed = Guid.NewGuid();
        public Guid Cycle = Guid.NewGuid();
        public bool PendingOrder, Pass;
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
                payload = new HistoryPageV1([new(Guid.NewGuid().ToString(), order.ToString(), Cycle.ToString(), null,
                    (Pass ? passed : failed).ToString(), now, "INSPECTING", "INSPECTION_RESULT", "대역 검사")], null);
            if (path.StartsWith("/api/v1/inspections/"))
                payload = new InspectionV1(order.ToString(), (Pass ? passed : failed).ToString(), Cycle.ToString(),
                    "P-1", Pass ? "PASS" : "PART_MISSING", [], null, now, null, null);
            return payload is null ? await fallback.SendAsync(request, ct) : new(HttpStatusCode.OK)
            { Content = new StringContent(JsonSerializer.Serialize(payload, FactoryApiClient.Json), Encoding.UTF8, "application/json") };
        }
    }
}
