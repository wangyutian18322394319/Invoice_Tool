using System.Diagnostics;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace InvoiceDesk;

internal sealed class Engine : IDisposable
{
    private Process? process;
    private readonly SemaphoreSlim serial = new(1);
    public IProgress<string>? Progress { get; init; }

    private Process Start()
    {
        var path = Path.Combine(AppContext.BaseDirectory, "engine", "invoice-engine.exe");
        var info = new ProcessStartInfo(path) {
            CreateNoWindow = true, UseShellExecute = false,
            RedirectStandardInput = true, RedirectStandardOutput = true,
            StandardInputEncoding = new UTF8Encoding(false), StandardOutputEncoding = Encoding.UTF8
        };
        if (!File.Exists(path))
        {
            var root = new DirectoryInfo(AppContext.BaseDirectory);
            while (root != null && !File.Exists(Path.Combine(root.FullName, "desktop_worker.py"))) root = root.Parent;
            if (root == null) throw new FileNotFoundException("缺少发票处理引擎。请从完整发布目录启动。");
            info.FileName = Path.Combine(root.FullName, ".venv", "Scripts", "python.exe");
            info.ArgumentList.Add("-X"); info.ArgumentList.Add("utf8");
            info.ArgumentList.Add(Path.Combine(root.FullName, "desktop_worker.py"));
        }
        return Process.Start(info) ?? throw new IOException("无法启动发票处理引擎");
    }

    // A preview can be several MB. Keep pipe reads and JSON parsing off the UI thread.
    public Task<JsonObject> Call(object request) => Task.Run(() => Exchange(request));

    private async Task<JsonObject> Exchange(object request)
    {
        await serial.WaitAsync();
        try
        {
            process ??= Start();
            await process.StandardInput.WriteLineAsync(JsonSerializer.Serialize(request));
            while (await process.StandardOutput.ReadLineAsync() is { } line)
            {
                var message = JsonNode.Parse(line)!.AsObject();
                if (message["error"] is { } error) throw new InvalidOperationException(error.ToString());
                if (message["result"] is JsonObject result) return result;
                Progress?.Report(message.Str("progress"));
            }
            throw new IOException("发票处理引擎已退出，请重新打开项目。");
        }
        finally { serial.Release(); }
    }

    public void Cancel() => process?.StandardInput.WriteLine("{\"op\":\"cancel\"}");
    public void Dispose()
    {
        process?.StandardInput.Close();
        process?.Dispose();
    }
}

internal static class Fields
{
    public static string Str(this JsonNode node, string key) => node[key]?.ToString() ?? "";
    public static List<JsonObject> Rows(this JsonNode node, string key) =>
        (node[key] as JsonArray)?.OfType<JsonObject>().ToList() ?? new();
    public static string[] Strings(this JsonNode node, string key) =>
        (node[key] as JsonArray)?.Select(value => value?.ToString() ?? "").ToArray() ?? Array.Empty<string>();
}
