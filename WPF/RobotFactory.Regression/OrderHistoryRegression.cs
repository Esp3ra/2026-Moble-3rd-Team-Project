using System.Net;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using RobotFactory.Admin.Services;
using RobotFactory.Admin.ViewModels;

static partial class Program
{
    private static async Task RunOrderHistory()
    {
        await CheckOrderPaging();
        await CheckSelectionDuringHistoryRead();
        using var wire = new OrderHistoryWire();
        using var http = new HttpClient(wire);
        var view = new DashboardViewModel(new FactoryApiClient(http))
        {
            AdminToken = "test-only", OrderState = "전체",
            CameraTabVisible = false
        };
        try
        {
            await view.StartAsync();
            Check(view.Orders.Count == 4 && view.OrderCount == "불러온 주문 4건 · 표시 4건",
                "the order counter describes the loaded orders");
            view.OrderState = "QUEUED";
            Check(view.Orders.Select(order => order.ApprovalSeq).SequenceEqual(new long?[] { 2, 8 }),
                "the production queue is sorted by acceptance sequence");
            Check(view.SelectedOrder is null, "a filter that hides the prior order does not switch the action target");
            view.OrderSearch = "BETA";
            Check(view.Orders.Single().Company == "Beta" && view.OrderCount.EndsWith("표시 1건"),
                "case-insensitive company search applies inside the chosen status");
            var beta = view.Orders.Single();
            view.SelectedOrder = beta;
            Check(view.CanCancel, "a visible queued order is cancellable before dispatch");
            view.OrderSearch = OrderHistoryWire.Key(3);
            Check(view.Orders.Single().Company == "Gamma", "order UUID search uses the loaded orders");
            view.SelectedOrder = beta;
            Check(view.SelectedOrder is null && !view.CanCancel, "a stale selection cannot restore a hidden order");
            await view.CancelAsync(beta.OrderId);
            view.SelectedOrder = view.Orders.Single();
            await view.CancelAsync(beta.OrderId);
            Check(view.CanCancel && wire.Inner.Posts == 0 && !wire.GammaCancelled, "a confirmation cannot cancel a different visible order");
            await view.CancelAsync(OrderHistoryWire.Key(3));
            Check(wire.GammaCancelled && view.SelectedOrder is null && view.Orders.Count == 0,
                "confirming the current order saves the cancellation and removes it from the queue");
            view.OrderSearch = "";
            view.OrderState = "전체";
            view.SelectedOrder = view.Orders.Single(order => order.OrderId == wire.ActiveOrder);
            await view.RefreshAsync();

            Check(view.History.Count == 50 && view.CanLoadMoreHistory, "selected order loads its latest 50 events and cursor");
            wire.RejectNextPage = HttpStatusCode.ServiceUnavailable;
            await view.LoadMoreHistoryAsync();
            Check(view.History.Count == 50 && view.CanLoadMoreHistory && view.HistoryStatus.Contains("이전 이력 조회 실패"),
                "a failed next page retains displayed events and allows the same cursor to be retried");
            await view.LoadMoreHistoryAsync();
            Check(view.History.Count == 60 && !view.CanLoadMoreHistory &&
                view.History.Select(row => row.RecordId).Distinct().Count() == 60,
                "overlapping pages are merged once by record ID and mark the end");
            wire.EventCount = 61;
            await view.RefreshAsync();
            await view.RefreshAsync();
            Check(view.History.Count == 61 && view.History[0].RecordId == OrderHistoryWire.Key(161) &&
                view.History[^1].RecordId == OrderHistoryWire.Key(101), "a fresh page retains already loaded older events");
            wire.EventCount = 114;
            await view.RefreshAsync();
            await view.RefreshAsync();
            Check(view.History.Select(row => row.RecordId).SequenceEqual(
                Enumerable.Range(101, 114).Reverse().Select(OrderHistoryWire.Key)),
                "a burst larger than one page is bridged without omissions or duplicate events");

            string[] inspectionErrors = ["INSPECTION_PART_MISSING", "INSPECTION_MISMATCH", "INSPECTION_INDETERMINATE"];
            view.HistoryFilter = "오류";
            Check(view.History.Select(row => row.Kind).ToHashSet().SetEquals(inspectionErrors.Append("RECOVERY_REQUIRED")),
                "the error filter includes all three server inspection errors and excludes INSPECTION_PASS");
            Check(view.History.Where(row => inspectionErrors.Contains(row.Kind)).All(row => row.Error is null),
                "server inspection errors are included even without an error payload");
            var commandEvent = view.History.Single(row => row.Kind == "RECOVERY_REQUIRED");
            view.SelectedHistory = commandEvent;
            foreach (var expected in new[] { "장비 결과 대조 필요", "RECONCILE_REQUIRED", "장비 증거 불일치", "LINE", "TO_ASSEMBLY", "실물과 대조하세요." })
                Check(view.SelectedHistoryDetails.Contains(expected), "optional recovery details are deserialized and displayed");
            Check(view.SelectedHistoryIds.Contains(wire.CommandId) && view.SelectedHistoryIds.Contains(wire.ActiveCycle),
                "history IDs include the selected command and cycle");
            view.HistoryFilter = "QR";
            Check(view.History.Single().Kind == "QR_BOUND", "QR history filter");
            view.SelectedHistory = view.History.Single();
            Check(!view.SelectedHistoryDetails.Contains("오류 코드") && !view.SelectedHistoryDetails.Contains("작업자 안내"),
                "absent optional detail remains absent");
            view.HistoryFilter = "검사";
            Check(view.History.Select(row => row.Kind).ToHashSet().SetEquals(inspectionErrors.Append("INSPECTION_PASS")),
                "the inspection filter includes both passing and non-passing outcomes");
            view.HistoryFilter = "AGV";
            Check(view.History.Single().Kind == "AGV_PICKUP", "AGV history filter");
            view.HistoryFilter = "전체";

            await CheckReconciliation(view, wire, commandEvent);

            // Restart at the first page, then hold a page from A while selecting B and A again.
            view.SelectedOrder = view.Orders.Single(order => order.OrderId == wire.OldOrder);
            wire.Inner.State = "RUNNING";
            wire.Inner.Stage = "INSPECTING";
            await view.RefreshAsync();
            Check(view.Inspection?.CycleId == wire.OldCycle && !view.Alert.Contains("검사 결과 확인 필요") &&
                !view.Summary.Contains("검사 결과 확인 필요"), "historical inspection cannot change the live warning or process summary");
            wire.Inner.State = "RECOVERY_REQUIRED";
            await view.RefreshAsync();
            Check(view.CycleInfo.Contains(wire.ActiveCycle) && view.SelectedOrder?.CycleId == wire.OldCycle &&
                view.History.Single().CycleId == wire.OldCycle, "historical order and live plant are shown as separate cycles");
            view.SelectedHistory = view.History.Single();
            view.ReconcileCommandId = wire.OldCommandId;
            view.ReconcileReason = "과거 장비 확인";
            Check(!view.CanReconcile, "the previous cycle cannot be posted as the current recovery target");

            view.SelectedOrder = view.Orders.Single(order => order.OrderId == wire.ActiveOrder);
            await view.RefreshAsync();
            wire.DelayNextPage();
            var latePage = view.LoadMoreHistoryAsync();
            Check(wire.NextPageStarted && !latePage.IsCompleted, "next page can be held in flight");
            view.SelectedOrder = view.Orders.Single(order => order.OrderId == wire.OldOrder);
            await view.RefreshAsync();
            Check(view.History.Single().OrderId == wire.OldOrder && view.ReconcileCommandId == "" &&
                view.ReconcileObservation == "UNRESOLVED" && view.ReconcileReason == "",
                "switching orders clears the previous command, inputs and paging state");
            view.SelectedOrder = view.Orders.Single(order => order.OrderId == wire.ActiveOrder);
            await view.RefreshAsync();
            wire.ReleaseNextPage();
            await latePage;
            Check(view.History.Count == 50 && view.CanLoadMoreHistory && view.History.All(row => row.OrderId == wire.ActiveOrder),
                "a delayed response for an earlier visit cannot change the current order's paging state");
        }
        finally
        {
            wire.ReleaseNextPage();
            view.Stop();
        }
    }

