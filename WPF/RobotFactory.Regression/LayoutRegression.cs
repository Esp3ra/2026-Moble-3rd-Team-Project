using System.IO;
using System.Net.Http;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using RobotFactory.Admin;
using RobotFactory.Admin.Services;
using RobotFactory.Admin.ViewModels;
using RobotFactory.Admin.Views;

static partial class Program
{
    static async Task RunLayout()
    {
        using var wire = new MockServer { EnvironmentName = "SIMULATION" };
        using var http = new HttpClient(wire);
        var model = new DashboardViewModel(new RobotFactory.Admin.Services.FactoryApiClient(http))
            { AdminToken = "test-only", CameraTabVisible = false };
        Check(model.OrderState == "PENDING", "new dashboard defaults to pending acceptance orders");
        model.OrderState = "전체"; // Historical data remains explicitly accessible.
        await model.StartAsync();
        var view = CreateManagementView(model);
        try
        {
            CheckStableLayoutDuringRefresh(model);
            view.Measure(new Size(2000, 950));
            view.Arrange(new Rect(0, 0, 2000, 950));
            view.UpdateLayout();
            var names = new[] { "OrdersCard", "SelectedOrderColumn", "CamerasCard", "OperatorInfoCard" };
            var cards = names.Select(name => (FrameworkElement)view.FindName(name)).ToArray();
            var left = cards.Select(card => card.TranslatePoint(new Point(), view).X).ToArray();
            Check(left.SequenceEqual(left.Order()), "orders, selection/pallet, cameras, worker information follow the approved order");
            Check(cards.All(card => card.ActualWidth >= 200 && card.ActualHeight >= 500), "main panels retain usable space without the old bottom warning/history row");
            for (var index = 0; index < cards.Length - 1; index++)
                Check(left[index] + cards[index].ActualWidth <= left[index + 1] + 1, "main panels do not overlap");
            var placeholder = (Button)view.FindName("RegisterPalletReturn");
            Check(!placeholder.IsEnabled, "pallet return requires an eligible selected pallet and physical confirmation");
            var host = (Border)view.FindName("ManagementHost");
            var tabs = (TabControl)view.FindName("ManagementTabs");
            Check(!model.CanOpenManagement, "ordinary account cannot access management");
            view.ShowManagementWindow();
            Check(ReferenceEquals(host.Child, tabs), "direct window entry also rejects non-super-admin accounts");
            model.IsSuperAdmin = true;
            Check(model.CanOpenManagement, "authenticated super-admin can access management");
            var posts = wire.Posts;
            view.ShowManagementWindow();
            var popup = Window.GetWindow(tabs)!;
            view.ShowManagementWindow();
            Check(ReferenceEquals(popup, Window.GetWindow(tabs)), "repeated manager open reuses the same live controls/window");
            Check(tabs.Items.Count == 5 && host.Child is null, "five management tabs move into their own window");
            tabs.SelectedIndex = 4;
            popup.UpdateLayout();
            var settlementButtons=Descendants<Button>((DependencyObject)((TabItem)tabs.Items[4]).Content).ToArray();
            Check(settlementButtons.Single(button=>Equals(button.Content,"실적 조회")).IsEnabled &&
                !settlementButtons.Single(button=>Equals(button.Content,"조회 결과를 PDF로 저장")).IsEnabled,
                "authenticated super-admin may query; export requires a successful result");
            Check(wire.Posts == posts, "opening UI and unimplemented settlement creates no writes");
            if (Environment.GetEnvironmentVariable("MOBOT_UI_CAPTURE_DIR") is { Length: > 0 } popupOutput)
            {
                Directory.CreateDirectory(popupOutput);
                var surface = (FrameworkElement)popup.Content;
                var bitmap = new RenderTargetBitmap((int)Math.Ceiling(surface.ActualWidth),
                    (int)Math.Ceiling(surface.ActualHeight), 96, 96, PixelFormats.Pbgra32);
                bitmap.Render(surface);
                var encoder = new PngBitmapEncoder(); encoder.Frames.Add(BitmapFrame.Create(bitmap));
                using var file = File.Create(Path.Combine(popupOutput, "settlement-disabled.png"));
                encoder.Save(file);
            }
            popup.Close();
            Check(ReferenceEquals(host.Child, tabs), "closing manager returns controls for reuse");
            view.ShowManagementWindow();
            var reopened = Window.GetWindow(tabs)!;
            Check(!ReferenceEquals(popup, reopened), "manager can reopen after closing");
            // The actual screen teardown path must close its detached panels.
            view.RaiseEvent(new RoutedEventArgs(FrameworkElement.UnloadedEvent));
            Check(!reopened.IsVisible, "logout/view teardown closes detached management content");
            model.ClearSession();
            Check(model.OrderState == "PENDING", "session reset restores pending default");
            Check(!model.CanOpenManagement, "cleared credentials revoke management access");
        }
        finally { model.Stop(); }

        await CheckDashboardWindowLifetime();

        // Optional offline render: no window is shown and no real server is used.
        if (Environment.GetEnvironmentVariable("MOBOT_UI_CAPTURE_DIR") is { Length: > 0 } output)
        {
            Directory.CreateDirectory(output);
            var screenModel = new DashboardViewModel(new RobotFactory.Admin.Services.FactoryApiClient(http))
                { AdminToken = "test-only", OrderState = "전체", CameraTabVisible = false };
            try
            {
                await screenModel.StartAsync();
                var shell = new MainWindow { DataContext = new
                {
                    CurrentView = screenModel, IsLoggedIn = true, IsLoggedOut = false,
                    SessionDisplay = "격리 UI 검증 · 모의 HTTP · 실물 장비 미사용"
                }};
                var surface = (FrameworkElement)shell.Content;
                surface.Measure(new Size(1920, 1040));
                surface.Arrange(new Rect(0, 0, 1920, 1040));
                surface.UpdateLayout();
                var bitmap = new RenderTargetBitmap(1920, 1040, 96, 96, PixelFormats.Pbgra32);
                var background = new DrawingVisual();
                using (var drawing = background.RenderOpen())
                    drawing.DrawRectangle(shell.Background, null, new Rect(0, 0, 1920, 1040));
                bitmap.Render(background);
                bitmap.Render(surface);
                var encoder = new PngBitmapEncoder(); encoder.Frames.Add(BitmapFrame.Create(bitmap));
                using var file = File.Create(Path.Combine(output, "operator-offline.png")); encoder.Save(file);
                shell.Close();
            }
            finally { screenModel.Stop(); }
        }
    }

