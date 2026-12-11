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

static partial class Program
{
    static async Task RunInspectionManagement()
    {
        using var wire = new ManagementWire();
        using var http = new HttpClient(wire);
        var view = new DashboardViewModel(new FactoryApiClient(http))
        {
            AdminToken = "test-only", OrderState = "전체", IsSuperAdmin = true, SessionAccountId = "1", CameraTabVisible = false
        };
        view.SessionExpired += view.ClearSession;
        try
        {
            await view.StartAsync();
            Check(view.Inspection is { AttemptNumber: 2, Verdict: "PASS" } &&
                view.InspectionDetails.Contains(wire.First.ToString()) && view.InspectionDetails.Contains(wire.Rework.ToString()),
                "selected reinspection supplies its correlated metadata");
            Check(await view.InspectionImageAsync() is { Image.PixelWidth: 12 }, "reinspection JPEG");
            var screen = CreateManagementView(view);
            screen.Measure(new Size(1500, 950));
            screen.Arrange(new Rect(0, 0, 1500, 950));
            screen.UpdateLayout();
            await screen.Dispatcher.InvokeAsync(() => { }, System.Windows.Threading.DispatcherPriority.DataBind);
            var picker = (ListBox)screen.FindName("InspectionPicker");
            var details = (TextBlock)screen.FindName("InspectionEvidenceDetails");
            var evidence = (Expander)screen.FindName("InspectionEvidence");
            Check(!evidence.IsExpanded, "inspection identifiers start collapsed");
            evidence.IsExpanded = true;
            var photoButton = (Button)screen.FindName("OpenInspectionPhoto");
            Check(Equals(picker.SelectedItem, view.SelectedInspectionChoice) && picker.Items.Count == 2 && view.InspectionChoices[0] is { AttemptNumber: 2, VerdictLabel: "합격" } &&
                view.InspectionChoices[1] is { AttemptNumber: 1, VerdictLabel: "부품 누락" } &&
                picker.Visibility == Visibility.Visible && picker.ActualHeight > 0 && details.Text.Contains(wire.Rework.ToString()) && photoButton.IsEnabled, $"inspection screen binds selection, details and photo action: {picker.SelectedItem}, {picker.Items.Count}, {details.Text}, {photoButton.IsEnabled}");
            var earlier = view.InspectionChoices.Single(item => item.Target.InspectionId == wire.First);
            picker.SelectedItem = earlier;
            await Until(() => view.Inspection?.InspectionId == wire.First.ToString());
            Check(view.Inspection is { AttemptNumber: 1, Verdict: "PART_MISSING" } &&
                view.Inspection.Reasons.Contains("PART_MISSING") &&
                await view.InspectionImageAsync() is { Image.PixelWidth: 8 }, "first inspection has its own verdict and JPEG");
            await view.RefreshAsync();
            await view.RefreshAsync();
            Check(view.SelectedInspectionChoice?.Target == earlier.Target && Equals(picker.SelectedItem, view.SelectedInspectionChoice) &&
                details.Text.Contains(wire.First.ToString()), "polling preserves the earlier inspection in the actual picker");

            var delayed = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            wire.HoldFirstPhoto = delayed;
            var pending = view.InspectionImageAsync();
            await Until(() => wire.PhotoWaiting);
            var later = view.InspectionChoices.Single(item => item.Target.InspectionId == wire.Second);
            view.SelectedInspectionChoice = later;
            await Until(() => view.Inspection?.InspectionId == wire.Second.ToString());
            Check(await view.InspectionImageAsync() is { Image.PixelWidth: 12 },
                "the new inspection can download while the previous inspection's photo is in flight");
            delayed.SetResult();
            Check(await pending is null && view.InspectionPhotoStatus == "보관 사진 있음", "late JPEG never replaces the current selection");

            wire.PhotoResponse = HttpStatusCode.ServiceUnavailable;
            Check(await view.InspectionImageAsync() is null && view.InspectionPhotoStatus == "보관 사진 조회 실패",
                "service failure is distinct from missing evidence");
            wire.PhotoResponse = HttpStatusCode.NotFound;
            Check(await view.InspectionImageAsync() is null && view.InspectionPhotoStatus.Contains("찾을 수 없습니다"),
                "404 alone is missing evidence");
            wire.PhotoResponse = HttpStatusCode.OK;
            wire.BadJpeg = true;
            Check(await view.InspectionImageAsync() is null && view.InspectionPhotoStatus.Contains("JPEG"), "invalid JPEG is handled");
            wire.BadJpeg = false;

            view.SelectedInspectionChoice = earlier;
            await Until(() => view.Inspection?.InspectionId == wire.First.ToString());
            var deletion = view.GetInspectionDeletionTarget()!;
            view.SelectedInspectionChoice = later;
            await Until(() => view.Inspection?.InspectionId == wire.Second.ToString());
            await view.DeleteImageAsync(deletion);
            Check(wire.DeletedArchive == wire.FirstArchive && view.Inspection?.ArchiveId == wire.SecondArchive.ToString(),
                "confirmation snapshots the original deletion and leaves the current photo alone");
            view.SelectedInspectionChoice = earlier;
            await Until(() => view.Inspection?.InspectionId == wire.First.ToString());
            Check(view.InspectionPhotoStatus == "보관 사진 삭제됨" && !view.CanDeleteImage, "deleted metadata");
            wire.RejectSecondIdentity = true;
            view.SelectedInspectionChoice = later;
            await Until(() => view.InspectionStatus.Contains("일치하지 않습니다"));
            Check(view.Inspection is null && !view.CanViewImage, "invalid inspection identity cannot surface photo or verdict");
            wire.RejectSecondIdentity = false;
            wire.SecondHasNoImage = true;
            view.SelectedInspectionChoice = earlier;
            view.SelectedInspectionChoice = later;
            await Until(() => view.Inspection?.InspectionId == wire.Second.ToString());
            Check(view.InspectionPhotoStatus == "보관 사진 없음" && Equals(photoButton.ToolTip, "보관 사진 없음") &&
                !photoButton.IsEnabled, "inspection without any photo is reflected in the actual screen");

            Check(view.PalletRows.Single(row => row.Pallet.PalletId == "P-1").StateLabel == "작업자 회수 대기" &&
                view.PalletRows.Single(row => row.Pallet.PalletId == "P-2").StateLabel.Contains("NEW_STAGE") &&
                view.PalletRows.Single(row => row.Pallet.PalletId == "P-2").OrderId == wire.Order.ToString(),
                "pallet state preserves manual return, unknown server code and matching cycle/order");
            var palletList = (ListBox)screen.FindName("PalletList");
            Check(palletList.Items.Count == 2 && palletList.Items[0] is PalletDisplay { StateLabel: "작업자 회수 대기" },
                "dashboard pallet list receives the display records");
            Check(view.Stock.Single().UnitsLabel.Contains("재고 없음"), "zero quantity shown");
            view.AddedUnits = "0";
            Check(view.GetRestockEntry() is null && wire.RestockPosts.Count == 0, "invalid restock never posts");
            view.AddedUnits = "3";
            var restock = view.GetRestockEntry()!;
            view.StockKey = "ARM_2";
            await view.RestockAsync(restock);
            Check(view.Stock.Single().AvailableUnits == 0, "lost restock response does not optimistically update");
            await view.RestockAsync(restock);
            Check(wire.RestockPosts.Count == 2 && wire.RestockPosts.Distinct().Count() == 1 && wire.Units == 3 &&
                view.ActionStatus.Contains("3개 입고 확인"), "restock uses confirmed payload and same request ID on retry");

            // Account management UI was removed; the existing API/model contract remains protected.
            Check(screen.FindName("AccountList") is null && screen.FindName("MoreAccounts") is null,
                "operator management no longer exposes account controls");
            Check(view.Accounts.Count == 100 && view.CanLoadMoreAccounts, "account model retains first-page paging contract");
            await view.LoadMoreAccountsAsync();
            Check(view.Accounts.Count == 103 && view.Accounts.Select(account => account.AccountId).Distinct().Count() == 103 &&
                !view.CanLoadMoreAccounts, "second page with duplicate account");

            view.NewLoginId = new string('x', 129);
            view.NewDisplayName = "검증";
            Check(!await view.CreateAccountAsync("test-only") && wire.AccountPosts.Count == 0, "account input length enforced");
            view.NewLoginId = "ab";
            view.NewDisplayName = "c";
            Check(!await view.CreateAccountAsync("test-only"), "first account result lost");
            view.NewLoginId = "a";
            view.NewDisplayName = "bc";
            Check(await view.CreateAccountAsync("test-only"), "different fields previously shared a concatenated key");
            view.NewLoginId = "ab";
            view.NewDisplayName = " c ";
            Check(await view.CreateAccountAsync("test-only") && wire.AccountPosts is [var first, var other, var retry] &&
                first == retry && first != other, "account request key handles collision and normalized replay");

            view.NewLoginId = "draft-user";
            view.NewDisplayName = "초안 이름";
            view.SelectedAccount = view.Accounts.First(account => account.AccountId == "1");
            view.RoleToSet = "ADMIN";
            var role = view.GetRoleChangeTarget()!;
            view.SelectedAccount = view.Accounts.First(account => account.AccountId == "2");
            await view.ChangeRoleAsync(role);
            Check(wire.RoleAccount == "1" && view.AdminToken.Length == 0 && !view.IsSuperAdmin &&
                !view.CanOpenManagement && view.Accounts.Count == 0 && view.NewLoginId == "" && view.NewDisplayName == "",
                "role change uses confirmed account and clears the revoked own session and drafts");
        }
        finally { view.Stop(); }

        var admin = new DashboardViewModel(new FactoryApiClient(http)) { AdminToken = "ordinary", CameraTabVisible = false };
        try
        {
            var readCount = wire.AccountGets;
            await admin.StartAsync();
            var adminScreen = CreateManagementView(admin);
            adminScreen.ShowManagementWindow();
            Check(!admin.CanOpenManagement && !admin.CanAdminister, "ordinary administrator cannot open management window or administer");
            await admin.DeleteImageAsync(new(new(wire.Order, wire.Cycle, wire.Second), wire.SecondArchive));
            await admin.RestockAsync(new("ARM_1", 4));
            await admin.ChangeRoleAsync(new("2", "대역 계정", "ADMIN", "SUPER_ADMIN"));
            Check(admin.Accounts.Count == 0 && wire.AccountGets == readCount && wire.RestockPosts.Count == 2 &&
                wire.DeletedArchive == wire.FirstArchive && wire.RoleAccount == "1" &&
                !await admin.CreateAccountAsync("test-only"), "ordinary administrator cannot use privileged actions");
        }
        finally { admin.Stop(); }
    }

