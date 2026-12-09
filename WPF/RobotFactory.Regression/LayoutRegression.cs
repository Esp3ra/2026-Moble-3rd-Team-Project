using System.IO;
using System.Net.Http;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using RobotFactory.Admin;
using RobotFactory.Admin.ViewModels;
using RobotFactory.Admin.Views;

static partial class Program
{
    static async Task RunLayout()
    {
        using var wire = new MockServer();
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
            void Layout()
            {
                surface.Measure(new Size(1920, 1040));
                surface.Arrange(new Rect(0, 0, 1920, 1040));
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
