using System.Collections.ObjectModel;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Windows.Media.Imaging;
using RobotFactory.Admin.Services;

namespace RobotFactory.Admin.ViewModels;

public sealed record InspectionSelection(Guid OrderId, Guid CycleId, Guid InspectionId)
{
    public bool Matches(InspectionV1 result) =>
        Guid.TryParse(result.OrderId, out var order) && order == OrderId &&
        Guid.TryParse(result.CycleId, out var cycle) && cycle == CycleId &&
        Guid.TryParse(result.InspectionId, out var inspection) && inspection == InspectionId;
}

public sealed record InspectionChoice(InspectionSelection Target, DateTimeOffset RecordedAt, string Message,
    string Kind, int? AttemptNumber, string? Verdict = null, IReadOnlyList<string>? Reasons = null)
{
    public string Label => AttemptNumber is int number ? $"{number}차 검사" : "검사 기록";
    public string Time => RecordedAt.ToLocalTime().ToString("HH:mm:ss");
    public string VerdictLabel => DescribeVerdict(Verdict ?? Kind.Replace("INSPECTION_", ""), Reasons);

    public static string DescribeVerdict(string verdict, IReadOnlyList<string>? reasons) => verdict switch
    {
        "PASS" => "합격",
        "PART_MISSING" => "부품 누락",
        "MISMATCH" when reasons?.Contains("QR_MISMATCH") == true && reasons.Contains("WRONG_PART") => "QR·부품 불일치",
        "MISMATCH" when reasons?.Contains("QR_MISMATCH") == true => "QR 불일치",
        "MISMATCH" when reasons?.Contains("WRONG_PART") == true => "부품 불일치",
        "MISMATCH" => "불일치",
        _ => "확인 필요"
    };
    public string Tone => Kind switch
    {
        "INSPECTION_PASS" => "Passed",
        "INSPECTION_PART_MISSING" or "INSPECTION_MISMATCH" => "Failed",
        _ => "Review"
    };
}

public sealed record InspectionArchiveTarget(InspectionSelection Inspection, Guid ArchiveId);
public sealed record ArchivedInspectionPhoto(BitmapSource Image, string Details, InspectionArchiveTarget Target);

public sealed partial class DashboardViewModel
{
    private InspectionSelection? inspectionTarget;
    private InspectionV1? liveInspection;
    private enum LiveInspectionState { Waiting, Ready, ReworkPending, ReadFailed }
    private LiveInspectionState liveInspectionState;
    private string? LiveInspectionWarning => liveInspectionState switch
    {
        LiveInspectionState.ReadFailed => liveInspection?.CycleId == Plant?.CycleId && liveInspection is { } last
            ? $"검사 결과 갱신 실패 · 마지막 판정 {last.Verdict} · 벨트 정차 유지"
            : "현재 회차 검사 결과 미확인 · 조회 실패 · 벨트 정차 유지",
        LiveInspectionState.ReworkPending => "재검사 결과 대기 · 벨트 정차 유지",
        LiveInspectionState.Ready when liveInspection?.CycleId == Plant?.CycleId =>
            liveInspection?.Verdict is not (null or "PASS") ? "검사 결과 확인 필요 · 벨트 정차 유지" : null,
        _ => "현재 회차 검사 결과 확인 중 · 벨트 정차 유지"
    };
    private long inspectionRevision, inspectionRead, photoRead;
    private (CancellationToken Session, long InspectionRevision, long PhotoRead)? pendingPhotoRead;
    private bool publishingInspectionChoices, pinnedInspection;
    private readonly Dictionary<InspectionSelection, InspectionV1> inspectionMetadata = new();
    private string inspectionStatus = "검사 결과 대기";
    private string? photoStatus;
    public ObservableCollection<InspectionChoice> InspectionChoices { get; } = [];

    public InspectionChoice? SelectedInspectionChoice
    {
        get => InspectionChoices.FirstOrDefault(choice => choice.Target == inspectionTarget);
        set
        {
            if (publishingInspectionChoices || value is null || value.Target == inspectionTarget) return;
            if (!InspectionChoices.Any(choice => choice.Target == value.Target)) return;
            pinnedInspection = true;
            SelectInspection(value.Target);
            _ = ReadChosenInspectionAsync();
        }
    }

