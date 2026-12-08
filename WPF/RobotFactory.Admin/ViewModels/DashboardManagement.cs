using System.Collections.ObjectModel;
using System.Globalization;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using RobotFactory.Admin.Services;

namespace RobotFactory.Admin.ViewModels;

public sealed record RestockEntry(string StockKey, int Units);
public sealed record RoleChangeTarget(string AccountId, string DisplayName, string CurrentRole, string NewRole);

public sealed record PalletDisplay(PalletV1 Pallet, string? OrderId)
{
    public string StateLabel => Pallet.Stage switch
    {
        "READY" => "사용 가능",
        "DISPENSING" => "배출 중",
        "WAIT_FEED_QR" => "QR 배정 대기",
        "TO_ASSEMBLY" => "조립 위치로 이송",
        "ASSEMBLING" => "조립 중",
        "INSPECTING" => "검사 중",
        "TO_PICKUP" => "인수 위치로 이송",
        "PICKING_UP" => "AGV 인수 중",
        "DELIVERING" => "배송 중",
        "UNLOADING" => "하역 중",
        "RETURNING" => "AGV 복귀 중",
        "AWAIT_MANUAL_RETURN" => "작업자 회수 대기",
        { Length: > 0 } state => $"알 수 없는 상태 ({state})",
        _ => "상태 미수신"
    };
    public string StateColor => Pallet.Stage switch
    {
        "READY" => "#18704A",
        "DISPENSING" or "WAIT_FEED_QR" or "TO_ASSEMBLY" or "ASSEMBLING" or "INSPECTING" or "TO_PICKUP"
            or "PICKING_UP" or "DELIVERING" or "UNLOADING" or "RETURNING" => "#215DA1",
        "AWAIT_MANUAL_RETURN" => "#925100",
        _ => "#536074"
    };
    public string Assignment => string.Join("\n", new[]
    {
        Pallet.CycleId is { } cycle ? $"회차 · {cycle}" : null,
        OrderId is { } order ? $"주문 · {order}" : null
    }.OfType<string>());
}

public sealed partial class DashboardViewModel
{
    private static readonly string[] StockKeys = ["H1", "H2", "ARM_1", "ARM_2", "ARM_3", "BODY"];
    private readonly byte[] accountFingerprintKey = RandomNumberGenerator.GetBytes(32);
    private string? accountCursor;
    private int accountPages = 1;
    private bool accountReading, publishingAccounts;
    private HashSet<string> accountCursors = new(StringComparer.Ordinal);
    private string? accountError;
    private AdminAccount? selectedAccount;
    private string roleToSet = "ADMIN";
    public string? SessionAccountId { get; init; }

    public ObservableCollection<PalletDisplay> PalletRows { get; } = [];
    public IReadOnlyList<string> StockOptions => StockKeys;

    private void UpdatePalletRows()
    {
        var ordersByCycle = loadedOrders.Where(order => order.CycleId is not null)
            .ToLookup(order => order.CycleId!, StringComparer.OrdinalIgnoreCase);
        Replace(PalletRows, Pallets.Select(pallet =>
        {
            var orders = pallet.CycleId is { } cycle ? ordersByCycle[cycle] : Enumerable.Empty<AdminOrderV1>();
            var order = orders.FirstOrDefault(item => item.PalletId == pallet.PalletId)
                ?? orders.FirstOrDefault(item => item.PalletId is null);
            return new PalletDisplay(pallet, order?.OrderId);
        }));
    }

    public bool CanLoadMoreAccounts => CanAdminister && !accountReading && accountCursor is not null;
    public string AccountStatus => !IsSuperAdmin ? "" : accountReading ? "계정 조회 중…"
        : accountError ?? $"불러온 계정 {Accounts.Count}개" + (accountCursor is null ? "" : " · 추가 계정 있음");

    public AdminAccount? SelectedAccount
    {
        get => selectedAccount;
        set
        {
            if (publishingAccounts || selectedAccount == value) return;
            var changed = selectedAccount?.AccountId != value?.AccountId;
            selectedAccount = value;
            if (changed && value is not null) RoleToSet = value.Role;
            Notify();
            Notify(nameof(CanChangeRole));
        }
    }