    private static async Task CheckSelectionDuringHistoryRead()
    {
        using var wire = new OrderHistoryWire();
        using var http = new HttpClient(wire);
        var view = new DashboardViewModel(new FactoryApiClient(http))
            { AdminToken = "test-only", OrderState = "전체", CameraTabVisible = false };
        try
        {
            wire.HoldLatestPage = true;
            var initialRefresh = view.StartAsync();
            Check(wire.LatestPageToken is not null && !initialRefresh.IsCompleted, "the first history read is in flight");
            view.SelectedOrder = view.Orders.Single(order => order.OrderId == wire.OldOrder);
            Check(wire.LatestPageToken is { IsCancellationRequested: true }, "changing selection cancels the obsolete latest read");
            await initialRefresh.WaitAsync(TimeSpan.FromSeconds(2));
            await view.RefreshAsync();
            Check(view.History.Single().OrderId == wire.OldOrder && !view.HistoryStatus.Contains("실패") &&
                !view.ConnectionStatus.Contains("실패"), "the old request does not block or report an error for the new order");
        }
        finally { view.Stop(); }
    }

    private static async Task CheckOrderPaging()
    {
        using var wire = new OrderHistoryWire { TotalOrders = 1001 };
        using var http = new HttpClient(wire);
        var view = new DashboardViewModel(new FactoryApiClient(http)) { AdminToken = "test-only", OrderState = "전체", CameraTabVisible = false };
        try
        {
            await view.StartAsync();
            view.OrderSearch = "paged order";
            Check(view.Orders.Count == 50 && view.OrderPagingStatus == "추가 주문 있음", "order page signals more results");
            for (var page = 2; page <= 20; page++) await view.LoadMoreAsync();
            Check(view.Orders.Count == 1000 && !view.CanLoadMore && view.OrderPagingStatus.Contains("조회 상한"),
                "the order page cap reports loaded rows and leaves the server total unknown");
            var pending = view.SelectedOrder!;
            Check(view.CanAccept, "a visible pending order can be accepted");
            view.OrderState = "QUEUED";
            view.SelectedOrder = pending;
            await view.AcceptAsync();
            await view.CancelAsync();
            Check(view.SelectedOrder is null && !view.CanAccept && !view.CanCancel && wire.Inner.Posts == 0,
                "hiding the selected pending order disarms both writes");
            view.OrderState = "전체";
            Check(view.SelectedOrder is null, "returning to all statuses does not silently reselect the order");
            view.OrderSearch = OrderHistoryWire.Key(3001);
            Check(view.Orders.Count == 0 && view.OrderCount == "불러온 주문 1000건 · 표시 0건",
                "search cannot claim a match beyond the loaded pages");
        }
        finally { view.Stop(); }
    }