    public string InspectionStatus => inspectionStatus;
    public string InspectionScopeLabel => selected switch
    {
        null => "선택된 주문 없음",
        { FactoryStatus: "COMPLETED" or "ERROR_DELIVERED" } => "완료 회차",
        { CycleId: null } => "회차 미배정",
        { CycleId: var cycle } when plantFresh && Plant?.CycleId == cycle => "현재 회차",
        _ => "선택 주문 회차"
    };

    public string InspectionContext
    {
        get
        {
            if (selected is null) return "검사를 볼 주문을 선택하세요.";
            if (inspectionTarget is not { } target)
                return selected.CycleId is null ? "선택 주문 · 검사 회차 미배정" : "선택 주문 · 검사 기록 대기";
            var scope = selected.FactoryStatus is "COMPLETED" or "ERROR_DELIVERED"
                ? "선택 주문 · 완료 회차 이력"
                : !plantFresh ? "선택 주문 · 진행 회차 확인 불가"
                : Guid.TryParse(Plant?.CycleId, out var live) && live == target.CycleId
                    ? "선택 주문 · 현재 진행 회차" : "선택 주문 · 현재 공정과 다른 회차";
            return InspectionChoices.FirstOrDefault()?.Target == target ? scope : scope + " · 이전 검사 선택";
        }
    }
    public string InspectionPhotoStatus => photoStatus ?? (Inspection switch
    {
        null => "",
        { ArchiveId: not null, ImageRef: not null } => "보관 사진 있음",
        { ArchiveId: null, ImageRef: not null } => "보관 사진 삭제됨",
        _ => "보관 사진 없음"
    });
    public string InspectionDetails => Inspection is not { } result ? "" : string.Join("\n", new[]
    {
        Detail("검사 ID", result.InspectionId), Detail("회차 ID", result.CycleId),
        Detail("촬영 시각", result.CapturedAt?.ToLocalTime().ToString("yyyy-MM-dd HH:mm:ss zzz")),
        Detail("이전 검사 ID", result.PreviousInspectionId), Detail("재작업 명령 ID", result.ReworkCommandId)
    }.OfType<string>());
    public bool CanViewImage => connected && GetInspectionArchive() is not null;
    public bool CanDeleteImage => CanAdminister && GetInspectionArchive() is { } target && HasClosedInspectionOrder(target);

    private bool HasClosedInspectionOrder(InspectionArchiveTarget target) => loadedOrders.Any(order =>
        Guid.TryParse(order.OrderId, out var id) && id == target.Inspection.OrderId &&
        Guid.TryParse(order.CycleId, out var cycle) && cycle == target.Inspection.CycleId &&
        order.FactoryStatus is "COMPLETED" or "ERROR_DELIVERED");

    private InspectionArchiveTarget? GetInspectionArchive() =>
        inspectionTarget is { } target && Inspection is { ImageRef: not null } data &&
        Guid.TryParse(data.ArchiveId, out var archive) ? new(target, archive) : null;

    public InspectionArchiveTarget? GetInspectionDeletionTarget() => CanDeleteImage ? GetInspectionArchive() : null;
    public bool IsCurrentInspectionPhoto(ArchivedInspectionPhoto photo) =>
        CanViewImage && GetInspectionArchive() == photo.Target;

    private void NotifyInspection()
    {
        Notify(nameof(SelectedInspectionChoice));
        Notify(nameof(InspectionStatus));
        Notify(nameof(InspectionContext));
        Notify(nameof(InspectionScopeLabel));
        Notify(nameof(InspectionPhotoStatus));
        Notify(nameof(InspectionDetails));
        Notify(nameof(Inspection));
        Notify(nameof(InspectionSummary));
        Notify(nameof(CanViewImage));
        Notify(nameof(CanDeleteImage));
    }

    private void SelectInspection(InspectionSelection? target)
    {
        inspectionRevision++;
        inspectionTarget = target;
        Inspection = null;
        photoStatus = null;
        inspectionStatus = target is null ? "검사 결과 대기" : "검사 결과 조회 중…";
        NotifyInspection();
    }

