using System.Net;
using System.Net.Http;
using System.Net.Sockets;
using System.Text;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Threading;
using RobotFactory.Admin;
using RobotFactory.Admin.Services;
using RobotFactory.Admin.ViewModels;
using RobotFactory.Admin.Views;

static partial class Program
{
    static async Task RunSecondReviewFixes()
    {
        foreach (var environment in new[] { "HARDWARE", "SIMULATION" })
        {
            using var wire = new ReviewActionWire();
            wire.Base.EnvironmentName = environment;
            wire.Base.PlantUpdatedAt = new DateTimeOffset(2000, 1, 1, 0, 0, 0, TimeSpan.Zero);
            using var http = new HttpClient(wire);
            var model = new DashboardViewModel(new FactoryApiClient(http)) { AdminToken = "test-only", CameraTabVisible = false };
            _ = CreateManagementView(model);
            await model.StartAsync();
            var shell = new MainWindow { DataContext = new { CurrentView = model, IsLoggedIn = true, SessionDisplay = "test" } };
            try
            {
                void Layout()
                {
                    var surface = (FrameworkElement)shell.Content;
                    surface.Measure(new Size(1920, 1080));
                    surface.Arrange(new Rect(0, 0, 1920, 1080));
                    surface.UpdateLayout();
                }
                Layout();
                Check(model.CanStart && Descendants<TextBlock>(shell).Any(text => text.Text.Contains(model.OperatingModeLabel)),
                    "READY shows the actual operating mode: " + environment);
                Check(model.OperatingModeLabel == (environment == "SIMULATION" ? "모의 모드" : "실물 모드"),
                    "hardware and simulation have distinct labels");
                var stamp = model.HeaderConnectionDetail.Split("마지막 수신 ").Last();
                Check(model.HeaderConnectionDetail.Contains(DateTime.Now.ToString("HH:mm")) &&
                    !model.HeaderConnectionDetail.Contains(wire.Base.PlantUpdatedAt.Value.ToLocalTime().ToString("HH:mm:ss")),
                    "the displayed receive time comes from a successful poll rather than old plant.updated_at");

                wire.RejectAccept = true;
                await model.AcceptAsync();
                await shell.Dispatcher.InvokeAsync(() => { }, DispatcherPriority.DataBind);
                Layout();
                var feedback = (TextBlock)shell.FindName("OperationFeedbackText");
                Check(feedback.Text.Contains("수락 거부") && feedback.Visibility == Visibility.Visible && feedback.ActualHeight > 0,
                    $"visible failure text: {feedback.Text}, model={model.ActionStatus}, height={feedback.ActualHeight}");
                wire.Base.DropPlantPostReply = true;
                await model.PlantActionAsync("START");
                await shell.Dispatcher.InvokeAsync(() => { }, DispatcherPriority.DataBind);
                Layout();
                Check(feedback.Text.Contains("응답 유실") && feedback.Visibility == Visibility.Visible,
                    "unknown plant submission displays the result-recheck notice");
                wire.Base.Fail = "plant";
                await model.RefreshAsync();
                Check(model.HeaderConnectionDetail.EndsWith(stamp), "disconnect keeps the actual last successful receive time");
            }
            finally { shell.Close(); model.Stop(); }
        }

        using (var wire = new ManagementWire { HideFirstInspection = true })
        using (var http = new HttpClient(wire))
        {
            var model = new DashboardViewModel(new FactoryApiClient(http))
                { AdminToken = "test-only", OrderState = "전체", CameraTabVisible = false };
            try
            {
                await model.StartAsync();
                Check(model.InspectionChoices.Single().AttemptNumber == 2 && model.Inspection?.AttemptNumber == 2,
                    "a surviving second inspection stays second when the first verdict history was deleted");
                wire.HideFirstInspection = false;
                wire.FailFirstInspection = true;
                await model.RefreshAsync();
                Check(model.InspectionChoices.Single(row => row.Target.InspectionId == wire.First).Label == "검사 기록",
                    "unavailable attempt metadata uses the neutral label");
            }
            finally { model.Stop(); }
        }

        foreach (var serverTrial in new[] { false, true })
        foreach (var selectedTrial in new[] { false, true })
            await CheckScreenLoginMode(serverTrial, selectedTrial);
    }

    private static async Task CheckScreenLoginMode(bool serverTrial, bool selectedTrial)
    {
        var portProbe = new TcpListener(IPAddress.Loopback, 0);
        portProbe.Start();
        var port = ((IPEndPoint)portProbe.LocalEndpoint).Port;
        portProbe.Stop();
        using var listener = new HttpListener();
        listener.Prefixes.Add($"http://127.0.0.1:{port}/");
        listener.Start();
        var accepted = serverTrial == selectedTrial;
        var server = Task.Run(async () =>
        {
            var catalog = await listener.GetContextAsync();
            if (serverTrial)
            {
                catalog.Response.Headers["X-Mobot-Test-Run"] = "test";
                catalog.Response.Headers["X-Mobot-Test-Flow"] = "ir1-cam1-v1";
                catalog.Response.Headers["X-Mobot-Test-Accounts"] = "1";
            }
            catalog.Response.StatusCode = 200;
            catalog.Response.Close();
            if (!accepted) return;
            var login = await listener.GetContextAsync();
            Check(login.Request.Url!.AbsolutePath == (serverTrial ? "/api/v1/station/auth/login" : "/api/v1/auth/login"),
                "the selected mode uses the correct authentication route");
            var bytes = Encoding.UTF8.GetBytes("{\"token\":\"test-only\",\"account\":{\"account_id\":\"1\",\"role\":\"ADMIN\",\"display_name\":\"test\"}}");
            login.Response.ContentType = "application/json";
            await login.Response.OutputStream.WriteAsync(bytes);
            login.Response.Close();
        });
        var model = new LoginViewModel { ServerAddress = $"http://127.0.0.1:{port}", LoginId = "test" };
        var view = new LoginView { DataContext = model };
        var size = new Size(1000, 600);
        view.Measure(size); view.Arrange(new Rect(size)); view.UpdateLayout();
        var toggle = (CheckBox)view.FindName("ConveyorTrialToggle");
        toggle.SetCurrentValue(CheckBox.IsCheckedProperty, selectedTrial);
        var loggedIn = false;
        model.LoggedIn += (_, _) => loggedIn = true;
        ((PasswordBox)view.FindName("PasswordInput")).Password = "test";
        Descendants<Button>(view).Single(button => Equals(button.Content, "로그인")).RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
        await Until(() => !model.CanSubmit);
        await Until(() => model.CanSubmit);
        await server.WaitAsync(TimeSpan.FromSeconds(5));
        Check(toggle.Visibility == Visibility.Visible && model.ConveyorTrial == selectedTrial && loggedIn == accepted,
            $"screen login mode check: server trial={serverTrial}, selected trial={selectedTrial}, result={loggedIn}");
    }

    private sealed class ReviewActionWire : HttpMessageHandler
    {
        public readonly MockServer Base = new();
        private readonly HttpMessageInvoker fallback;
        public bool RejectAccept;
        public ReviewActionWire() => fallback = new(Base);
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct) =>
            RejectAccept && request.RequestUri!.AbsolutePath.EndsWith("/accept")
                ? Task.FromResult(new HttpResponseMessage(HttpStatusCode.ServiceUnavailable)
                    { Content = new StringContent("{\"message\":\"수락 거부 테스트\"}", Encoding.UTF8, "application/json") })
                : fallback.SendAsync(request, ct);
    }
}
