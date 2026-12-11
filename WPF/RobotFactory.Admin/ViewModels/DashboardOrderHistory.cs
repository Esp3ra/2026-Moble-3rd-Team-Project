using System.IO;
using System.Net;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using RobotFactory.Admin.Services;

namespace RobotFactory.Admin.ViewModels;

public sealed partial class DashboardViewModel
{
    private const int MaxOrderPages = 20;
    private const string All = "전체";
    private IReadOnlyList<AdminOrderV1> loadedOrders = [];
    private bool publishingOrders, ordersLoaded;
    private string orderSearch = "";
    private string orderState = "PENDING";

    public IReadOnlyDictionary<string, string> OrderStates { get; } = new Dictionary<string, string>
    {
        [All] = "전체 상태",
        ["PENDING"] = "제작 수락 대기",
        ["QUEUED"] = "생산 대기 · 수락 순번순",
        ["IN_PROGRESS"] = "제작 중",
        ["COMPLETED"] = "정상 완료",
        ["ERROR_DELIVERED"] = "오류품 하역 완료",
        ["CANCELLED"] = "취소"
    };

    public string OrderSearch
    {
        get => orderSearch;
        set
        {
            value ??= "";
            if (orderSearch == value) return;
            orderSearch = value;
            PublishOrders();
            Notify();
        }
    }

    public string OrderState
    {
        get => orderState;
        set
        {
            value ??= All;
            if (orderState == value) return;
            orderState = value;
            PublishOrders();
            Notify();
        }
    }

    public string OrderCount => $"불러온 주문 {loadedOrders.Count}건 · 표시 {Orders.Count}건";
    public string OrderPagingStatus => nextCursor is null
        ? (loadedOrders.Count == 0 ? "" : "마지막 페이지")
        : pageCount >= MaxOrderPages ? $"조회 상한 · {MaxOrderPages}페이지" : "추가 주문 있음";

    private void PublishOrders(bool selectFirst = false, bool retainOrderDetails = false)
    {
        var query = orderSearch.Trim();
        var matching = loadedOrders.Where(order =>
            (orderState == All || order.FactoryStatus == orderState) &&
            (order.Company?.Contains(query, StringComparison.OrdinalIgnoreCase) == true ||
             order.OrderId.Contains(query, StringComparison.OrdinalIgnoreCase) ||
             order.ModelName.Contains(query, StringComparison.OrdinalIgnoreCase)));
        if (orderState == "QUEUED")
            matching = matching.OrderBy(order => order.ApprovalSeq ?? long.MaxValue);

        var selectedId = selected?.OrderId;
        var detailsId = OrderShownInDetails?.OrderId;
        publishingOrders = true;
        try { Replace(Orders, matching); }
        finally { publishingOrders = false; }

        var listSelection = Orders.FirstOrDefault(order => order.OrderId == selectedId) ??
            (selectFirst ? Orders.FirstOrDefault() : null);
        var details = listSelection;
        if (details is null && retainOrderDetails && detailsId is not null)
        {
            var latest = loadedOrders.FirstOrDefault(order => order.OrderId == detailsId);
            // Keep displaying the same accepted order as it progresses outside the list filter.
            if (latest is not null && latest.FactoryStatus != "CANCELLED" &&
                (selected is null || latest.FactoryStatus is "QUEUED" or "IN_PROGRESS"))
                details = latest;
        }
        SetSelectedOrder(listSelection, details);
    }

    private IReadOnlyList<HistoryV1> historyRows = [];
    private string? historyCursor;
    private bool historyCursorInvalid, historyLoaded;
    private CancellationTokenSource? historyRead;
    private string latestHistoryError = "", moreHistoryError = "";
    private string historyFilter = All;
    private bool publishingHistory;
    private HistoryV1? selectedHistory;

    public IReadOnlyList<string> HistoryFilters { get; } = [All, "오류", "QR", "검사", "AGV"];

    public string HistoryFilter
    {
        get => historyFilter;
        set
        {
            value ??= All;
            if (historyFilter == value) return;
            historyFilter = value;
            Notify();
            PublishHistory();
        }
    }