    private static async Task CheckDashboardWindowLifetime()
    {
        using var wire = new OrderHistoryWire();
        wire.Inner.VideoReady = true;
        using var http = new HttpClient(wire);
        var api = new FactoryApiClient(http);
        DashboardViewModel NewSession() => new(api)
            { AdminToken = "test-only", IsSuperAdmin = true, OrderState = "전체" };
        var model = NewSession();
        var view = CreateManagementView(model);
        var owner = new Window { Content = view, Width = 1300, Height = 750, ShowInTaskbar = false };
        owner.Show();
        try
        {
            T Find<T>(string name) where T : FrameworkElement => (T)view.FindName(name);
            void Click(string name) => Find<Button>(name).RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
            var preview = Find<Grid>("QrPreview");
            var newPassword = Find<PasswordBox>("NewPassword");
            var historyPanel = Find<Border>("OrderHistoryPanel");
            var historyList = Find<ListBox>("HistoryList");
            var copy = Find<Button>("CopyHistoryIds");
            var historyMore = Find<Button>("HistoryMoreButton");
            var orders = Find<ListBox>("OrderList");
            await Until(() => view.IsLoaded && model.History.Count == 50 && preview.DataContext is QrRoiViewModel { CanSetRoi: true });
            var qr = (QrRoiViewModel)preview.DataContext;

            var posts = wire.Inner.Posts;
            Click("OpenOrderHistory");
            var history = Window.GetWindow(historyPanel)!;
            Check(history.Owner == owner && ReferenceEquals(historyPanel.DataContext, model), "history shares the owned dashboard model");
            history.WindowState = WindowState.Minimized;
            Click("OpenOrderHistory");
            Check(Window.GetWindow(historyPanel) == history && history.WindowState == WindowState.Normal, "opening history again restores its original window");
            history.Width = 640;
            history.Height = 420;
            history.UpdateLayout();
            CheckControlBounds(historyMore, (FrameworkElement)history.Content);
            CheckControlBounds(copy, (FrameworkElement)history.Content);
            Click("HistoryMoreButton");
            await Until(() => model.History.Count == 60 && !historyMore.IsEnabled);
            var historyFilter = Find<ComboBox>("HistoryFilterPicker");
            historyFilter.SetCurrentValue(ComboBox.SelectedItemProperty, "오류");
            await Until(() => model.HistoryFilter == "오류" && historyList.Items.Count == 4);
            historyList.SetCurrentValue(ListBox.SelectedItemProperty, model.History.Single(row => row.CommandId == wire.CommandId));
            await Until(() => copy.IsEnabled && model.SelectedHistoryIds.Contains(wire.CommandId));
            Check(model.ReconcileCommandId == wire.CommandId, "choosing history in its window still supplies the current command to management");

            orders.SetCurrentValue(ListBox.SelectedItemProperty, model.Orders.Single(order => order.OrderId == wire.OldOrder));
            await Until(() => model.History.Count == 1 && model.History[0].OrderId == wire.OldOrder);
            Check(Window.GetWindow(historyPanel) == history && model.CycleInfo.Contains(wire.ActiveCycle) &&
                model.ReconcileCommandId == "" && !copy.IsEnabled, "changing orders refreshes the open window and clears the previous command");
            model.OrderState = "PENDING";
            Check(model.History.Count == 0 && !Find<Button>("OpenOrderHistory").IsEnabled && !historyMore.IsEnabled &&
                model.HistoryStatus.Contains("선택하세요"), "an empty filter clears the open history and disables its stale actions");
            model.OrderState = "전체";
            orders.SetCurrentValue(ListBox.SelectedItemProperty, model.Orders.Single(order => order.OrderId == wire.OldOrder));

            history.Close();
            Check(Find<Border>("HistoryHost").Child == historyPanel, "closing history returns the original controls to its host");
            Click("OpenOrderHistory");
            var reopenedHistory = Window.GetWindow(historyPanel)!;
            Check(reopenedHistory != history && reopenedHistory.Owner == owner, "history can reopen with the same controls");

            view.ShowManagementWindow();
            var management = Window.GetWindow(Find<TabControl>("ManagementTabs"))!;
            Click("OpenQrRoi");
            var roi = owner.OwnedWindows.OfType<Window>().Single(window => window.Content is QrRoiView);
            Click("OpenQrRoi");
            Check(owner.OwnedWindows.OfType<Window>().Count(window => window.Content is QrRoiView) == 1 &&
                ReferenceEquals(((FrameworkElement)roi.Content).DataContext, qr), "QR preview and popup share one viewer");
            roi.Close();
            Check(qr.CanSetRoi && ReferenceEquals(preview.DataContext, qr), "closing the QR popup keeps the visible preview running");
            Click("OpenQrRoi");
            roi = owner.OwnedWindows.OfType<Window>().Single(window => window.Content is QrRoiView);

            newPassword.Password = "unsaved-test-value";
            model.ClearSession();
            Check(!management.IsVisible && !reopenedHistory.IsVisible && !roi.IsVisible && roi.Content is null &&
                preview.DataContext is null && !qr.CanSetRoi && model.Cam1 is null,
                "local logout teardown closes the windows and disposes the camera viewer");
            Check(newPassword.Password.Length == 0 && !model.IsSuperAdmin,
                "local logout clears the unsaved password field and the cached admin role");
            Check(wire.Inner.Posts == posts && wire.ReconcilePosts.Count == 0, "opening and closing windows produces no writes");

            model = NewSession();
            var revoked = model;
            revoked.SessionExpired += revoked.ClearSession;
            view.DataContext = revoked;
            await Until(() => revoked.SelectedOrder is not null && preview.DataContext is QrRoiViewModel { CanSetRoi: true });
            var secondQr = (QrRoiViewModel)preview.DataContext!;
            Check(!ReferenceEquals(qr, secondQr), "a new session has its own live camera viewer");
            Click("OpenOrderHistory");
            view.ShowManagementWindow();
            Click("OpenQrRoi");
            newPassword.Password = "unsaved-test-value";
            wire.Inner.Fail = "plant";
            wire.Inner.Unauthorized = true;
            await revoked.RefreshAsync();
            await Until(() => revoked.AdminToken == "");
            Check(owner.OwnedWindows.Count == 0 && preview.DataContext is null && !secondQr.CanSetRoi &&
                wire.Inner.Posts == posts, "mock HTTP 401 closes all panels and cancels camera polling");
            Check(newPassword.Password.Length == 0 && !revoked.IsSuperAdmin,
                "mock HTTP 401 clears the unsaved password field and the cached admin role");
        }
        finally { owner.Close(); }
    }

