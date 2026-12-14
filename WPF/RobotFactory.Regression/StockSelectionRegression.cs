using System.Net;
using System.Net.Http;
using System.Text;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Threading;
using RobotFactory.Admin.Services;
using RobotFactory.Admin.ViewModels;

static partial class Program
{
    static async Task RunStockSelection()
    {
        using var wire = new StockSelectionWire();
        using var http = new HttpClient(wire);
        var model = new DashboardViewModel(new FactoryApiClient(http))
            { AdminToken = "test-only", IsSuperAdmin = true, CameraTabVisible = false, StockKey = "ARM_2" };
        var screen = CreateManagementView(model);
        try
        {
            await model.StartAsync();
            screen.ShowManagementWindow();
            var tabs = (TabControl)screen.FindName("ManagementTabs");
            tabs.SelectedItem = tabs.Items.OfType<TabItem>().Single(tab => Equals(tab.Header, "재고"));
            var window = Window.GetWindow(tabs)!;
            await window.Dispatcher.InvokeAsync(window.UpdateLayout, DispatcherPriority.ContextIdle);
            var selector = (ComboBox)screen.FindName("RestockPartSelector");
            var units = (TextBox)screen.FindName("RestockUnits");
            var register = (Button)screen.FindName("RegisterRestock");
            Check(Equals(selector.SelectedItem, "ARM_2") && selector.Items.Count == 6,
                "the real stock form uses the selected part and all six fixed part options");

            selector.SelectedItem = "H2";
            units.Text = "17";
            selector.IsDropDownOpen = true;
            await window.Dispatcher.InvokeAsync(() => { }, DispatcherPriority.ContextIdle);
            Check(selector.IsDropDownOpen && model.StockKey == "H2" && model.AddedUnits == "17",
                "the user can choose a part and edit a quantity before the next refresh");

            wire.HoldPlant = new(TaskCreationOptions.RunContinuationsAsynchronously);
            var refresh = model.RefreshAsync();
            await Until(() => wire.PlantWaiting);
            await window.Dispatcher.InvokeAsync(() => { }, DispatcherPriority.ContextIdle);
            Check(!model.CanAdminister && !register.IsEnabled,
                "incomplete polling responses still block restock submission");
            Check(selector.IsEnabled && units.IsEnabled && selector.IsDropDownOpen &&
                Equals(selector.SelectedItem, "H2") && model.StockKey == "H2" && units.Text == "17",
                "background polling cannot disable the editor, close its list, or erase draft input");
            Check(model.GetRestockEntry() is null, "stale snapshots cannot produce a submit-ready restock");
            await model.RestockAsync(new("H2", 17));
            Check(wire.RestockPosts == 0, "calling restock directly during refresh cannot send a write");
            wire.HoldPlant.SetResult();
            await refresh;
            wire.HoldPlant = null;
            Check(register.IsEnabled && Equals(selector.SelectedItem, "H2") && model.StockKey == "H2",
                "a completed refresh restores submission without resetting the selected part");

            wire.StockUnits = 9;
            await model.RefreshAsync();
            Check(model.Stock.Single().AvailableUnits == 9 && Equals(selector.SelectedItem, "H2") && units.Text == "17",
                "a changed stock snapshot updates quantities without replacing fixed options or draft input");
            wire.FailStock = true;
            await model.RefreshAsync();
            Check(!register.IsEnabled && selector.IsEnabled && model.StockKey == "H2" && model.AddedUnits == "17",
                "a failed stock read preserves draft editing but never enables submission");
            await model.RestockAsync(new("H2", 17));
            Check(wire.RestockPosts == 0, "failed stock refresh cannot be bypassed by a direct submit call");

            selector.IsDropDownOpen = false;
            wire.FailStock = false;
            model.IsSuperAdmin = false;
            await model.RefreshAsync();
            Check(!model.CanEditRestock && !selector.IsEnabled && !register.IsEnabled,
                "ordinary administrators cannot edit or submit privileged restock forms");
            model.ClearSession();
            Check(!model.CanEditRestock, "logout revokes local draft editing as well as submission");
            window.Close();
        }
        finally
        {
            wire.HoldPlant?.TrySetResult();
            screen.RaiseEvent(new RoutedEventArgs(FrameworkElement.UnloadedEvent));
            model.Stop();
        }
    }

    private sealed class StockSelectionWire : HttpMessageHandler
    {
        private readonly HttpMessageInvoker fallback = new(new ManagementWire());
        public TaskCompletionSource? HoldPlant;
        public bool PlantWaiting, FailStock;
        public int StockUnits, RestockPosts;

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellation)
        {
            var path = request.RequestUri!.AbsolutePath;
            if (path == "/api/v1/plant" && HoldPlant is { } hold)
            {
                PlantWaiting = true;
                await hold.Task.WaitAsync(cancellation);
            }
            if (path == "/api/v1/stock/restocks") RestockPosts++;
            if (path == "/api/v1/stock")
            {
                var json = FailStock
                    ? "{\"code\":\"DEVICE_UNAVAILABLE\",\"message\":\"mock stock unavailable\",\"retry\":\"QUERY_FIRST\"}"
                    : $"{{\"items\":[{{\"stock_key\":\"ARM_1\",\"available_units\":{StockUnits}}}],\"next_cursor\":null}}";
                return new(FailStock ? HttpStatusCode.ServiceUnavailable : HttpStatusCode.OK)
                    { Content = new StringContent(json, Encoding.UTF8, "application/json") };
            }
            return await fallback.SendAsync(request, cancellation);
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing) fallback.Dispose();
            base.Dispose(disposing);
        }
    }
}
