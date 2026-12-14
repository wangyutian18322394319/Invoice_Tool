using System.Diagnostics;
using System.IO.Compression;
using System.Text.Json.Nodes;
using Avalonia.Controls;
using Avalonia.Layout;
using FluentAvalonia.UI.Controls;

namespace InvoiceDesk;

public sealed partial class DeskWindow
{
    private static string UserDirectory => Path.GetDirectoryName(RecentPath)!;
    private static string SeenPath => Path.Combine(UserDirectory, "guide-seen");
    private static string TrialParent => Path.Combine(UserDirectory, "试用工程");
    private static string DefaultTrial => Path.Combine(TrialParent, "脱敏采购实例-PDF");
    private bool IsTrial => project is not null && string.Equals(
        Path.GetDirectoryName(project.Str("root")), TrialParent, StringComparison.OrdinalIgnoreCase);

    private sealed record Lesson(string Goal, string Instructions, string Tip, string Exercise);

    private static readonly Lesson[] Lessons = {
        new("把报销单和发票放进同一个项目",
            "在首页点“新建项目”，选位置并命名。用“导入报销单”选择学校报销单 PDF，用“选择发票”或“导入文件夹”加入发票 PDF。报销单按票号匹配发票，可用“修改字段”补日期、项目编号或票号。",
            "“移出项目”可移除选中的发票。顶部可切换项目、更换验收单模板；Ctrl+S 保存项目。再次打开项目会恢复自动保存的草稿。",
            "点击“选择发票”，选中芯片.pdf 和电线电缆.pdf。导入后应出现两张待识别发票。"),
        new("让每一行材料都有识别结果",
            "识别自己的 PDF 前，在 DeepSeek 开放平台创建 API Key。打开“识别设置”，核对地址 https://api.deepseek.com 和模型 deepseek-flash，将密钥粘贴到“API 密钥”并保存。再点“识别全部待处理”或多选后点“识别所选”。",
            "商家另附发票 XML 时，也可直接导入 XML，在本地读取。PDF 识别失败时先看该票的状态，再检查文件和识别设置，选中该票重试。报销单字段提取不完整时，也可在第一步使用“图像识别”。",
            "点击顶部“识别设置”查看填写示例，或跳过演示。再点“识别全部待处理”。练习使用本地示例结果，无需密钥。"),
        new("对照原件，逐票确认",
            "筛选“待核对”，点击问题可选中对应明细并跳到原页。对照票面和明细差额，必要时用“编辑明细”“新增明细”“删除明细”或“票面信息”修正。确认当前票后继续下一张，最后点“完成核对”。",
            "滚轮上下浏览，Ctrl＋滚轮缩放，“适合窗口”恢复整页。切到下一张会保留缩放比例。识别覆盖有疑问时，先检查全部页面，再填写核对备注。",
            "芯片票为 100 个、165 元。线缆票缺少数量，点击数量问题，按原票把数量补为 100。保存后确认两张票，“待核对”应为 0 张。"),
        new("按报销单分组，核对共用付款",
            "顶部选择报销单，左侧多选发票后可加入或移出本报销单。用“导入付款记录”添加图片或 PDF。选中左右两侧记录，看清新增和已有关联数，再点“关联所选发票”。选错可“解除关联”。",
            "点击发票或凭证查看原件和整组金额。缺少付款金额时会显示已知小计。也可用“识别付款记录”调用已配置的 API，核对建议后再确认所选关联。",
            "275 元示例付款等待关联。选中两张发票和这份付款，应显示新增 2 组、已有 0 组。确认关联后，发票合计与实付合计均为 275 元，差额为 0。"),
        new("检查验收单的打印效果",
            "在“单据预览”选择报销单，点“生成本组预览”或“预览全部”。逐页查看材料、含税单价、合计及分页。试用工程和标准模板无需安装 Excel。自定义模板使用本机 Excel 生成。",
            "发现问题可以返回前面的步骤修正。修改明细、模板或关联后，请重新生成预览，再进入“生成文件”。",
            "生成本组预览，核对芯片 100 个、电线电缆 100 米。含税单价分别为每个 1.65 元、每米 1.10 元，总额为 275 元。"),
        new("生成完整报销册并找到文件",
            "点“生成本组报销册”或“生成全部”，完成后点“打开输出目录”。每组文件包含验收单 XLSX、验收单 PDF、完整报销册 PDF 和明细追溯记录。再次导出会创建新目录。",
            "完整报销册依次装入报销单、验收单、发票及对应凭证。每张发票都需要可装订的原始 PDF 和已关联的付款凭证。",
            "打开完整报销册，找到两张示例发票。共用的 275 元付款凭证只在最后出现一次。可在顶部“使用教程”重看任一章节。")
    };