    public HistoryV1? SelectedHistory
    {
        get => selectedHistory;
        set
        {
            if (publishingHistory || (value is not null && !History.Contains(value))) return;
            var sameTarget = selectedHistory?.RecordId == value?.RecordId &&
                selectedHistory?.OrderId == value?.OrderId && selectedHistory?.CycleId == value?.CycleId &&
                selectedHistory?.CommandId == value?.CommandId;
            selectedHistory = value;
            if (!sameTarget) ResetReconcileDraft(value?.CommandId);
            Notify();
            Notify(nameof(SelectedHistoryDetails));
            Notify(nameof(SelectedHistoryIds));
            Notify(nameof(HasSelectedHistory));
            NotifyReconcile();
        }
    }

    public bool HasSelectedHistory => selectedHistory is not null;

    public string SelectedHistoryDetails => selectedHistory is null ? "" : string.Join("\n", new[]
    {
        Detail("메시지", selectedHistory.Message),
        Detail("오류 코드", selectedHistory.Error?.Code),
        Detail("오류 메시지", selectedHistory.Error?.Message == selectedHistory.Message ? null : selectedHistory.Error?.Message),
        Detail("장비", selectedHistory.DeviceId),
        Detail("단계", selectedHistory.Stage),
        Detail("마지막 정상 단계", selectedHistory.LastNormalStage),
        Detail("작업자 안내", selectedHistory.OperatorAction)
    }.OfType<string>());

    public string SelectedHistoryIds => selectedHistory is null ? "" : string.Join("\n", new[]
    {
        Detail("이력 ID", selectedHistory.RecordId),
        Detail("주문 ID", selectedHistory.OrderId),
        Detail("회차 ID", selectedHistory.CycleId),
        Detail("명령 ID", selectedHistory.CommandId),
        Detail("검사 ID", selectedHistory.InspectionId)
    }.OfType<string>());

    private static string? Detail(string label, string? value) =>
        string.IsNullOrWhiteSpace(value) ? null : $"{label} · {value}";

    public string HistoryStatus
    {
        get
        {
            if (selected is null) return "이력을 볼 주문을 선택하세요.";
            if (historyRead is not null) return "이력 조회 중…";
            if (latestHistoryError.Length > 0) return latestHistoryError;
            if (moreHistoryError.Length > 0) return moreHistoryError;
            if (!historyLoaded) return "이력 조회 대기";
            return $"불러온 이력 {historyRows.Count}건 · 표시 {History.Count}건";
        }
    }

    public bool CanLoadMoreHistory =>
        selected is not null && connected && historyRead is null && !historyCursorInvalid && historyCursor is not null;

    private void ResetOrderHistory()
    {
        var previousRead = historyRead;
        historyRead = null;
        previousRead?.Cancel();
        historyRows = [];
        historyCursor = null;
        historyLoaded = historyCursorInvalid = false;
        latestHistoryError = moreHistoryError = "";
        historyFilter = All;
        Notify(nameof(HistoryFilter));
        PublishHistory();
        ResetReconcileDraft(null);
    }

    private void ClearOrderHistorySession()
    {
        reconcileAttempt = null;
        reconcileStatus = "";
        loadedOrders = [];
        ordersLoaded = false;
        pageCount = 1;
        nextCursor = null;
        orderSearch = "";
        orderState = "PENDING";
        Notify(nameof(OrderSearch));
        Notify(nameof(OrderState));
        PublishOrders();
    }

    private void PublishHistory()
    {
        var selectedId = selectedHistory?.RecordId;
        publishingHistory = true;
        try { Replace(History, historyRows.Where(MatchesHistoryFilter)); }
        finally { publishingHistory = false; }
        SelectedHistory = History.FirstOrDefault(row => row.RecordId == selectedId);
        NotifyHistory();
    }

    private bool MatchesHistoryFilter(HistoryV1 row) => historyFilter switch
    {
        "오류" => row.Error is not null || row.Kind is "RECOVERY_REQUIRED" or "QR_UNREADABLE"
            or "INSPECTION_PART_MISSING" or "INSPECTION_MISMATCH" or "INSPECTION_INDETERMINATE"
            || row.Kind.Contains("FAIL", StringComparison.Ordinal) || row.Kind.Contains("REJECT", StringComparison.Ordinal)
            || row.Kind.Contains("UNKNOWN", StringComparison.Ordinal),
        "QR" => row.Kind.Contains("QR", StringComparison.Ordinal),
        "검사" => row.InspectionId is not null || row.Kind.Contains("INSPECTION", StringComparison.Ordinal),
        "AGV" => row.DeviceId == "AGV" || row.Kind.Contains("AGV", StringComparison.Ordinal)
            || row.Stage is "PICKING_UP" or "DELIVERING" or "UNLOADING" or "RETURNING",
        _ => true
    };

