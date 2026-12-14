using System.Net.Http;
using System.Net;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media.Imaging;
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
                var picker = (ListBox)screen.FindName("InspectionPicker");
                Check(model.InspectionContext.Contains("현재 진행 회차") && Equals(picker.ToolTip, model.InspectionContext),
                    $"worker view identifies the selected inspection as the running cycle: {model.InspectionContext}, {picker.ToolTip}");
                wire.ActiveCycle = Guid.NewGuid();
                await model.RefreshAsync();
                await screen.Dispatcher.InvokeAsync(() => { }, DispatcherPriority.DataBind);
                Check(model.InspectionContext.Contains("다른 회차") && Equals(picker.ToolTip, model.InspectionContext),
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
            DashboardViewModel NewSession() => new(new FactoryApiClient(http))
                { AdminToken = "test-only", OrderState = "전체", CameraTabVisible = false };
            var model = NewSession();
            var screen = CreateManagementView(model);
            // Exercise the real photo button without opening a live camera connection.
            ((FrameworkElement)screen.FindName("CamerasCard")).Visibility = Visibility.Collapsed;
            var host = new Window { Content = screen, Width = 1200, Height = 900, ShowInTaskbar = false };
            var button = Descendants<Button>(screen).Single(item => Equals(item.Content, "검사 사진 보기"));
            IEnumerable<InspectionPhotoWindow> VisiblePhotos() =>
                host.OwnedWindows.OfType<InspectionPhotoWindow>().Where(window => window.IsVisible);
            void ClickPhoto() => button.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));

            async Task<InspectionPhotoWindow> WaitForPhotoAsync()
            {
                await Until(() => VisiblePhotos().Any(window => window.IsLoaded));
                await screen.Dispatcher.InvokeAsync(() => { }, DispatcherPriority.ApplicationIdle);
                return VisiblePhotos().Single();
            }

            async Task<InspectionPhotoWindow> OpenPhotoAsync()
            {
                await Until(() => model.CanViewImage && button.IsEnabled);
                ClickPhoto();
                return await WaitForPhotoAsync();
            }

            async Task<TaskCompletionSource> HoldEarlierPhotoAsync()
            {
                await Until(() => model.InspectionChoices.Any(choice => choice.Target.InspectionId == wire.First));
                model.SelectedInspectionChoice = model.InspectionChoices.Single(choice => choice.Target.InspectionId == wire.First);
                await Until(() => model.Inspection?.InspectionId == wire.First.ToString() && button.IsEnabled);
                var reply = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
                wire.PhotoWaiting = false;
                wire.HoldFirstPhoto = reply;
                ClickPhoto();
                await Until(() => wire.PhotoWaiting);
                return reply;
            }

            try
            {
                host.Show();
                var reply = await HoldEarlierPhotoAsync();
                var reads = wire.PhotoReads;
                wire.PhotoResponse = HttpStatusCode.ServiceUnavailable;
                ClickPhoto();
                Check(reads == 1 && wire.PhotoReads == reads && !VisiblePhotos().Any(),
                    $"a repeated photo click while loading keeps the original GET: expected {reads}, got {wire.PhotoReads}");
                wire.PhotoResponse = HttpStatusCode.OK;
                reply.SetResult();
                var photoWindow = await WaitForPhotoAsync();
                var image = Descendants<Image>(photoWindow).Single();
                Check(wire.PhotoReads == reads && image.Source is BitmapSource { PixelWidth: 8 },
                    "one successful GET opens a single window for the requested photo");

                ClickPhoto();
                Check(VisiblePhotos().Single() == photoWindow && wire.PhotoReads == reads,
                    "a repeated photo click activates the same window without another download");
                var zoom = Descendants<Slider>(photoWindow).Single();
                var width = image.Width;
                zoom.Value = 2;
                Check(Math.Abs(image.Width - width * 2) < .01 && image.Stretch == System.Windows.Media.Stretch.Uniform,
                    "photo zoom preserves its source aspect ratio");
                photoWindow.Close();
                wire.PhotoResponse = HttpStatusCode.ServiceUnavailable;
                ClickPhoto();
                await Until(() => model.InspectionPhotoStatus == "보관 사진 조회 실패");
                Check(wire.PhotoReads == reads + 1 && !VisiblePhotos().Any(), "failed photo requests leave the window closed");
                wire.PhotoResponse = HttpStatusCode.OK;
                photoWindow = await OpenPhotoAsync();
                Check(wire.PhotoReads == reads + 2, "an explicit retry after failure makes a new GET and opens the photo");
                image = Descendants<Image>(photoWindow).Single();
                model.ClearSession();
                await screen.Dispatcher.InvokeAsync(() => { }, DispatcherPriority.ContextIdle);
                Check(screen.IsLoaded && !photoWindow.IsVisible,
                    "clearing session credentials closes an open inspection photo even before dashboard unload");
                Check(image.Source is null, "closed photo windows release their displayed evidence");

                model = NewSession();
                screen.DataContext = model;
                photoWindow = await OpenPhotoAsync();
                model.ReportSessionExpired();
                await screen.Dispatcher.InvokeAsync(() => { }, DispatcherPriority.ContextIdle);
                Check(!photoWindow.IsVisible && photoWindow.Content is null,
                    "a session-revocation event directly closes an open photo and releases its content");

                reply = await HoldEarlierPhotoAsync();
                model = NewSession();
                screen.DataContext = model;
                reply.SetResult();
                photoWindow = await OpenPhotoAsync();
                Check(Descendants<Image>(photoWindow).Single().Source is BitmapSource { PixelWidth: 12 },
                    "a delayed photo from a replaced session cannot open in the new dashboard");
                photoWindow.Close();

                photoWindow = await OpenPhotoAsync();
                model = NewSession();
                screen.DataContext = model;
                Check(screen.IsLoaded && !photoWindow.IsVisible && photoWindow.Content is null,
                    "replacing the dashboard closes the previous session's photo before the view unloads");
                Check(await OpenPhotoAsync() != photoWindow, "the replacement dashboard opens its own photo window");
            }
            finally
            {
                host.Close();
                model.Stop();
                await screen.Dispatcher.InvokeAsync(() => { }, DispatcherPriority.ApplicationIdle);
            }
        }
    }
}
