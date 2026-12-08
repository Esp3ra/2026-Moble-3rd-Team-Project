using System.Net.Http;
using System.Net;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Threading;
using RobotFactory.Admin.Services;
using RobotFactory.Admin.ViewModels;
using RobotFactory.Admin.Views;

static partial class Program
{
    static async Task RunCameraInspection()
    {
        using (var wire = new ManagementWire { ReferenceOnlyHistory = true })
        using (var http = new HttpClient(wire))
        {
            var model = new DashboardViewModel(new FactoryApiClient(http))
                { AdminToken = "test-only", OrderState = "전체", CameraTabVisible = false };
            try
            {
                await model.StartAsync();
                Check(model.InspectionChoices.Count == 2 &&
                    model.SelectedInspectionChoice?.Target.InspectionId == wire.Second &&
                    model.Inspection?.Verdict == "PASS",
                    "a newer rework reference is not a new inspection and cannot replace the selected latest verdict");
                Check(model.InspectionContext.Contains("완료 회차"), "completed order is labelled as archived inspection context");
                var photo = await model.InspectionImageAsync();
                Check(photo is not null && model.IsCurrentInspectionPhoto(photo), "photo retains the exact selected archive identity");
                model.SelectedInspectionChoice = model.InspectionChoices.Single(choice => choice.Target.InspectionId == wire.First);
                await Until(() => model.Inspection?.InspectionId == wire.First.ToString());
                Check(model.InspectionContext.Contains("이전 검사 선택") && !model.IsCurrentInspectionPhoto(photo!),
                    "a fetched photo cannot be opened as evidence for a different inspection");
                wire.PhotoResponse = HttpStatusCode.Unauthorized;
                model.SessionExpired += model.ClearSession;
                Check(await model.InspectionImageAsync() is null && model.AdminToken.Length == 0 && !model.CanViewImage,
                    "photo authentication failure revokes the session instead of presenting missing/deleted evidence");
            }
            finally { model.Stop(); }
        }

        using (var wire = new ManagementWire { OrderStatus = "IN_PROGRESS" })
        using (var http = new HttpClient(wire))
        {
            wire.ActiveCycle = wire.Cycle;
            var model = new DashboardViewModel(new FactoryApiClient(http))
                { AdminToken = "test-only", OrderState = "전체", IsSuperAdmin = true, CameraTabVisible = false };
            try
            {
                await model.StartAsync();
                var screen = CreateManagementView(model);
                screen.Measure(new Size(1800, 950));
                screen.Arrange(new Rect(0, 0, 1800, 950));
                screen.UpdateLayout();
                await screen.Dispatcher.InvokeAsync(() => { }, DispatcherPriority.DataBind);
                var label = (TextBlock)screen.FindName("OperatorInspectionContext");
                Check(model.InspectionContext.Contains("현재 진행 회차") && label.Text == model.InspectionContext,
                    $"worker view identifies the selected inspection as the running cycle: {model.InspectionContext}, {label.Text}");
                wire.ActiveCycle = Guid.NewGuid();
                await model.RefreshAsync();
                await screen.Dispatcher.InvokeAsync(() => { }, DispatcherPriority.DataBind);
                Check(model.InspectionContext.Contains("다른 회차") && label.Text == model.InspectionContext,
                    "cycle changes update context without changing the selected archived verdict");
                Check(!model.CanDeleteImage, "an open order cannot offer archive deletion");
                await model.DeleteImageAsync(new(new(wire.Order, wire.Cycle, wire.Second), wire.SecondArchive));
                Check(wire.DeletedArchive is null, "direct photo deletion also rejects an open order before sending HTTP");
            }
            finally { model.Stop(); }
        }

        using (var wire = new ManagementWire())
        using (var http = new HttpClient(wire))
        {
            var model = new DashboardViewModel(new FactoryApiClient(http))
                { AdminToken = "test-only", OrderState = "전체", CameraTabVisible = false };
            var screen = CreateManagementView(model);
            // Exercise the real photo button without opening a live camera connection.
            ((FrameworkElement)screen.FindName("CamerasCard")).Visibility = Visibility.Collapsed;
            var host = new Window { Content = screen, Width = 1200, Height = 900, ShowInTaskbar = false };
            Window? photoWindow = null;
            try
            {
                host.Show();
                await Until(() => model.Inspection?.InspectionId == wire.Second.ToString() && model.CanViewImage);
                var button = Descendants<Button>(screen).Single(item => Equals(item.Content, "검사 사진 보기"));
                button.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
                await Until(() => Application.Current.Windows.Cast<Window>().Any(window => window.Title == "보관 검사 사진"));
                photoWindow = Application.Current.Windows.Cast<Window>().Single(window => window.Title == "보관 검사 사진");
                var image = Descendants<System.Windows.Controls.Image>(photoWindow).Single();
                var zoom = Descendants<Slider>(photoWindow).Single();
                var width = image.Width;
                zoom.Value = 2;
                Check(Math.Abs(image.Width - width * 2) < .01 && image.Stretch == System.Windows.Media.Stretch.Uniform,
                    "photo zoom preserves its source aspect ratio");
                model.ClearSession();
                await screen.Dispatcher.InvokeAsync(() => { }, DispatcherPriority.ContextIdle);
                Check(!photoWindow.IsVisible,
                    "clearing session credentials closes an open inspection photo even before dashboard unload");
                Check(image.Source is null, "closed photo windows release their displayed evidence");

                model.AdminToken = "test-only";
                model.OrderState = "전체";
                await model.StartAsync();
                button.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
                await Until(() => Application.Current.Windows.Cast<Window>().Any(window => window.Title == "보관 검사 사진"));
                photoWindow = Application.Current.Windows.Cast<Window>().Single(window => window.Title == "보관 검사 사진");
                model.ReportSessionExpired();
                await screen.Dispatcher.InvokeAsync(() => { }, DispatcherPriority.ContextIdle);
                Check(!photoWindow.IsVisible, "a session-revocation event directly closes an open photo");
            }
            finally
            {
                photoWindow?.Close();
                host.Close();
                model.Stop();
            }
        }
    }
}
