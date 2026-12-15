using System.Collections.Concurrent;
using System.Diagnostics;
using System.Text;
using System.Text.Json;

namespace MyCobotControl;

internal sealed class BridgeClient : IAsyncDisposable
{
    private Process? _process;
    private readonly ConcurrentDictionary<long, TaskCompletionSource<JsonElement>> _pending = new();
    private readonly SemaphoreSlim _writer = new(1, 1);
    private long _id;
    internal event Action<string, JsonElement>? EventReceived;
    internal event Action<string>? Diagnostic;
    internal string DataDirectory { get; }
    internal string ProjectDirectory { get; }

    internal BridgeClient(string? dataDirectory = null)
    {
        DataDirectory = dataDirectory ?? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "mycobot-control");
        var cursor = new DirectoryInfo(AppContext.BaseDirectory);
        ProjectDirectory = cursor.FullName;
        for (var i = 0; cursor is not null && i < 7; i++, cursor = cursor.Parent)
            if (File.Exists(Path.Combine(cursor.FullName, "requirements.txt")) && Directory.Exists(Path.Combine(cursor.FullName, "backend")))
            {
                ProjectDirectory = cursor.FullName;
                break;
            }
    }

    internal async Task StartAsync()
    {
        if (_process is { HasExited: false }) return;
        var python = Path.Combine(ProjectDirectory, ".venv", "Scripts", "python.exe");
        var script = Path.Combine(AppContext.BaseDirectory, "robot_bridge.py");
        if (!File.Exists(script)) script = Path.Combine(ProjectDirectory, "backend", "robot_bridge.py");
        if (!File.Exists(python) || !File.Exists(script))
            throw new FileNotFoundException("Python 제어 환경을 찾지 못했습니다. 프로젝트 폴더의 Setup.ps1을 실행하세요.\n" + python);
        var info = new ProcessStartInfo(python)
        {
            UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
            StandardInputEncoding = new UTF8Encoding(false), StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8,
            WorkingDirectory = ProjectDirectory
        };
        foreach (var argument in new[] { "-X", "utf8", "-u", script, "--data-dir", DataDirectory }) info.ArgumentList.Add(argument);
        _process = new Process { StartInfo = info, EnableRaisingEvents = true };
        _process.Exited += (_, _) =>
        {
            foreach (var (id, completion) in _pending)
                if (_pending.TryRemove(id, out _)) completion.TrySetException(new IOException("로봇 제어 프로세스가 종료되었습니다."));
        };
        if (!_process.Start()) throw new IOException("로봇 제어 프로세스 시작 실패");
        _ = ReadOutputAsync(_process);
        _ = ReadDiagnosticsAsync(_process);
        await Task.Yield();
    }

    private async Task ReadOutputAsync(Process process)
    {
        try
        {
            while (await process.StandardOutput.ReadLineAsync() is { } line)
            {
                try
                {
                    using var document = JsonDocument.Parse(line);
                    var root = document.RootElement;
                    if (root.TryGetProperty("event", out var name))
                    {
                        EventReceived?.Invoke(name.GetString() ?? "", root.GetProperty("data").Clone());
                        continue;
                    }
                    if (!root.TryGetProperty("id", out var idElement) || !idElement.TryGetInt64(out var id)) continue;
                    if (!_pending.TryRemove(id, out var completion)) continue;
                    if (root.GetProperty("ok").GetBoolean()) completion.TrySetResult(root.GetProperty("result").Clone());
                    else completion.TrySetException(new InvalidOperationException(root.GetProperty("error").GetString() ?? "제어 명령 실패"));
                }
                catch (JsonException) { Diagnostic?.Invoke(line); }
            }
        }
        catch (Exception exception) when (exception is IOException or ObjectDisposedException)
        {
            Diagnostic?.Invoke(exception.Message);
        }
    }

    private async Task ReadDiagnosticsAsync(Process process)
    {
        try { while (await process.StandardError.ReadLineAsync() is { } line) Diagnostic?.Invoke(line); }
        catch (Exception exception) when (exception is IOException or ObjectDisposedException) { }
    }

    internal async Task<JsonElement> RequestAsync(string command, object? args = null)
    {
        await StartAsync();
        var id = Interlocked.Increment(ref _id);
        var completion = new TaskCompletionSource<JsonElement>(TaskCreationOptions.RunContinuationsAsynchronously);
        _pending[id] = completion;
        try
        {
            var line = JsonSerializer.Serialize(new { id, command, args = args ?? new { } }, Wire.Json);
            await _writer.WaitAsync();
            try
            {
                if (_process is null || _process.HasExited) throw new IOException("제어 프로세스 연결 끊김");
                await _process.StandardInput.WriteLineAsync(line);
                await _process.StandardInput.FlushAsync();
            }
            finally { _writer.Release(); }
            return await completion.Task;
        }
        catch { _pending.TryRemove(id, out _); throw; }
    }

    public async ValueTask DisposeAsync()
    {
        if (_process is null) return;
        try
        {
            if (!_process.HasExited)
            {
                var stop = RequestAsync("stop");
                await Task.WhenAny(stop, Task.Delay(4500));
                _process.StandardInput.Close();
                await Task.WhenAny(_process.WaitForExitAsync(), Task.Delay(6500));
                // EOF invalidates queued movements and cancels the active worker.
                // Do not kill a worker before it has a chance to issue its stop command.
            }
        }
        catch (Exception exception) when (exception is IOException or InvalidOperationException) { }
        _process.Dispose(); _process = null;
    }
}