    private static async Task CheckReconciliation(DashboardViewModel view, OrderHistoryWire wire, HistoryV1 commandEvent)
    {
        view.SelectedHistory = commandEvent;
        Check(view.ReconcileCommandId == wire.CommandId && view.ReconcileTarget.Contains(wire.ActiveOrder) &&
            view.ReconcileTarget.Contains(wire.ActiveCycle), "the form identifies the selected order, cycle and command");
        await view.ReconcileAsync();
        view.ReconcileReason = "센서와 실물 상태를 대조했습니다.";
        view.ReconcileCommandId = "not-a-uuid";
        await view.ReconcileAsync();
        view.ReconcileCommandId = wire.OldCommandId;
        await view.ReconcileAsync();
        Check(wire.ReconcilePosts.Count == 0, "empty reason, malformed UUID and another command cannot be posted");

        view.ReconcileObservation = "COMPLETED";
        view.SelectedHistory = view.History.First(row => row.CommandId is null);
        Check(view.ReconcileCommandId == "" && view.ReconcileReason == "" && view.ReconcileObservation == "UNRESOLVED",
            "a commandless selection clears all draft inputs");

        view.SelectedHistory = commandEvent;
        view.ReconcileObservation = "NOT_EXECUTED";
        view.ReconcileReason = "실물과 장비를 대조했습니다.";
        wire.DropReply = true;
        var attempt = view.ReconcileAsync();
        await Until(() => wire.ReconcilePosts.Count == 1);
        Check(!view.CanEditReconcile && !view.CanReconcile, "an in-flight request locks the form and submission");
        view.SelectedOrder = view.Orders.Single(order => order.OrderId == wire.OldOrder);
        view.ReconcileCommandId = wire.OldCommandId;
        view.ReconcileReason = "변경된 입력";
        wire.ReleaseReconcileReply();
        await attempt;
        Check(wire.ReconcilePosts.Count == 1 && view.ReconcileStatus.Contains("기록 여부 미확인") &&
            view.ReconcileTarget.Contains(wire.CommandId) && !view.ReconcileTarget.Contains(wire.OldCommandId),
            "lost response keeps the original submitted target visible after selection changes");
        wire.Inner.State = "PAUSING";
        await view.RefreshAsync();
        Check(wire.ReconcilePosts.Count == 1, "polling does not resubmit the write");
        wire.RequiresReview = true;
        wire.DropReply = false;
        await view.ReconcileAsync();
        Check(wire.ReconcilePosts.Count == 2 && wire.ReconcilePosts[0] == wire.ReconcilePosts[1] &&
            view.ReconcileStatus.Contains("추가 대조 필요"), "explicit retry sends the identical immutable request and shows the review result");

        wire.Inner.State = "RECOVERY_REQUIRED";
        view.SelectedOrder = view.Orders.Single(order => order.OrderId == wire.ActiveOrder);
        await view.RefreshAsync();
        // The command is in a past page after the burst.
        while (!view.History.Any(row => row.CommandId == wire.CommandId) && view.CanLoadMoreHistory)
            await view.LoadMoreHistoryAsync();
        view.SelectedHistory = view.History.Single(row => row.CommandId == wire.CommandId);
        view.ReconcileObservation = "COMPLETED";
        view.ReconcileReason = "장비의 완료 증거와 대조했습니다.";
        wire.RequiresReview = false;
        await view.ReconcileAsync();
        Check(wire.ReconcilePosts.Count == 3 && wire.ReconcilePosts[1] != wire.ReconcilePosts[2] &&
            view.ReconcileStatus.Contains("전체 장비 정지 응답 대기"), "false review result shows the need to await stop evidence");
    }
}