    private void ResetInspection()
    {
        pinnedInspection = false;
        inspectionMetadata.Clear();
        PublishInspectionChoices([]);
        SelectInspection(null);
    }

    private void PublishInspectionChoices(IEnumerable<HistoryV1> rows)
    {
        var choices = new List<InspectionChoice>();
        foreach (var row in rows)
        {
            // Rework points to the preceding attempt; recovery records may still
            // be the only retained link to a historical inspection.
            if (row.Kind is "INSPECTION_WHILE_HELD" or "REWORK_REQUESTED" or "INSPECTION_RECAPTURE_REQUESTED" ||
                !Guid.TryParse(row.OrderId, out var order) || !Guid.TryParse(row.CycleId, out var cycle) ||
                !Guid.TryParse(row.InspectionId, out var inspection)) continue;
            choices.Add(new(new(order, cycle, inspection), row.RecordedAt, row.Message, row.Kind, null));
        }
        // A hold record may carry the same ID. Prefer the recorded verdict for its row.
        var displayed = choices.GroupBy(choice => choice.Target)
            .Select(group => group.FirstOrDefault(choice => IsInspectionVerdictKind(choice.Kind)) ?? group.First())
            .OrderByDescending(choice => choice.RecordedAt)
            .ThenByDescending(choice => choice.Target.InspectionId)
            .ToArray();
        displayed = displayed.Select(choice => choice with
        {
            AttemptNumber = inspectionMetadata.GetValueOrDefault(choice.Target)?.AttemptNumber,
            Verdict = inspectionMetadata.GetValueOrDefault(choice.Target)?.Verdict,
            Reasons = inspectionMetadata.GetValueOrDefault(choice.Target)?.Reasons
        }).ToArray();
        publishingInspectionChoices = true;
        try { Replace(InspectionChoices, displayed); }
        finally { publishingInspectionChoices = false; }

        if (!pinnedInspection && inspectionTarget != InspectionChoices.FirstOrDefault()?.Target)
            SelectInspection(InspectionChoices.FirstOrDefault()?.Target);
        else
            Notify(nameof(SelectedInspectionChoice));
    }

    private static bool IsInspectionVerdict(HistoryV1 row) => IsInspectionVerdictKind(row.Kind);

    private static bool IsInspectionVerdictKind(string kind) => kind is
        "INSPECTION_PASS" or "INSPECTION_PART_MISSING" or "INSPECTION_MISMATCH" or "INSPECTION_INDETERMINATE";