    private static void CheckControlBounds(FrameworkElement control, FrameworkElement surface)
    {
        var bounds = control.TransformToAncestor(surface).TransformBounds(new Rect(control.RenderSize));
        Check(control.Visibility == Visibility.Visible && bounds.Width > 0 && bounds.Height > 0 && bounds.Left >= -1 && bounds.Top >= -1 &&
            bounds.Right <= surface.ActualWidth + 1 && bounds.Bottom <= surface.ActualHeight + 1,
            $"{control.Name} stays within the visible surface: {bounds}");
    }

    static IEnumerable<T> Descendants<T>(DependencyObject root) where T : DependencyObject
    {
        if (root is T match) yield return match;
        foreach (var child in LogicalTreeHelper.GetChildren(root).OfType<DependencyObject>())
            foreach (var result in Descendants<T>(child)) yield return result;
    }

    static void CheckStableLayoutDuringRefresh(DashboardViewModel model)
    {
        var shell = new MainWindow { DataContext = new
        {
            CurrentView = model, IsLoggedIn = true, IsLoggedOut = false, SessionDisplay = "UI regression"
        }};
        try
        {
            var surface = (FrameworkElement)shell.Content;
            void Layout(double width = 1920, double height = 1080)
            {
                surface.Measure(new Size(width, height));
                surface.Arrange(new Rect(0, 0, width, height));
                surface.UpdateLayout();
            }
            Layout();
            var content = (FrameworkElement)shell.FindName("DashboardContent");
            var alert = (TextBlock)shell.FindName("OverallAlertText");
            alert.Text = "현재 공정 경고 없음";
            Layout();
            var initialY = content.TranslatePoint(new Point(), surface).Y;
            alert.Text = string.Concat(Enumerable.Repeat("서버 연결 끊김 · 마지막 수신 상태 표시 · 조작 차단. ", 8));
            Layout();
            Check(Math.Abs(content.TranslatePoint(new Point(), surface).Y - initialY) < .1,
                "short/long refresh warnings must not resize the overall dashboard");
            var dashboard = VisualChildren<DashboardView>(surface).Single();
            var panelNames = new[] { "DeviceStatusCard", "ProcessStatusCard", "OrdersCard", "SelectedOrderColumn", "CamerasCard", "OperatorInfoCard" };
            var panels = panelNames.Select(name => (FrameworkElement)dashboard.FindName(name)).ToArray();
            foreach (var (width, height) in new[] { (1920, 1080), (1280, 720), (1024, 640), (1920, 1080) })
            {
                Layout(width, height);
                foreach (var panel in panels)
                    CheckControlBounds(panel, surface);
                var bounds = panels.Select(panel => panel.TransformToAncestor(surface).TransformBounds(new Rect(panel.RenderSize))).ToArray();
                Check(bounds[0].Right <= bounds[1].Left + 1 && bounds[0].Width < bounds[1].Width,
                    "narrow equipment status and wider live process stay side by side");
                for (var index = 2; index < bounds.Length - 1; index++)
                    Check(bounds[index].Right <= bounds[index + 1].Left + 1, "dashboard columns remain in order without overlap");
                CheckControlBounds((Button)dashboard.FindName("OpenOrderHistory"), surface);
                CheckControlBounds((Button)shell.FindName("GlobalPauseButton"), surface);
            }
            var camera = (FrameworkElement)dashboard.FindName("CameraGrid");
            var qrStatus = (TextBlock)dashboard.FindName("QrStatusText");
            var feedback = (TextBlock)dashboard.FindName("OperationFeedbackText");
            var images = VisualChildren<Image>(camera).ToArray();
            qrStatus.Text = "CAM1 QR · 회차 대기"; feedback.Text = "완료";
            foreach (var image in images) image.Source = null;
            Layout();
            var original = camera.TransformToAncestor(surface).TransformBounds(new Rect(camera.RenderSize));
            var pixelSizes = new[] { (1920, 1080), (480, 640), (640, 480), (1920, 1080) };
            foreach (var (width, height) in pixelSizes)
            {
                var pixels = new byte[width * height * 4];
                var source = BitmapSource.Create(width, height, 96, 96, PixelFormats.Bgra32, null, pixels, width * 4);
                source.Freeze();
                foreach (var image in images) image.Source = source;
                qrStatus.Text = string.Concat(Enumerable.Repeat("QR 응답 확인 중 · ", 5));
                feedback.Text = string.Join("\n", Enumerable.Repeat("요청 응답 유실 · 상태 조회로 확인합니다.", 6));
                Layout();
                var current = camera.TransformToAncestor(surface).TransformBounds(new Rect(camera.RenderSize));
                Check(Math.Abs(original.Y - current.Y) < .1 && Math.Abs(original.Height - current.Height) < .1,
                    "camera geometry must stay fixed across frame sizes and changing QR/operation messages");
            }
        }
        finally { shell.Close(); }
    }

    static IEnumerable<T> VisualChildren<T>(DependencyObject root) where T : DependencyObject
    {
        if (root is T value) yield return value;
        for (var index = 0; index < VisualTreeHelper.GetChildrenCount(root); index++)
            foreach (var child in VisualChildren<T>(VisualTreeHelper.GetChild(root, index))) yield return child;
    }
}