    public string RoleToSet
    {
        get => roleToSet;
        set { roleToSet = value; Notify(); Notify(nameof(CanChangeRole)); }
    }

    public bool CanChangeRole => CanAdminister && SelectedAccount is { } account &&
        Roles.Contains(RoleToSet) && account.Role != RoleToSet;

    private async Task ReadAccountsAsync(Uri server, CancellationToken ct, bool more = false)
    {
        if (!IsSuperAdmin || accountReading) return;
        accountReading = true;
        NotifyAccounts();
        try
        {
            var rows = more ? Accounts.ToList() : new List<AdminAccount>();
            var cursor = more ? accountCursor : null;
            var cursors = more ? new HashSet<string>(accountCursors, StringComparer.Ordinal) : new(StringComparer.Ordinal);
            for (var pageIndex = 0; pageIndex < (more ? 1 : accountPages); pageIndex++)
            {
                var query = cursor is null ? "" : "&cursor=" + Uri.EscapeDataString(cursor);
                var response = await api.RequestAsync<AccountPageV1>(server, AdminToken, $"accounts?limit=100{query}", null, ct);
                ct.ThrowIfCancellationRequested();
                rows.AddRange(response.Accounts);
                cursor = response.NextCursor;
                if (cursor is null) break;
                if (cursor.Length == 0 || !cursors.Add(cursor))
                    throw new JsonException("계정 페이지 커서가 갱신되지 않았습니다.");
            }

            var selectedId = SelectedAccount?.AccountId;
            publishingAccounts = true;
            try { Replace(Accounts, rows.DistinctBy(account => account.AccountId)); }
            finally { publishingAccounts = false; }
            SelectedAccount = Accounts.FirstOrDefault(account => account.AccountId == selectedId);
            Notify(nameof(SelectedAccount));
            accountCursors = cursors;
            accountCursor = cursor;
            if (more) accountPages++;
            accountError = null;
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { }
        catch (HttpRequestException error) when (error.StatusCode == HttpStatusCode.Unauthorized)
        {
            if (!ct.IsCancellationRequested) ReportSessionExpired();
        }
        catch (Exception error) when (error is HttpRequestException or IOException or JsonException or OperationCanceledException)
        {
            if (!ct.IsCancellationRequested) accountError = "계정 조회 실패 · " + error.Message;
        }
        finally
        {
            accountReading = false;
            NotifyAccounts();
        }
    }

    public Task LoadMoreAccountsAsync() => CanLoadMoreAccounts && polling is { } session
        ? ReadAccountsAsync(new Uri(ServerAddress), session.Token, more: true) : Task.CompletedTask;

    private void NotifyAccounts()
    {
        Notify(nameof(AccountStatus));
        Notify(nameof(CanLoadMoreAccounts));
        Notify(nameof(CanChangeRole));
    }

    private void ResetAccounts()
    {
        Accounts.Clear();
        SelectedAccount = null;
        NewLoginId = "";
        NewDisplayName = "";
        NewRole = "ADMIN";
        RoleToSet = "ADMIN";
        accountCursor = accountError = null;
        accountPages = 1;
        accountCursors.Clear();
        Notify(nameof(NewLoginId));
        Notify(nameof(NewDisplayName));
        Notify(nameof(NewRole));
        Notify(nameof(RoleToSet));
        NotifyAccounts();
    }

    public RestockEntry? GetRestockEntry()
    {
        if (!CanAdminister) return null;
        if (!StockKeys.Contains(StockKey) || !int.TryParse(AddedUnits, NumberStyles.Integer, CultureInfo.InvariantCulture, out var count) || count < 1)
        {
            ActionStatus = "입고 부품을 선택하고 수량을 양의 정수로 입력하세요.";
            Notify(nameof(ActionStatus));
            return null;
        }
        return new(StockKey, count);
    }

    public Task RestockAsync(RestockEntry entry)
    {
        if (!CanAdminister || !StockKeys.Contains(entry.StockKey) || entry.Units < 1) return Task.CompletedTask;
        var key = FormattableString.Invariant($"restock:{entry.StockKey}:{entry.Units}");
        return ActAsync(key, async (id, ct) =>
        {
            var result = await api.RequestAsync<StockV1>(new Uri(ServerAddress), AdminToken, "stock/restocks",
                new { request_id = id, stock_key = entry.StockKey, added_units = entry.Units }, ct);
            ct.ThrowIfCancellationRequested();
            if (result.StockKey != entry.StockKey || result.AvailableUnits < 0)
                throw new JsonException("입고 응답의 부품 또는 수량이 일치하지 않습니다.");
            ActionStatus = $"{entry.StockKey} · {entry.Units}개 입고 확인 (서버 응답 재고 {result.AvailableUnits}개)";
        });
    }

    public async Task<bool> CreateAccountAsync(string password)
    {
        if (!CanAdminister) return false;
        var login = NewLoginId;
        var name = TrimServerText(NewDisplayName);
        var role = NewRole;
        if (!ValidServerText(login, 128) || !ValidServerText(name, 128) ||
            !ValidServerText(password, 1024) || !Roles.Contains(role))
        {
            ActionStatus = "아이디와 표시 이름은 1~128자, 초기 비밀번호는 1~1024자로 입력하고 권한을 선택하세요.";
            Notify(nameof(ActionStatus));
            return false;
        }

        // A session-local keyed digest fingerprints the structured payload without retaining plaintext.
        var payloadBytes = JsonSerializer.SerializeToUtf8Bytes(new[] { login, name, role, password });
        string key;
        try { key = "account:" + Convert.ToHexString(HMACSHA256.HashData(accountFingerprintKey, payloadBytes)); }
        finally { CryptographicOperations.ZeroMemory(payloadBytes); }

        var saved = false;
        await ActAsync(key, async (id, ct) =>
        {
            var result = await api.RequestAsync<AdminAccount>(new Uri(ServerAddress), AdminToken, "accounts",
                new { request_id = id, login_id = login, display_name = name, role, initial_password = password }, ct);
            ct.ThrowIfCancellationRequested();
            if (result.Role != role) throw new JsonException("계정 생성 응답의 권한이 일치하지 않습니다.");
            saved = true;
            ActionStatus = "계정을 생성했습니다.";
            await ReadAccountsAsync(new Uri(ServerAddress), ct);
        });
        return saved;
    }

    private static string TrimServerText(string? value)
    {
        if (value is null) return "";
        static bool Space(char character) => char.IsWhiteSpace(character) || character is >= '\u001c' and <= '\u001f';
        var first = 0;
        var last = value.Length;
        while (first < last && Space(value[first])) first++;
        while (last > first && Space(value[last - 1])) last--;
        return value[first..last];
    }

    private static bool ValidServerText(string? value, int limit)
    {
        var length = TrimServerText(value).EnumerateRunes().Count();
        return length > 0 && length <= limit;
    }

    public RoleChangeTarget? GetRoleChangeTarget() => CanChangeRole && SelectedAccount is { } account
        ? new(account.AccountId, account.DisplayName, account.Role, RoleToSet) : null;

    public Task ChangeRoleAsync(RoleChangeTarget target)
    {
        if (!CanAdminister || !Roles.Contains(target.NewRole) || target.CurrentRole == target.NewRole) return Task.CompletedTask;
        if (!Accounts.Any(account => account.AccountId == target.AccountId && account.Role == target.CurrentRole))
        {
            ActionStatus = "계정의 현재 권한을 다시 확인한 뒤 요청하세요.";
            Notify(nameof(ActionStatus));
            return Task.CompletedTask;
        }
        return ActAsync($"role:{target.AccountId}:{target.NewRole}", async (id, ct) =>
        {
            var result = await api.RequestAsync<AdminAccount>(new Uri(ServerAddress), AdminToken,
                $"accounts/{Uri.EscapeDataString(target.AccountId)}/role", new { request_id = id, role = target.NewRole }, ct, HttpMethod.Patch);
            ct.ThrowIfCancellationRequested();
            if (result.AccountId != target.AccountId || result.Role != target.NewRole)
                throw new JsonException("권한 변경 응답의 계정·권한이 일치하지 않습니다.");
            ActionStatus = "권한 변경·기존 세션 철회 완료";
            if (result.AccountId == SessionAccountId) ReportSessionExpired();
            else await ReadAccountsAsync(new Uri(ServerAddress), ct);
        });
    }
}
