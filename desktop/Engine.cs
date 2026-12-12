using System.Diagnostics;
using System.Buffers.Binary;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace InvoiceDesk;

internal sealed class Engine : IDisposable
{
    private Process? process;
    private readonly SemaphoreSlim serial = new(1);
    private readonly object writes = new();
    private bool disposed;
    public IProgress<string>? Progress { get; init; }
    public bool Native => process != null && Path.GetFileName(process.StartInfo.FileName) == "invoice-core.exe";

    private Process Start()
    {
        var legacy = Path.Combine(AppContext.BaseDirectory, "engine", "invoice-engine.exe");
        var native = Path.Combine(AppContext.BaseDirectory, "engine", "invoice-core.exe");
        var useRust = !string.Equals(Environment.GetEnvironmentVariable("INVOICE_ENGINE"),
            "python", StringComparison.OrdinalIgnoreCase);
        var path = useRust && File.Exists(native) ? native : legacy;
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
            native = Path.Combine(root.FullName, "engine", "target", "release", "invoice-core.exe");
            if (useRust && File.Exists(native)) info.FileName = native;
            else
            {
                info.FileName = Path.Combine(root.FullName, ".venv", "Scripts", "python.exe");
                info.ArgumentList.Add("-X"); info.ArgumentList.Add("utf8");
                info.ArgumentList.Add(Path.Combine(root.FullName, "desktop_worker.py"));
            }
        }
        return Process.Start(info) ?? throw new IOException("无法启动发票处理引擎");
    }

    // A preview can be several MB. Keep pipe reads and JSON parsing off the UI thread.
    public Task<JsonObject> Call(object request) => Task.Run(() => Exchange(request));

    public Task<JsonObject> Image(string path, int page) =>
        Task.Run(() => Exchange(new { op="image", path, page }, new { op="image_binary", path, page }));

    private static async Task<JsonObject> ReadImage(Stream output)
    {
        var header = new byte[8];
        await output.ReadExactlyAsync(header);
        var pages = BinaryPrimitives.ReadInt32LittleEndian(header);
        var length = BinaryPrimitives.ReadInt32LittleEndian(header.AsSpan(4));
        if (pages < 0 || length is < 1 or > 33554432) throw new IOException("预览数据格式错误");
        var bytes = new byte[length];
        await output.ReadExactlyAsync(bytes);
        if (pages == 0) throw new InvalidOperationException(Encoding.UTF8.GetString(bytes));
        return new JsonObject { ["pages"]=pages, ["png"]=JsonValue.Create(bytes) };
    }

    private async Task<JsonObject> Exchange(object request, object? imageRequest = null)
    {
        await serial.WaitAsync();
        try
        {
            Process current;
            bool binary;
            lock (writes)
            {
                ObjectDisposedException.ThrowIf(disposed, this);
                if (process?.HasExited == true) Reset();
                current = process ??= Start();
                binary = imageRequest != null && Path.GetFileName(current.StartInfo.FileName) == "invoice-core.exe";
                current.StandardInput.WriteLine(JsonSerializer.Serialize(binary ? imageRequest : request));
            }
            if (binary) return await ReadImage(current.StandardOutput.BaseStream);
            while (await current.StandardOutput.ReadLineAsync() is { } line)
            {
                var message = JsonNode.Parse(line)!.AsObject();
                if (message["error"] is { } error) throw new InvalidOperationException(error.ToString());
                if (message["result"] is JsonObject result) return result;
                Progress?.Report(message.Str("progress"));
            }
            throw new IOException("发票处理引擎已退出，请重新打开项目。");
        }
        catch (Exception ex) when (ex is IOException or JsonException)
        {
            // Never replay a write after losing its response.
            lock (writes) Reset();
            throw new IOException("发票处理引擎连接中断，请重新打开项目核对草稿。", ex);
        }
        finally { serial.Release(); }
    }

    public void Cancel()
    {
        lock (writes)
        {
            try { if (process?.HasExited == false) process.StandardInput.WriteLine("{\"op\":\"cancel\"}"); }
            catch (IOException) { } // Exchange handles a broken pipe.
        }
    }
    private void Reset()
    {
        try { process?.StandardInput.Close(); }
        catch (IOException) { }
        process?.Dispose();
        process = null;
    }
    public void Dispose()
    {
        lock (writes) { disposed = true; Reset(); }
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