    private static DashboardView CreateManagementView(DashboardViewModel model)
    {
        if (Application.Current is null) _ = new Application();
        var theme = new Uri("pack://application:,,,/RobotFactory.Admin;component/Resources/Theme.xaml");
        var resources = Application.Current!.Resources.MergedDictionaries;
        if (!resources.Any(dictionary => dictionary.Source == theme))
            resources.Add(new ResourceDictionary { Source = theme });
        return new DashboardView { DataContext = model };
    }

    private sealed class ManagementWire : HttpMessageHandler
    {
        private readonly HttpMessageInvoker fallback = new(new MockServer());
        private static readonly DateTimeOffset RecordedAt = new(2026, 11, 29, 1, 2, 3, TimeSpan.Zero);
        public readonly Guid Order = Guid.NewGuid(), Cycle = Guid.NewGuid(), First = Guid.NewGuid(), Second = Guid.NewGuid(),
            FirstArchive = Guid.NewGuid(), SecondArchive = Guid.NewGuid(), Rework = Guid.NewGuid();
        private readonly Guid firstRecord = Guid.NewGuid(), secondRecord = Guid.NewGuid();
        public readonly List<Guid> RestockPosts = [], AccountPosts = [];
        public int Units, AccountGets;
        public Guid? DeletedArchive;
        public string? RoleAccount;
        public bool PhotoWaiting, BadJpeg, RejectSecondIdentity, SecondHasNoImage, ReferenceOnlyHistory, HideFirstInspection, FailFirstInspection;
        public string OrderStatus = "COMPLETED";
        public string LatestVerdict = "PASS";
        public List<string> LatestReasons = [];
        public Guid? ActiveCycle;
        public HttpStatusCode PhotoResponse = HttpStatusCode.OK;
        public int PhotoReads;
        public TaskCompletionSource? HoldFirstPhoto;
        public TaskCompletionSource? HoldFirstMetadata;
        public bool TimeoutFirstMetadata, MetadataWaiting;

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        {
            var path = request.RequestUri!.AbsolutePath;
            if (path == "/api/v1/orders")
                return Json(new OrderPageV1([new(Order.ToString(), new("H1", "L1", "R1"), "대역", "", "", 3, null,
                    OrderStatus, 1, Cycle.ToString(), "P-2", RecordedAt, RecordedAt)], null));
            if (path == "/api/v1/plant" && ActiveCycle is { } active)
                return Json(new PlantV1("RUNNING", "INSPECTING", active.ToString(), [],
                    new() { ["cam1"] = false, ["cam2"] = false, ["cam3"] = false, ["cam4"] = false }, RecordedAt, null));
            if (path == $"/api/v1/orders/{Order}/history")
            {
                var events = new List<HistoryV1>
                {
                    new(secondRecord.ToString(), Order.ToString(), Cycle.ToString(), null, Second.ToString(),
                        RecordedAt.AddSeconds(1), "INSPECTING", "INSPECTION_" + LatestVerdict, "재검사 통과"),
                    new(firstRecord.ToString(), Order.ToString(), Cycle.ToString(), null, First.ToString(),
                        RecordedAt, "INSPECTING", "INSPECTION_PART_MISSING", "초회 부품 누락")
                };
                if (HideFirstInspection) events.RemoveAll(row => row.InspectionId == First.ToString());
                if (ReferenceOnlyHistory)
                    events.Insert(0, new(Guid.NewGuid().ToString(), Order.ToString(), Cycle.ToString(),
                        Rework.ToString(), First.ToString(), RecordedAt.AddSeconds(2), "INSPECTING", "REWORK_REQUESTED", "이전 검사를 참조하는 재작업 요청"));
                return Json(new HistoryPageV1(events, null));
            }
            if (path.StartsWith("/api/v1/inspections/"))
            {
                var id = Guid.Parse(path.Split('/')[4]);
                var first = id == First;
                var archive = first ? FirstArchive : SecondArchive;
                var noImage = !first && SecondHasNoImage;
                var hasArchive = !noImage && archive != DeletedArchive;
                if (!path.EndsWith("/image") && first && HoldFirstMetadata is { } metadata)
                {
                    MetadataWaiting = true;
                    await metadata.Task.WaitAsync(ct);
                }
                if (!path.EndsWith("/image") && first && TimeoutFirstMetadata)
                    throw new TaskCanceledException("older inspection timeout");
                if (!path.EndsWith("/image") && first && FailFirstInspection)
                    return new(HttpStatusCode.ServiceUnavailable);
                if (!path.EndsWith("/image"))
                    return Json(new InspectionV1(Order.ToString(), id.ToString(),
                        !first && RejectSecondIdentity ? Guid.NewGuid().ToString() : Cycle.ToString(), "P-2",
                        first ? "PART_MISSING" : LatestVerdict, first ? ["PART_MISSING"] : LatestReasons, first ? null : 3,
                        noImage ? null : RecordedAt, null, noImage ? null : $"frame-{id}",
                        hasArchive ? archive.ToString() : null, first ? 1 : 2,
                        first ? null : First.ToString(), first ? null : Rework.ToString()));
                PhotoReads++;
                var responseStatus = PhotoResponse;
                if (first && HoldFirstPhoto is { } gate)
                {
                    HoldFirstPhoto = null;
                    PhotoWaiting = true;
                    await gate.Task.WaitAsync(ct);
                }
                if (!hasArchive || responseStatus != HttpStatusCode.OK)
                    return Json(new { message = "대역 응답" }, hasArchive ? responseStatus : HttpStatusCode.NotFound);
                return new HttpResponseMessage(HttpStatusCode.OK)
                {
                    Content = new ByteArrayContent(BadJpeg ? [1, 2, 3] : Jpeg(first ? 8 : 12))
                    {
                        Headers = { ContentType = new("image/jpeg") }
                    }
                };
            }
            if (path.StartsWith("/api/v1/archive/"))
            {
                DeletedArchive = Guid.Parse(path.Split('/')[4]);
                using var body = await Body(request, ct);
                return Json(new { request_id = body.RootElement.GetProperty("request_id").GetGuid(),
                    record_id = DeletedArchive, deleted_at = RecordedAt });
            }
            if (path == "/api/v1/pallets")
                return Json(new PalletPageV1([new("P-1", null, "AWAIT_MANUAL_RETURN", RecordedAt),
                    new("P-2", Cycle.ToString(), "NEW_STAGE", RecordedAt)], null));
            if (path == "/api/v1/stock") return Json(new StockPageV1([new("ARM_1", Units)], null));
            if (path == "/api/v1/stock/restocks")
            {
                using var body = await Body(request, ct);
                var root = body.RootElement;
                Check(root.GetProperty("stock_key").GetString() == "ARM_1", "restock target survives edited form");
                var id = root.GetProperty("request_id").GetGuid();
                if (!RestockPosts.Contains(id)) Units += root.GetProperty("added_units").GetInt32();
                RestockPosts.Add(id);
                if (RestockPosts.Count == 1) throw new HttpRequestException("restock response lost");
                return Json(new StockV1("ARM_1", Units));
            }
            if (path == "/api/v1/accounts" && request.Method == HttpMethod.Get)
            {
                AccountGets++;
                var more = request.RequestUri.Query.Contains("cursor=");
                var rows = (more ? Enumerable.Range(100, 4) : Enumerable.Range(1, 100))
                    .Select(id => new AdminAccount(id.ToString(), id == 1 ? "SUPER_ADMIN" : "ADMIN", $"계정 {id}")).ToList();
                return Json(new AccountPageV1(rows, more ? null : "page-2"));
            }
            if (path == "/api/v1/accounts")
            {
                using var body = await Body(request, ct);
                AccountPosts.Add(body.RootElement.GetProperty("request_id").GetGuid());
                if (AccountPosts.Count == 1) throw new HttpRequestException("account response lost");
                return Json(new AdminAccount("200", "ADMIN", "대역 계정"), HttpStatusCode.Created);
            }
            if (path.StartsWith("/api/v1/accounts/") && request.Method == HttpMethod.Patch)
            {
                RoleAccount = path.Split('/')[4];
                return Json(new AdminAccount(RoleAccount, "ADMIN", "대역 계정"));
            }
            return await fallback.SendAsync(request, ct);
        }

        private static async Task<JsonDocument> Body(HttpRequestMessage request, CancellationToken ct) =>
            JsonDocument.Parse(await request.Content!.ReadAsStringAsync(ct));

        private static HttpResponseMessage Json<T>(T payload, HttpStatusCode status = HttpStatusCode.OK) =>
            new(status) { Content = new StringContent(JsonSerializer.Serialize(payload, FactoryApiClient.Json), Encoding.UTF8, "application/json") };

        private static byte[] Jpeg(int width)
        {
            var image = BitmapSource.Create(width, 4, 96, 96, PixelFormats.Bgr24, null, new byte[width * 4 * 3], width * 3);
            var encoder = new JpegBitmapEncoder();
            encoder.Frames.Add(BitmapFrame.Create(image));
            using var buffer = new MemoryStream();
            encoder.Save(buffer);
            return buffer.ToArray();
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing) fallback.Dispose();
            base.Dispose(disposing);
        }
    }
}