sealed class OrderHistoryWire : HttpMessageHandler
{
    public string ActiveOrder { get; } = Key(1);
    public string ActiveCycle { get; } = Key(10);
    public string OldOrder { get; } = Key(4);
    public string OldCycle { get; } = Key(11);
    public string CommandId { get; } = Key(21);
    public string OldCommandId { get; } = Key(22);
    public MockServer Inner { get; }
    public int EventCount { get; set; } = 60;
    public int TotalOrders { get; init; }
    public HttpStatusCode? RejectNextPage { get; set; }
    public bool DropReply { get; set; }
    public bool RequiresReview { get; set; }
    public List<string> ReconcilePosts { get; } = [];
    public bool NextPageStarted { get; private set; }
    public bool HoldLatestPage { get; set; }
    public CancellationToken? LatestPageToken { get; private set; }
    public bool GammaCancelled { get; private set; }

    private readonly HttpMessageInvoker fallback;
    private TaskCompletionSource? nextPage;
    private TaskCompletionSource? reconcileReply;
    private static readonly DateTimeOffset Recorded = DateTimeOffset.Parse("2026-11-23T00:00:00Z");

    public OrderHistoryWire()
    {
        Inner = new MockServer { State = "RECOVERY_REQUIRED", Stage = "TO_ASSEMBLY", CycleId = ActiveCycle };
        fallback = new HttpMessageInvoker(Inner);
    }

