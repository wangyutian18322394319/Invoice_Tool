using Avalonia;
using Avalonia.Controls;
using Avalonia.Controls.Primitives;
using Avalonia.Layout;
using Avalonia.Media;
using Avalonia.Styling;
using FluentAvalonia.UI.Controls;

namespace InvoiceDesk;

public sealed partial class DeskWindow
{
    private bool tourActive;
    private bool apiExampleSeen;
    private HashSet<string> practiceHashes = new();
    private bool Guiding => tourActive && IsTrial;
    private Control? tourTarget;
    private Button? tourNext;
    private TextBlock? tourText;
    private string? tourReady;

    private void SetTourTask(Control? target, string instruction, bool ready = false)
    {
        if (!Guiding || tourText == null) return;
        tourTarget?.Classes.Remove("tour-target");
        tourReady = ready ? instruction : null;
        tourTarget = ready ? tourNext : target;
        tourTarget?.Classes.Add("tour-target");
        tourText.Text = instruction;
        if (tourNext != null) tourNext.IsEnabled = ready && Gate(step+1) == null;
    }

    private void AddTourStyle()
    {
        var style = new Style(s => s.Is<TemplatedControl>().Class("tour-target"));
        style.Setters.Add(new Setter(TemplatedControl.BorderBrushProperty, Brush.Parse(AccentBlue)));
        style.Setters.Add(new Setter(TemplatedControl.BorderThicknessProperty, new Thickness(3)));
        Styles.Add(style);
    }

    private void ContinueToRecognition()
    {
        apiExampleSeen = true;
        settingsButton.Classes.Remove("tour-target");
        Render();
    }

    private async Task ShowApiExample()
    {
        var key = new TextBox { IsReadOnly = true, Watermark = "在这里粘贴自己的 DeepSeek API Key" };
        key.Classes.Add("tour-target");
        var example = new ContentDialog {
            Title = "DeepSeek 识别设置示例",
            Content = Column(
                Label("首次识别自己的 PDF 前，去 DeepSeek 开放平台创建并复制 API Key。"),
                Label("退出引导后，打开顶部“识别设置”，核对以下两项。", 13),
                Label("API 地址", 13, true),
                new TextBox { IsReadOnly = true, Text = "https://api.deepseek.com" },
                Label("模型名称", 13, true),
                new TextBox { IsReadOnly = true, Text = "deepseek-flash" },
                Label("API 密钥", 13, true), key,
                Label("粘贴密钥后点“保存”。本次练习只演示填写位置，使用本地示例结果。", 13)),
            CloseButtonText = "知道了，继续练习"
        };
        await example.ShowAsync(this);
        if (Guiding && step == 1 && !apiExampleSeen) ContinueToRecognition();
    }

    private Border TourBar()
    {
        var grid = new Grid { ColumnDefinitions = new ColumnDefinitions("*,Auto"), ColumnSpacing = 12 };
        Add(grid,Column(Label($"操作引导　{step+1} / 6　{Titles[step]}", 13, true), tourText!),0);
        Add(grid,ActionButton("退出引导", () => { tourActive=false; Render(); return Task.CompletedTask; }),0,1);
        return Card(grid);
    }

    private async Task StartTour(bool fresh=false)
    {
        if (!IsTrial || fresh || !File.Exists(Path.Combine(project!.Str("root"), "示例识别结果.json")))
            await OpenTrial(fresh);
        if (!IsTrial) return;
        var catalog=Path.Combine(project!.Str("root"), "示例识别结果.json");
        practiceHashes=System.Text.Json.Nodes.JsonNode.Parse(await File.ReadAllTextAsync(catalog))!.AsObject()
            .Select(entry=>entry.Key).ToHashSet(StringComparer.OrdinalIgnoreCase);
        apiExampleSeen=false;
        tourActive=true;
        Render();
    }
}