    private void NotifyHistory()
    {
        Notify(nameof(HistoryStatus));
        Notify(nameof(CanLoadMoreHistory));
    }

    private async Task<HistoryPageV1> ReadHistoryPageAsync(Uri server, string orderId, string? cursor, CancellationToken ct)
    {
        var path = $"orders/{orderId}/history?limit=50";
        if (cursor is not null) path += "&cursor=" + Uri.EscapeDataString(cursor);
        var page = await api.RequestAsync<HistoryPageV1>(server, AdminToken, path, null, ct);
        if (page.Events.Any(row => !string.Equals(row.OrderId, orderId, StringComparison.OrdinalIgnoreCase)))
            throw new JsonException("응답 이력의 주문 ID가 선택한 주문과 일치하지 않습니다.");
        if (page.NextCursor is not null && (page.NextCursor.Length == 0 || page.NextCursor == cursor))
            throw new JsonException("이력 페이지 커서가 갱신되지 않았습니다.");
        return page;
    }

    private void MergeHistory(IEnumerable<HistoryV1> rows)
    {
        historyRows = rows.DistinctBy(row => row.RecordId, StringComparer.OrdinalIgnoreCase)
            .OrderByDescending(row => row.RecordedAt).ThenByDescending(row => row.RecordId, StringComparer.Ordinal)
            .ToArray();
        PublishHistory();
        PublishInspectionChoices(historyRows);
    }

    private async Task<HistoryPageV1?> ReadLatestHistoryAsync(Uri server, string orderId, CancellationToken ct)
    {
        if (historyRead is not null) return null;
        using var read = CancellationTokenSource.CreateLinkedTokenSource(ct);
        historyRead = read;
        ct = read.Token;
        NotifyHistory();
        try
        {
            var firstPage = await ReadHistoryPageAsync(server, orderId, null, ct);
            ct.ThrowIfCancellationRequested();

            var repairingCursor = historyCursorInvalid;
            var knownIds = (repairingCursor ? historyRows.TakeLast(1) : historyRows)
                .Select(row => row.RecordId).ToHashSet(StringComparer.OrdinalIgnoreCase);
            var rows = new List<HistoryV1>(firstPage.Events);
            var freshCursor = firstPage.NextCursor;
            var seenCursors = new HashSet<string>(StringComparer.Ordinal);
            // Bridge a burst of new events before joining them to the previously loaded pages.
            while (knownIds.Count > 0 && freshCursor is not null && !rows.Any(row => knownIds.Contains(row.RecordId)))
            {
                if (!seenCursors.Add(freshCursor)) throw new JsonException("이력 페이지 커서가 반복됩니다.");
                var page = await ReadHistoryPageAsync(server, orderId, freshCursor, ct);
                ct.ThrowIfCancellationRequested();
                rows.AddRange(page.Events);
                freshCursor = page.NextCursor;
            }

            if (repairingCursor || historyRows.Count == 0 || freshCursor is null)
                historyCursor = freshCursor;
            latestHistoryError = "";
            if (repairingCursor) moreHistoryError = "";
            historyLoaded = true;
            historyCursorInvalid = false;
            MergeHistory(repairingCursor || freshCursor is null ? rows : rows.Concat(historyRows));
            return firstPage;
        }
        catch (Exception error) when (error is HttpRequestException or JsonException or IOException or OperationCanceledException)
        {
            if (ct.IsCancellationRequested) return null;
            latestHistoryError = "최신 이력 조회 실패 · " + error.Message;
            throw;
        }
        finally
        {
            FinishHistoryRead(read);
        }
    }