    public static string Key(int value) => $"00000000-0000-4000-8000-{value:000000000000}";
    public void DelayNextPage() => nextPage = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
    public void ReleaseNextPage() => nextPage?.TrySetResult();
    public void ReleaseReconcileReply() => reconcileReply?.TrySetResult();

    private AdminOrderV1 Order(string orderId, string company, string state, long? approval, string? cycle = null) =>
        new(orderId, new BuildSpec("H1", "L1", "R1"), company, "test", "test", 3, null, state, approval, cycle, null, Recorded, Recorded);

    private HistoryV1 Event(int sequence) => sequence switch
    {
        60 => new(Key(160), ActiveOrder, ActiveCycle, CommandId, null, Recorded.AddSeconds(60),
            "TO_ASSEMBLY", "RECOVERY_REQUIRED", "장비 결과 대조 필요", DeviceId: "LINE", LastNormalStage: "TO_ASSEMBLY", OperatorAction: "실물과 대조하세요."),
        59 => new(Key(159), ActiveOrder, ActiveCycle, null, null, Recorded.AddSeconds(59), "WAIT_FEED_QR", "QR_BOUND", "QR 저장"),
        58 => new(Key(158), ActiveOrder, ActiveCycle, null, Key(80), Recorded.AddSeconds(58), "INSPECTING", "INSPECTION_PASS", "검사 합격"),
        57 => new(Key(157), ActiveOrder, ActiveCycle, null, null, Recorded.AddSeconds(57), "PICKING_UP", "AGV_PICKUP", "AGV 인수"),
        56 => new(Key(156), ActiveOrder, ActiveCycle, null, Key(82), Recorded.AddSeconds(56), "INSPECTING", "INSPECTION_PART_MISSING", "부품 누락"),
        55 => new(Key(155), ActiveOrder, ActiveCycle, null, Key(83), Recorded.AddSeconds(55), "INSPECTING", "INSPECTION_MISMATCH", "부품 불일치"),
        54 => new(Key(154), ActiveOrder, ActiveCycle, null, Key(84), Recorded.AddSeconds(54), "INSPECTING", "INSPECTION_INDETERMINATE", "판정 보류"),
        _ => new(Key(100 + sequence), ActiveOrder, ActiveCycle, null, null, Recorded.AddSeconds(sequence), "ASSEMBLING", "PROGRESS", "진행")
    };

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
    {
        var path = request.RequestUri!.AbsolutePath;
        if (path == "/api/v1/orders" && TotalOrders > 0)
        {
            var offset = request.RequestUri.Query == "?limit=50" ? 0 : int.Parse(request.RequestUri.Query["?limit=50&cursor=".Length..]);
            var rows = Enumerable.Range(offset + 1, Math.Min(50, TotalOrders - offset))
                .Select(index => Order(Key(2000 + index), "Paged Order", "PENDING", null)).ToList();
            return Json(new OrderPageV1(rows, offset + 50 < TotalOrders ? (offset + 50).ToString() : null));
        }
        if (path == "/api/v1/orders")
            return Json(new OrderPageV1([
                Order(ActiveOrder, "Alpha", "IN_PROGRESS", 1, ActiveCycle),
                Order(Key(2), "Beta", "QUEUED", 8),
                Order(Key(3), "Gamma", GammaCancelled ? "CANCELLED" : "QUEUED", 2),
                Order(OldOrder, "Old", "COMPLETED", null, OldCycle)
            ], null));
        if (path == $"/api/v1/orders/{Key(3)}/cancel" && request.Method == HttpMethod.Post)
        {
            GammaCancelled = true;
            return Json(Order(Key(3), "Gamma", "CANCELLED", 2));
        }
        if (path == $"/api/v1/orders/{OldOrder}/history")
            return Json(new HistoryPageV1([
                new(Key(16), OldOrder, OldCycle, OldCommandId, Key(81), Recorded, "TO_ASSEMBLY", "RECOVERY_REQUIRED", "과거 이력")
            ], null));
        if (path == $"/api/v1/orders/{ActiveOrder}/history")
        {
            var query = request.RequestUri.Query;
            var rows = Enumerable.Range(1, EventCount).Reverse().Select(Event).ToArray();
            var start = 0;
            if (query.StartsWith("?limit=50&cursor="))
            {
                if (RejectNextPage is { } rejection)
                {
                    RejectNextPage = null;
                    return Json(new { message = "mock page failure" }, rejection);
                }
                if (nextPage is { } wait && !NextPageStarted)
                {
                    NextPageStarted = true;
                    await wait.Task.WaitAsync(ct);
                }
                var cursor = Uri.UnescapeDataString(query["?limit=50&cursor=".Length..]);
                start = Array.FindIndex(rows, row => cursor == Cursor(row));
                if (start < 0) return Json(new { message = "mock invalid cursor" }, HttpStatusCode.BadRequest);
                // Include the previous page's final record in this response as well.
            }
            else if (query != "?limit=50") throw new InvalidOperationException($"Unexpected history query {query}");
            else if (HoldLatestPage)
            {
                HoldLatestPage = false;
                LatestPageToken = ct;
                await Task.Delay(Timeout.InfiniteTimeSpan, ct);
            }
            var page = rows.Skip(start).Take(50).ToList();
            var next = rows.Length > start + 50 ? Cursor(rows[start + 49]) : null;
            return Json(new
            {
                events = page.Select(row => new
                {
                    row.RecordId, row.OrderId, row.CycleId, row.CommandId, row.InspectionId,
                    row.RecordedAt, row.Stage, row.Kind, row.Message, row.DeviceId, row.LastNormalStage, row.OperatorAction,
                    error = row.Kind == "RECOVERY_REQUIRED" ? new
                    {
                        code = "RECONCILE_REQUIRED", message = "장비 증거 불일치", retry = "OPERATOR", trace_id = Key(90)
                    } : null
                }),
                next_cursor = next
            });
        }
        if (path == $"/api/v1/inspections/{Key(80)}")
            return Json(new InspectionV1(ActiveOrder, Key(80), ActiveCycle, "PALLET-01", "PASS", [], 3, Recorded, null, null));
        if (path == $"/api/v1/inspections/{Key(81)}")
            return Json(new InspectionV1(OldOrder, Key(81), OldCycle, "PALLET-02", "FAIL", ["과거 검사"], null, Recorded, null, null));
        if (path == $"/api/v1/commands/{CommandId}/reconcile" && request.Method == HttpMethod.Post)
        {
            var body = await request.Content!.ReadAsStringAsync(ct);
            ReconcilePosts.Add(body);
            if (DropReply)
            {
                reconcileReply = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
                await reconcileReply.Task.WaitAsync(ct);
                throw new HttpRequestException("Mock lost response after POST");
            }
            using var parsed = JsonDocument.Parse(body);
            return Json(new
            {
                command_id = CommandId,
                resolution = parsed.RootElement.GetProperty("observation").GetString(),
                requires_review = RequiresReview,
                recorded_at = Recorded
            });
        }
        if (path.EndsWith("/reconcile")) throw new InvalidOperationException($"Unexpected reconcile target {path}");
        return await fallback.SendAsync(request, ct);
    }

    private static string Cursor(HistoryV1 row) => $"page+/{row.RecordId}=";
    private static HttpResponseMessage Json(object data, HttpStatusCode status = HttpStatusCode.OK) =>
        new(status) { Content = new StringContent(JsonSerializer.Serialize(data, FactoryApiClient.Json), Encoding.UTF8, "application/json") };

    protected override void Dispose(bool disposing)
    {
        if (disposing) fallback.Dispose();
        base.Dispose(disposing);
    }
}