    private async Task FirstUse()
    {
        if (File.Exists(SeenPath)) return;
        try
        {
            await OpenTrial();
            await ShowGuide(firstUse: true);
        }
        catch (Exception ex)
        {
            await Notice("首次使用引导", "可在顶部“使用教程”重新打开练习。\n" + ex.Message);
        }
    }

    private async Task OpenTrial(bool fresh = false)
    {
        var destination = fresh
            ? Path.Combine(TrialParent, "练习副本-" + Guid.NewGuid().ToString("N")[..8])
            : DefaultTrial;
        if (!File.Exists(Path.Combine(destination, "project.json")))
            await Task.Run(() => InstallTrial(destination));
        await Open(destination);
    }

    private static void InstallTrial(string destination)
    {
        Directory.CreateDirectory(TrialParent);
        var staging = Path.Combine(TrialParent, ".install-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(staging);
        try
        {
            using var resource = typeof(DeskWindow).Assembly.GetManifestResourceStream("InvoiceDesk.Trial.zip")
                ?? throw new FileNotFoundException("缺少试用工程素材。");
            ZipFile.ExtractToDirectory(resource, staging);
            var manifest = Path.Combine(staging, "project.json");
            var seed = JsonNode.Parse(File.ReadAllText(manifest))!.AsObject();
            string Installed(JsonNode? path) => Path.GetFullPath(Path.Combine(destination, (string)path!));
            seed["template"] = Installed(seed["template"]);
            foreach (var invoice in seed.Rows("invoices"))
            {
                var sources = invoice["sources"]!.AsArray();
                for (int i = 0; i < sources.Count; i++) sources[i] = Installed(sources[i]);
            }
            foreach (var record in seed.Rows("reimbursement_forms").Concat(seed.Rows("payment_records")))
                record["source"] = Installed(record["source"]);
            File.WriteAllText(manifest, seed.ToJsonString());
            Directory.Move(staging, destination);
        }
        finally
        {
            if (Directory.Exists(staging)) Directory.Delete(staging, recursive: true);
        }
    }

    private async Task ShowGuide(bool firstUse = false)
    {
        if(firstUse)
        {
            await StartTour();
            if(Guiding) File.WriteAllText(SeenPath, "1");
            return;
        }
        var choice=new ContentDialog {
            Title="使用教程",
            PrimaryButtonText=IsTrial?"继续操作引导":"打开引导练习",
            SecondaryButtonText=IsTrial?"从头练习":"", CloseButtonText="关闭"
        };
        var reference=ActionButton("查看功能手册",()=>{ choice.Hide(); return Task.CompletedTask; });
        bool manual=false;
        reference.Click+=(_,_)=>manual=true;
        choice.Content=Column(Label("在试用工程里跟随蓝框操作。每完成一项，窗口下方会显示下一项任务。"),reference);
        var result=await choice.ShowAsync(this);
        if(manual){ await ShowReference(); return; }
        if(result==ContentDialogResult.Primary) await StartTour();
        if(result==ContentDialogResult.Secondary) await StartTour(true);
    }

    private async Task ShowReference()
    {
        var topic = new ComboBox { ItemsSource = Titles, SelectedIndex = project == null ? 0 : step,
            HorizontalAlignment = HorizontalAlignment.Stretch };
        var article = Column();
        var previous = new Button { Content = "上一节" };
        var next = new Button { Content = "下一节" };
        void Display()
        {
            int index = topic.SelectedIndex;
            if (index < 0) return;
            var lesson = Lessons[index];
            article.Children.Clear();
            article.Children.Add(Label(lesson.Goal, 18, true));
            article.Children.Add(Label(lesson.Instructions));
            article.Children.Add(Label(lesson.Tip));
            article.Children.Add(Card(Column(Label("在试用工程中练习", 14, true), Label(lesson.Exercise))));
            previous.IsEnabled = index > 0;
            next.IsEnabled = index + 1 < Lessons.Length;
        }
        previous.Click += (_, _) => topic.SelectedIndex--;
        next.Click += (_, _) => topic.SelectedIndex++;
        topic.SelectionChanged += (_, _) => Display();
        Display();
        var dialog = new ContentDialog {
            Title = "功能手册",
            Content = Column(topic, new ScrollViewer { Content = article, MaxHeight = 325 }, Row(previous, next)),
            CloseButtonText = "关闭"
        };
        await dialog.ShowAsync(this);
    }
}