    private async Task ReadChosenInspectionAsync()
    {
        if (polling is not { } session || inspectionTarget is not { } target) return;
        var ct = session.Token;
        var revision = inspectionRevision;
        var read = ++inspectionRead;
        try
        {
            var result = await ReadInspectionAsync(new Uri(ServerAddress), target, ct);
            ct.ThrowIfCancellationRequested();
            if (revision != inspectionRevision || read != inspectionRead) return;
            if (Inspection?.ArchiveId != result.ArchiveId || Inspection?.ImageRef != result.ImageRef)
            {
                photoRead++;
                photoStatus = null;
            }
            Inspection = result;
            inspectionMetadata[target] = result;
            inspectionStatus = "";
            PublishInspectionChoices(historyRows);
            foreach (var choice in InspectionChoices.ToArray())
            {
                if (inspectionMetadata.ContainsKey(choice.Target)) continue;
                try
                {
                    var detail = await ReadInspectionAsync(new Uri(ServerAddress), choice.Target, ct);
                    if (revision != inspectionRevision || read != inspectionRead || ct.IsCancellationRequested) return;
                    inspectionMetadata[choice.Target] = detail;
                }
                catch (HttpRequestException error) when (error.StatusCode == HttpStatusCode.Unauthorized) { throw; }
                catch (OperationCanceledException) when (!ct.IsCancellationRequested)
                {
                    // A timeout in an older result must not invalidate the selected inspection.
                }
                catch (Exception error) when (error is HttpRequestException or JsonException or IOException)
                {
                    // An unavailable older result keeps the neutral "검사 기록" label.
                }
            }
            PublishInspectionChoices(historyRows);
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { }
        catch (HttpRequestException error) when (error.StatusCode == HttpStatusCode.Unauthorized)
        {
            if (!ct.IsCancellationRequested) ReportSessionExpired();
        }
        catch (Exception error) when (error is HttpRequestException or JsonException or IOException or OperationCanceledException)
        {
            if (revision != inspectionRevision || read != inspectionRead || ct.IsCancellationRequested) return;
            inspectionStatus = "검사 결과 조회 실패 · " + error.Message;
        }
        finally
        {
            if (revision == inspectionRevision && read == inspectionRead && !ct.IsCancellationRequested)
                NotifyInspection();
        }
    }

    private async Task<InspectionV1> ReadInspectionAsync(Uri server, InspectionSelection target, CancellationToken ct)
    {
        var result = await api.RequestAsync<InspectionV1>(server, AdminToken, $"inspections/{target.InspectionId:D}", null, ct);
        if (!target.Matches(result))
            throw new JsonException("검사 응답의 주문·회차·검사 ID가 선택한 이력과 일치하지 않습니다.");
        return result;
    }

    private async Task UpdateLiveInspectionAsync(Uri server, CancellationToken ct)
    {
        var cycleId = Plant?.CycleId;
        if (Plant?.Stage != "INSPECTING" || !Guid.TryParse(cycleId, out var cycle)) return;
        // The running cycle is independent of the filtered/selected order and its archive picker.
        var order = loadedOrders.FirstOrDefault(row => row.CycleId == cycleId);
        var cursor = nextCursor;
        var cursors = new HashSet<string>(StringComparer.Ordinal);
        while (order is null && cursor is not null)
        {
            if (!cursors.Add(cursor)) throw new JsonException("주문 페이지 커서가 반복됩니다.");
            var page = await api.RequestAsync<OrderPageV1>(server, AdminToken,
                "orders?limit=50&cursor=" + Uri.EscapeDataString(cursor), null, ct);
            order = page.Orders.FirstOrDefault(row => row.CycleId == cycleId);
            cursor = page.NextCursor;
        }
        void PublishWaiting(LiveInspectionState state)
        {
            ct.ThrowIfCancellationRequested();
            if (Plant?.CycleId != cycleId) return;
            liveInspection = null;
            liveInspectionRecovery = null;
            liveInspectionState = state;
        }
        if (order is null)
        {
            PublishWaiting(LiveInspectionState.Waiting);
            return;
        }
        HistoryV1? recoveryCandidate = null;
        InspectionSelection? target = null;
        cursor = null;
        cursors.Clear();
        do
        {
            var page = await ReadHistoryPageAsync(server, order.OrderId, cursor, ct);
            recoveryCandidate ??= page.Events.OrderByDescending(row => row.RecordedAt)
                .FirstOrDefault(row => row.CycleId == cycleId && row.InspectionId is not null &&
                    row.Kind is ("INSPECTION_QR_UNREADABLE" or "INSPECTION_QR_MISMATCH" or
                    "INSPECTION_POSITION_UNVERIFIED" or "REWORK_NOT_ELIGIBLE" or "REWORK_ROUTE_UNAVAILABLE" or "REWORK_OUT_OF_STOCK"));
            var row = page.Events.OrderByDescending(row => row.RecordedAt)
                .ThenByDescending(row => row.RecordId, StringComparer.Ordinal)
                .FirstOrDefault(row => row.CycleId == cycleId &&
                    (row.Kind == "REWORK_REQUESTED" ||
                     (IsInspectionVerdict(row) &&
                      Guid.TryParse(row.InspectionId, out _))));
            // REWORK_REQUESTED references the previous attempt. It is a boundary, not a verdict.
            if (row?.Kind == "REWORK_REQUESTED")
            {
                PublishWaiting(LiveInspectionState.ReworkPending);
                return;
            }
            if (row is not null)
                target = new(Guid.Parse(order.OrderId), cycle, Guid.Parse(row.InspectionId!));
            cursor = page.NextCursor;
            if (cursor is not null && !cursors.Add(cursor)) throw new JsonException("이력 페이지 커서가 반복됩니다.");
        } while (target is null && cursor is not null);
        if (target is null) { PublishWaiting(LiveInspectionState.Waiting); return; }
        var result = await ReadInspectionAsync(server, target, ct);
        ct.ThrowIfCancellationRequested();
        if (Plant?.CycleId == cycleId)
        {
            liveInspection = result;
            observedInspection = result;
            liveInspectionState = LiveInspectionState.Ready;
            liveInspectionRecovery = recoveryCandidate?.InspectionId == result.InspectionId ? recoveryCandidate : null;
        }
    }

    public async Task<ArchivedInspectionPhoto?> InspectionImageAsync()
    {
        if (!CanViewImage || polling is not { } session || GetInspectionArchive() is not { } target) return null;
        var ct = session.Token;
        var revision = inspectionRevision;
        if (pendingPhotoRead == (ct, revision, photoRead)) return null;
        var read = ++photoRead;
        var request = (ct, revision, read);
        var details = $"주문 ID · {target.Inspection.OrderId:D}\n{InspectionDetails}\n보관 ID · {target.ArchiveId:D}";
        var decoding = false;
        bool IsCurrent() => revision == inspectionRevision && read == photoRead &&
            !ct.IsCancellationRequested && GetInspectionArchive() == target;

        pendingPhotoRead = request;
        try
        {
            photoStatus = "보관 사진 불러오는 중…";
            Notify(nameof(InspectionPhotoStatus));
            var bytes = await api.InspectionImageAsync(new Uri(ServerAddress), AdminToken, target.Inspection.InspectionId, ct);
            decoding = true;
            var image = await Task.Run(() => DecodeInspectionPhoto(bytes), ct);
            if (!IsCurrent()) return null;
            photoStatus = null;
            return new(image, details, target);
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { }
        catch (HttpRequestException error) when (error.StatusCode == HttpStatusCode.Unauthorized)
        {
            if (!ct.IsCancellationRequested) ReportSessionExpired();
        }
        catch (HttpRequestException error) when (error.StatusCode == HttpStatusCode.NotFound)
        {
            if (IsCurrent()) await ReadChosenInspectionAsync();
            if (IsCurrent()) photoStatus = "보관 사진을 찾을 수 없습니다.";
        }
        catch (Exception error) when (error is HttpRequestException or IOException or OperationCanceledException or
            NotSupportedException or FormatException or ArgumentException or COMException or InvalidOperationException)
        {
            if (IsCurrent()) photoStatus = decoding || error is InvalidDataException
                ? "보관 사진을 JPEG로 읽을 수 없습니다." : "보관 사진 조회 실패";
        }
        finally
        {
            if (pendingPhotoRead == request) pendingPhotoRead = null;
            if (IsCurrent()) Notify(nameof(InspectionPhotoStatus));
        }
        return null;
    }

    private static BitmapSource DecodeInspectionPhoto(byte[] bytes)
    {
        using var stream = new MemoryStream(bytes, writable: false);
        var decoder = new JpegBitmapDecoder(stream, BitmapCreateOptions.None, BitmapCacheOption.OnLoad);
        var image = decoder.Frames[0];
        image.Freeze();
        return image;
    }

    public Task DeleteImageAsync(InspectionArchiveTarget target)
    {
        if (!CanAdminister || !HasClosedInspectionOrder(target)) return Task.CompletedTask;
        return ActAsync($"delete:{target.ArchiveId:D}", async (id, ct) =>
        {
            var response = await api.RequestAsync<ArchiveDeleteV1>(new Uri(ServerAddress), AdminToken,
                $"archive/{target.ArchiveId:D}/delete", new { request_id = id, reason = "관리자 보관 검사 사진 삭제" }, ct);
            ct.ThrowIfCancellationRequested();
            if (response.RequestId != id || response.RecordId != target.ArchiveId || response.DeletedAt is null)
                throw new JsonException("삭제 응답의 요청·보관 ID가 일치하지 않습니다.");
            if (GetInspectionArchive() == target && Inspection is { } data)
            {
                inspectionRead++;
                photoRead++;
                photoStatus = null;
                Inspection = data with { ArchiveId = null };
                NotifyInspection();
            }
            ActionStatus = "보관 사진 삭제·감사 기록 완료";
        });
    }

    private sealed record ArchiveDeleteV1(Guid? RequestId, Guid? RecordId, DateTimeOffset? DeletedAt);
}