    public async Task LoadMoreHistoryAsync()
    {
        if (!CanLoadMoreHistory || historyCursor is not { } cursor ||
            selected is not { } order || polling is null) return;
        using var read = CancellationTokenSource.CreateLinkedTokenSource(polling.Token);
        historyRead = read;
        var ct = read.Token;
        NotifyHistory();
        try
        {
            var page = await ReadHistoryPageAsync(new Uri(ServerAddress), order.OrderId, cursor, ct);
            ct.ThrowIfCancellationRequested();
            moreHistoryError = "";
            historyCursor = page.NextCursor;
            MergeHistory(historyRows.Concat(page.Events));
            if (Inspection is null) await ReadChosenInspectionAsync();
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { }
        catch (HttpRequestException error) when (!ct.IsCancellationRequested && error.StatusCode == HttpStatusCode.Unauthorized)
        {
            SessionExpired?.Invoke();
        }
        catch (Exception error) when (error is HttpRequestException or JsonException or IOException or OperationCanceledException)
        {
            if (ct.IsCancellationRequested) return;
            historyCursorInvalid = error is HttpRequestException { StatusCode: HttpStatusCode.BadRequest };
            moreHistoryError = "이전 이력 조회 실패 · " + error.Message;
        }
        finally
        {
            FinishHistoryRead(read);
        }
    }

    private void FinishHistoryRead(CancellationTokenSource read)
    {
        if (historyRead != read) return;
        historyRead = null;
        NotifyHistory();
    }

    private sealed record ReconcileAttempt(
        Guid RequestId, Guid CommandId, string OrderId, string CycleId, string Observation, string Reason);
    private sealed record ReconcileReply(Guid? CommandId, string? Resolution, bool? RequiresReview, DateTimeOffset? RecordedAt);
    private ReconcileAttempt? reconcileAttempt;
    private string reconcileStatus = "";
    private string reconcileCommandId = "";
    private string reconcileObservation = "UNRESOLVED";
    private string reconcileReason = "";

    public IReadOnlyDictionary<string, string> Observations { get; } = new Dictionary<string, string>
    {
        ["UNRESOLVED"] = "미확인",
        ["COMPLETED"] = "동작 확인",
        ["NOT_EXECUTED"] = "미실행 확인"
    };

    public string ReconcileCommandId
    {
        get => reconcileCommandId;
        set { reconcileCommandId = value ?? ""; Notify(); NotifyReconcile(); }
    }

    public string ReconcileObservation
    {
        get => reconcileObservation;
        set { reconcileObservation = value ?? ""; Notify(); NotifyReconcile(); }
    }

    public string ReconcileReason
    {
        get => reconcileReason;
        set { reconcileReason = value ?? ""; Notify(); NotifyReconcile(); }
    }

    public bool CanEditReconcile => reconcileAttempt is null && !busy && HasReconcileTarget;
    public string ReconcileStatus => reconcileStatus;
    public string ReconcileButtonText => reconcileAttempt is null ? "현장 확인 기록" : "같은 요청으로 결과 확인";
    public string ReconcileTarget => reconcileAttempt is { } attempt
        ? $"요청 대상\n주문 {attempt.OrderId}\n회차 {attempt.CycleId}\n명령 {attempt.CommandId}\n요청 {attempt.RequestId}"
        : selectedHistory is { } row
            ? string.Join("\n", new[] { Detail("주문", row.OrderId), Detail("회차", row.CycleId), Detail("명령", row.CommandId) }.OfType<string>())
            : "이력에서 현장 확인할 명령을 선택하세요.";

    private bool HasReconcileTarget => selectedHistory is { CycleId: not null } row &&
        row.OrderId == selected?.OrderId && row.CycleId == selected.CycleId &&
        row.CycleId == Plant?.CycleId && History.Contains(row) && Guid.TryParseExact(row.CommandId, "D", out _);

    private bool HasMatchingCommand => Guid.TryParseExact(ReconcileCommandId.Trim(), "D", out var command) &&
        Guid.TryParseExact(selectedHistory?.CommandId, "D", out var selectedCommand) && command == selectedCommand;

    private bool HasValidReconcileInput => HasMatchingCommand && Observations.ContainsKey(ReconcileObservation) &&
        ReconcileReason.Trim().EnumerateRunes().Count() is >= 1 and <= 300;

    public string ReconcileHint => reconcileAttempt is not null ? "같은 명령·본문·요청 ID로 응답을 다시 확인합니다." :
        !HasReconcileTarget ? "현재 운전 회차에 속한 명령 이력을 선택하세요." :
        Plant?.State != "RECOVERY_REQUIRED" ? "공정이 현장 확인 필요 상태일 때 기록할 수 있습니다." :
        !HasMatchingCommand ? "선택한 이력의 명령 UUID를 입력하세요." :
        !HasValidReconcileInput ? "관측 결과를 선택하고 확인 근거를 1~300자로 입력하세요." : "";

    public bool CanReconcile => connected && plantFresh && !busy &&
        (reconcileAttempt is { } attempt ? attempt.CycleId == Plant?.CycleId :
            Plant?.State == "RECOVERY_REQUIRED" && HasReconcileTarget && HasValidReconcileInput);

    private void ResetReconcileDraft(string? command)
    {
        reconcileCommandId = HasReconcileTarget ? command ?? "" : "";
        reconcileObservation = "UNRESOLVED";
        reconcileReason = "";
        Notify(nameof(ReconcileCommandId));
        Notify(nameof(ReconcileObservation));
        Notify(nameof(ReconcileReason));
    }

    private void NotifyReconcile()
    {
        Notify(nameof(CanReconcile));
        Notify(nameof(CanEditReconcile));
        Notify(nameof(ReconcileHint));
        Notify(nameof(ReconcileStatus));
        Notify(nameof(ReconcileTarget));
        Notify(nameof(ReconcileButtonText));
    }

    private void RetireReconcileAttempt()
    {
        if (!plantFresh || busy || reconcileAttempt is not { } attempt || attempt.CycleId == Plant?.CycleId) return;
        reconcileStatus = $"이전 요청 {attempt.RequestId} 결과 미확인 · 운전 회차가 변경되었습니다.";
        reconcileAttempt = null;
    }

    public async Task ReconcileAsync()
    {
        if (!CanReconcile || polling is null) return;
        var ct = polling.Token;
        var attempt = reconcileAttempt ?? new ReconcileAttempt(Guid.NewGuid(), Guid.Parse(ReconcileCommandId.Trim()),
            selectedHistory!.OrderId, selectedHistory.CycleId!, ReconcileObservation, ReconcileReason.Trim());
        reconcileAttempt = attempt;
        reconcileStatus = "현장 확인 기록 응답 대기";
        busy = true;
        NotifyAll();
        try
        {
            var reply = await api.RequestAsync<ReconcileReply>(new Uri(ServerAddress), AdminToken,
                $"commands/{attempt.CommandId}/reconcile",
                new { request_id = attempt.RequestId, observation = attempt.Observation, reason = attempt.Reason }, ct);
            ct.ThrowIfCancellationRequested();
            if (reply.CommandId != attempt.CommandId || reply.Resolution != attempt.Observation || reply.RequiresReview is not bool requiresReview || reply.RecordedAt is null)
                throw new JsonException("현장 확인 응답의 명령 또는 관측 결과가 일치하지 않습니다.");

            reconcileAttempt = null;
            reconcileStatus = $"명령 {attempt.CommandId}\n" + (requiresReview
                ? "현장 확인 기록 저장 · 추가 대조 필요"
                : "현장 확인 기록 저장 · 전체 장비 정지 응답 대기");
            await RefreshAsync();
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { }
        catch (HttpRequestException error) when (error.StatusCode == HttpStatusCode.Unauthorized)
        {
            SessionExpired?.Invoke();
        }
        catch (Exception error) when (error is HttpRequestException or JsonException or IOException or OperationCanceledException)
        {
            if (ct.IsCancellationRequested) return;
            var rejected = error is HttpRequestException
            {
                StatusCode: HttpStatusCode.BadRequest or HttpStatusCode.Forbidden or HttpStatusCode.NotFound
                    or HttpStatusCode.Conflict or HttpStatusCode.UnprocessableEntity
            };
            if (rejected) reconcileAttempt = null;
            reconcileStatus = rejected ? "현장 확인 요청 거부 · " + error.Message : "현장 확인 기록 여부 미확인 · " + error.Message;
        }
        finally
        {
            busy = false;
            RetireReconcileAttempt();
            NotifyAll();
        }
    }
}
