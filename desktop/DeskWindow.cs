using Avalonia;
using Avalonia.Animation;
using Avalonia.Controls;
using Avalonia.Controls.Primitives;
using Avalonia.Controls.Templates;
using Avalonia.Input;
using Avalonia.Layout;
using Avalonia.Media;
using Avalonia.Platform.Storage;
using FluentAvalonia.UI.Controls;
using FluentAvalonia.UI.Windowing;
using Avalonia.Styling;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace InvoiceDesk;

public sealed partial class DeskWindow : AppWindow
{
    private readonly Engine engine;
    private readonly Engine images = new();
    private readonly NavigationView navigation = new() {
        PaneDisplayMode = NavigationViewPaneDisplayMode.Auto, OpenPaneLength = 206,
        IsSettingsVisible = false, IsBackButtonVisible = false, PaneTitle = "报销工作台"
    };
    private readonly TransitioningContentControl content = new() {
        HorizontalContentAlignment = HorizontalAlignment.Stretch, VerticalContentAlignment = VerticalAlignment.Stretch,
        PageTransition = new CrossFade(TimeSpan.FromMilliseconds(125))
    };
    private readonly TextBlock projectTitle = Label("发票整理", 18, true);
    private readonly TextBlock status = Label("就绪", 13);
    private readonly ProgressBar progress = new() { Width=90, IsIndeterminate=true, IsVisible=false };
    private readonly StackPanel commands = Row();
    private readonly Button settingsButton;
    private readonly Button stop;
    private JsonObject? project;
    private int step;
    private bool busy, navigating;
    private string invoiceId = "", formId = "";
    private double reviewZoom = 1;
    private int reviewFilter;
    private string[] groupInvoices = [], groupPayments = [];
    private readonly List<NavigationViewItem> tabs = new();
    private static readonly string[] Titles = { "项目与导入", "识别明细", "核对明细", "发票与付款", "单据预览", "生成文件" };
    private static readonly string[] Hints = {
        "将学校报销单与发票原件归档到同一项目。", "识别发票中的每项材料、数量和金额。",
        "对照原票，逐项确认名称、数量与含税金额。", "选择报销单，核对发票和付款凭证之间的关联。",
        "核对验收单的实际打印分页。", "按报销单生成验收单和完整报销册。" };
    private static readonly string RecentPath = Path.Combine(Environment.GetEnvironmentVariable("LOCALAPPDATA")
        ?? Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
        "InvoiceOrganizer", "recent_projects.json");
    internal const string AccentBlue = "#205CBC";
    private static readonly IBrush Ink = Brush.Parse("#193255");
    private static readonly IBrush Muted = Brush.Parse("#506582");
    private static readonly IBrush Divider = Brush.Parse("#D9E3F2");

    [DllImport("dwmapi.dll")]
    private static extern int DwmSetWindowAttribute(IntPtr window, int attribute, in int value, int size);

    protected override void OnOpened(EventArgs e)
    {
        base.OnOpened(e);
        if (OperatingSystem.IsWindowsVersionAtLeast(10, 0, 22000) && TryGetPlatformHandle() is { } handle)
        {
            const int windowCornerPreference = 33; // DWMWA_WINDOW_CORNER_PREFERENCE
            const int round = 2;                   // DWMWCP_ROUND
            DwmSetWindowAttribute(handle.Handle, windowCornerPreference, round, sizeof(int));
            const int windowBorderColor = 34; // DWMWA_BORDER_COLOR takes a Win32 COLORREF.
            const int white = 0x00FFFFFF;
            DwmSetWindowAttribute(handle.Handle, windowBorderColor, white, sizeof(int));
        }
    }

    public DeskWindow(string? initial)
    {
        engine = new Engine { Progress = new Progress<string>(text => status.Text = text) };
        Title = "发票整理工具";
        Width = 1280; Height = 835; MinWidth = 960; MinHeight = 640;
        FontFamily = new FontFamily("Microsoft YaHei UI, Segoe UI");
        Background = Brushes.White;
        TitleBar.ExtendsContentIntoTitleBar = true;
        TitleBar.Height = 58;
        TitleBar.BackgroundColor = TitleBar.InactiveBackgroundColor = Colors.White;
        TitleBar.ButtonBackgroundColor = Color.Parse("#F1F5FA");
        TitleBar.ButtonForegroundColor = Color.Parse("#38516C");
        TitleBar.ButtonHoverBackgroundColor = Color.Parse("#E4EEFC");
        TitleBar.ButtonHoverForegroundColor = Color.Parse(AccentBlue);
        TitleBar.ButtonPressedBackgroundColor = Color.Parse("#D6E6FC");
        TitleBar.ButtonInactiveBackgroundColor = Color.Parse("#F5F7FA");
        var buttonFace = new Style(s => s.OfType<MinMaxCloseControl>().Template().OfType<Button>().Template().OfType<Border>());
        buttonFace.Setters.Add(new Setter(Border.CornerRadiusProperty, new CornerRadius(8)));
        buttonFace.Setters.Add(new Setter(MarginProperty, new Thickness(3, 13)));
        Styles.Add(buttonFace);
        SetAllowInteractionInTitleBar(commands, true);
        stop = ActionButton("停止任务", () => { engine.Cancel(); return Task.CompletedTask; });
        stop.IsVisible = false;
        var header = new DockPanel { Height = TitleBar.Height, Margin = new Thickness(22, 0, 0, 0) };
        var captionSpace = new Border();
        DockPanel.SetDock(captionSpace, Dock.Right);
        header.Children.Add(captionSpace);
        header.LayoutUpdated += (_, _) => captionSpace.Width = TitleBar.RightInset + 12;
        DockPanel.SetDock(commands, Dock.Right);
        header.Children.Add(commands);
        var identity = Row(new Border { Background = Brush.Parse(AccentBlue), CornerRadius=new CornerRadius(7),
            Padding=new Thickness(9,5), Child=new TextBlock { Text="票", FontWeight=FontWeight.Bold, Foreground=Brushes.White }},
            projectTitle);
        header.Children.Add(identity);
        var footer = Row(progress, stop, status);
        footer.Margin = new Thickness(22,8);
        var grid = new Grid { RowDefinitions = new RowDefinitions("Auto,*,Auto") };
        Add(grid, new Border { Child=header, BorderBrush=Divider, BorderThickness=new Thickness(0,0,0,1) }, 0);
        Add(grid, navigation, 1);
        Add(grid, new Border { Child=footer, BorderBrush=Divider, BorderThickness=new Thickness(0,1,0,0) }, 2);
        Content = grid;
        navigation.Background = Brushes.White;
        navigation.Content = new Border { Background=Brush.Parse("#F5F8FD"), Child=content };
        Symbol[] icons = { Symbol.Folder, Symbol.Find, Symbol.Document, Symbol.Link, Symbol.View, Symbol.Save };
        for (var i=0; i<Titles.Length; i++)
            tabs.Add(new NavigationViewItem { Content=Titles[i], IconSource=new SymbolIconSource { Symbol=icons[i] }});
        navigation.MenuItemsSource = tabs;
        navigation.SelectionChanged += async (_, e) => {
            if (!navigating && !busy && project != null && e.SelectedItem is NavigationViewItem item)
                await Navigate(tabs.IndexOf(item));
        };
        Closing += (_, e) => { if (busy) { e.Cancel=true; status.Text="请先停止当前任务，完成后即可关闭。"; } };
        Closed += (_, _) => { engine.Dispose(); images.Dispose(); };
        KeyDown += async (_, e) => { if (e.Key == Key.S && e.KeyModifiers == KeyModifiers.Control && !busy && project != null)
            { e.Handled = true; await Run(new { op="save" }, "保存项目"); } };
        AddTourStyle();
        settingsButton = ActionButton("识别设置", Settings);
        Home();
        if (!string.IsNullOrWhiteSpace(initial)) Opened += async (_, _) => await Open(initial);
        else Opened += async (_, _) => await FirstUse();
    }

    private static TextBlock Label(string text, double size=14, bool bold=false) => new() {
        Text=text, FontSize=size, Foreground=bold ? Ink : Muted, FontWeight=bold ? FontWeight.SemiBold : FontWeight.Normal,
        VerticalAlignment=VerticalAlignment.Center, TextWrapping=TextWrapping.Wrap
    };
    internal static StackPanel Row(params Control[] children)
    {
        var row = new StackPanel { Orientation=Orientation.Horizontal, Spacing=8, VerticalAlignment=VerticalAlignment.Center };
        foreach (var c in children) row.Children.Add(c);
        return row;
    }
    private static StackPanel Column(params Control[] children)
    {
        var panel = new StackPanel { Spacing=10 };
        foreach (var c in children) panel.Children.Add(c);
        return panel;
    }
    private static void Add(Grid grid, Control c, int row, int col=0)
    { Grid.SetRow(c,row); Grid.SetColumn(c,col); grid.Children.Add(c); }
    private static Border Card(Control child) => new() { Background=Brushes.White, BorderBrush=Divider,
        BorderThickness=new Thickness(1), CornerRadius=new CornerRadius(10), Padding=new Thickness(15), Child=child };
    private Button ActionButton(string text, Func<Task> action, bool primary=false)
    {
        var b = new Button { Content=text, MinHeight=34 };
        if (primary) b.Classes.Add("accent");
        b.Click += async (_, _) => { try { await action(); } catch(Exception ex) { await Notice("操作未完成",ex.Message); } };
        return b;
    }
    private async Task<bool> Dialog(string title, Control body, string accept, string close="取消")
    {
        var d = new ContentDialog { Title=title, Content=body, PrimaryButtonText=accept, CloseButtonText=close,
            DefaultButton=ContentDialogButton.Primary };
        return await d.ShowAsync(this) == ContentDialogResult.Primary;
    }
    private async Task Notice(string title,string text)
    {
        var d = new ContentDialog { Title=title, Content=new ScrollViewer { MaxHeight=360, Content=Label(text) }, CloseButtonText="关闭" };
        await d.ShowAsync(this);
    }
    private static string[] Recent()
    {
        try { return (JsonSerializer.Deserialize<string[]>(File.ReadAllText(RecentPath)) ?? Array.Empty<string>())
            .Where(p => File.Exists(Path.Combine(p,"project.json"))).ToArray(); }
        catch { return Array.Empty<string>(); }
    }
    private void TopCommands()
    {
        commands.Children.Clear();
        settingsButton.Classes.Remove("tour-target");
        if (project != null)
        {
            commands.Children.Add(ActionButton("切换项目", () => { Home(); return Task.CompletedTask; }));
            commands.Children.Add(ActionButton("保存项目", () => Run(new { op="save" },"保存项目")));
            commands.Children.Add(ActionButton("更换模板", ChooseTemplate));
        }
        commands.Children.Add(settingsButton);
        commands.Children.Add(ActionButton("使用教程", () => ShowGuide()));
    }
    private async Task ChooseTemplate()
    {
        var dialog = new ContentDialog {
            Title = "更换验收单模板",
            Content = Label("标准模板由本机直接生成，无需安装 Excel。选择其他自定义模板时，需要 Microsoft Excel 保留原有版式。更换后请重新生成预览。"),
            PrimaryButtonText = "使用标准模板", SecondaryButtonText = "选择文件", CloseButtonText = "取消"
        };
        var result = await dialog.ShowAsync(this);
        if (result == ContentDialogResult.None) return;
        if (result == ContentDialogResult.Primary)
        {
            await Run(new { op="template", path=Path.Combine(AppContext.BaseDirectory,"templates","验收单.xls") }, "使用标准模板");
            return;
        }
        var files = await Pick("选择验收单模板",false,"*.xls","*.xlsx");
        if (files.Length>0) await Run(new {op="template",path=files[0]},"更换模板");
    }

    private void Home()
    {
        tourActive = false; project = null; projectTitle.Text="发票整理"; status.Text="就绪"; TopCommands();
        navigation.IsPaneVisible=false;
        var list=Column();
        foreach(var path in Recent().Take(8))
        {
            var b=ActionButton("",()=>Open(path)); b.HorizontalAlignment=HorizontalAlignment.Stretch;
            b.Content=Column(Label(Path.GetFileName(path),15,true),Label(path,12));
            list.Children.Add(b);
        }
        if(list.Children.Count==0) list.Children.Add(Label("打开过的项目会出现在这里。"));
        var panel=Column(Label("报销项目",32,true),Label("新建项目整理一批发票，或继续上次的核对工作。"),
            Row(ActionButton("新建项目",NewProject,true),ActionButton("打开项目",async () => {
                var path=await Folder("选择已有项目文件夹"); if(path!=null) await Open(path); })),
            new Border { Height=12 },Label("最近项目",19,true),Card(list));
        panel.Margin=new Thickness(40,32); panel.MaxWidth=900; panel.HorizontalAlignment=HorizontalAlignment.Stretch;
        content.Content=new ScrollViewer { Content=panel };
    }
    private async Task<string?> Folder(string title) => (await StorageProvider.OpenFolderPickerAsync(
        new FolderPickerOpenOptions { Title=title })).FirstOrDefault()?.TryGetLocalPath();
    private async Task<string[]> Pick(string title,bool multiple,params string[] patterns) =>
        (await StorageProvider.OpenFilePickerAsync(new FilePickerOpenOptions { Title=title,AllowMultiple=multiple,
            FileTypeFilter=new[] {new FilePickerFileType(title){Patterns=patterns}} }))
        .Select(f=>f.TryGetLocalPath()).OfType<string>().ToArray();
    private async Task NewProject()
    {
        var path=await Folder("选择新项目的父文件夹"); if(path==null)return;
        var name=new TextBox { Watermark="例如：小车竞速赛报销" };
        if(!await Dialog("项目名称",name,"创建")) return;
        var n=name.Text?.Trim();
        if(string.IsNullOrEmpty(n)||n=="."||n==".."||n.IndexOfAny(Path.GetInvalidFileNameChars())>=0)
            throw new ArgumentException("请输入有效的项目文件夹名称。");
        await Open(Path.Combine(path,n),true);
    }
    private async Task Open(string path,bool create=false)
    {
        if(await Run(new {op=create?"create":"open",path},create?"新建项目":"打开项目",true))
        {
            Directory.CreateDirectory(Path.GetDirectoryName(RecentPath)!);
            var recent=Recent().Prepend(project!.Str("root")).Distinct(StringComparer.OrdinalIgnoreCase).Take(12);
            File.WriteAllText(RecentPath+".tmp",JsonSerializer.Serialize(recent));
            File.Move(RecentPath+".tmp",RecentPath,true);
        }
    }
    private async Task<bool> Run(object request,string label,bool opening=false)
    {
        if(busy)return false;
        busy=true; commands.IsEnabled=false; navigation.IsEnabled=false; progress.IsVisible=stop.IsVisible=true;
        status.Text=label+"…";
        try
        {
            var result=await engine.Call(request);
            project=result;
            if(opening) { tourActive=false; invoiceId=formId=""; reviewZoom=1; reviewFilter=0; groupInvoices=[]; groupPayments=[]; }
            var message=result.Str("message");
            status.Text=message.Length>0?message.Split('\n')[0]:result["dirty"]?.GetValue<bool>()==true?"草稿已自动保存":"项目已保存";
            if(opening && result["dirty"]?.GetValue<bool>()==true)status.Text="已恢复自动保存的草稿";
            if(opening && (int?)result["step"] >= 5 && Forms.Any(f=>f.Str("preview")==""))
                status.Text="验收单预览缺失或已过期，请在“单据预览”重新生成。";
            Render();
            if(message.Contains('\n')) await Notice("处理结果",message.Trim());
            return true;
        }
        catch(Exception ex){status.Text=label+"未完成"; await Notice(label+"未完成",ex.Message);return false;}
        finally {busy=false; commands.IsEnabled=navigation.IsEnabled=true; progress.IsVisible=stop.IsVisible=false;}
    }
    private List<JsonObject> Invoices => project!.Rows("invoices");
    private List<JsonObject> Forms => project!.Rows("forms");
    private List<JsonObject> Payments => project!.Rows("payments");
    private string? Gate(int target)
    {
        var inv=Invoices; var forms=Forms;
        if(target==0)return null;
        if(target==2)return inv.Any(i=>i.Str("state")=="recognized")?null:"先识别至少一张发票。";
        if(inv.Count==0||forms.Count==0)return "请先导入学校报销单和发票。";
        if(target>=3 && inv.Any(i=>i.Strings("issues").Length>0))return "请先完成逐票核对。";
        if(target>=4 && (forms.Any(f=>f.Strings("invoice_ids").Length==0) ||
            inv.Any(i=>!forms.Any(f=>f.Strings("invoice_ids").Contains(i.Str("id"))))))return "请先将发票分配到报销单。";
        if(target==5 && forms.Any(f=>f.Str("preview")==""))return "请先为每份报销单生成最新预览。";
        return null;
    }
    private async Task Navigate(int target)
    {
        if(target<0||target>5||target==step||busy)return;
        if(Guiding && target>step && (target!=step+1 || tourReady==null)) { SyncNav(); return; }
        if(target>step && Gate(target) is {} reason) { status.Text=reason; SyncNav(); return; }
        // The invoice data is already in memory. Persist just the active step without
        // rebuilding the document snapshot or flashing a busy bar on every click.
        busy=true;
        commands.IsEnabled=false;
        navigation.IsEnabled=false;
        try
        {
            var result=await engine.Call(new {op="step",step=target+1});
            project!["step"]=(int)result["step"]!;
            project["dirty"]=true;
            Render();
            status.Text="草稿已自动保存";
        }
        catch(Exception ex) { SyncNav(); await Notice("切换步骤未完成",ex.Message); }
        finally { busy=false; commands.IsEnabled=navigation.IsEnabled=true; }
    }
    private void SyncNav()
    {
        navigating=true;
        for(int i=0;i<6;i++) tabs[i].IsEnabled=i<=step||(!Guiding && Gate(i)==null);
        navigation.SelectedItem=tabs[step];
        navigating=false;
    }
    private void Render()
    {
        step=Math.Clamp((int?)project!["step"]-1??0,0,5);
        if(step==5 && Forms.Any(f=>f.Str("preview")==""))step=4;
        navigation.IsPaneVisible=true; SyncNav(); projectTitle.Text=project!.Str("name"); TopCommands();
        var grid=new Grid { Margin=new Thickness(22,18,22,12), RowDefinitions=new RowDefinitions("Auto,*,Auto"), RowSpacing=12 };
        Add(grid,Column(Label(Titles[step],28,true),Label(Hints[step])),0);
        tourText=Guiding ? Label("",14,true) : null; tourNext=null; tourReady=null; tourTarget=null;
        Control body=step switch { 0=>ImportPage(),1=>RecognitionPage(),2=>ReviewPage(),3=>GroupPage(),_=>OutputPage() };
        Add(grid,body,1);
        var footer=new DockPanel();
        if(step<5) {
            var next=ActionButton("下一步 · "+Titles[step+1],()=>Navigate(step+1),true);
            next.IsEnabled=Gate(step+1)==null; DockPanel.SetDock(next,Dock.Right); footer.Children.Add(next);
        }
        footer.Children.Add(Label(step<5?Gate(step+1)??$"第 {step+1} 步，共 6 步":"第 6 步，共 6 步",13));
        if(Guiding)
        {
            tourNext=footer.Children.OfType<Button>().FirstOrDefault();
            if(tourNext!=null)
            {
                tourNext.IsEnabled=tourReady!=null && Gate(step+1)==null;
                if(tourReady!=null) SetTourTask(null,tourReady,true);
            }
            Add(grid,Column(TourBar(),footer),2);
        }
        else Add(grid,footer,2);
        content.Content=grid;
    }
    private async Task Settings()
    {
        if (Guiding)
        {
            await ShowApiExample();
            return;
        }
        var config=await engine.Call(new {op="settings"});
        var url=new TextBox { Text=config.Str("base_url") }; var model=new TextBox{Text=config.Str("model")};
        var key=new TextBox{PasswordChar='●',Watermark="留空沿用已有密钥"};
        var remember=new CheckBox{Content="在此设备上加密保存密钥",IsChecked=(bool?)config["remember"]};
        if(!await Dialog("识别设置",Column(Label("API 地址"),url,Label("模型名称"),model,Label("API 密钥"),key,remember),"保存"))return;
        await engine.Call(new {op="settings",values=new {base_url=url.Text,model=model.Text,api_key=key.Text??"",remember=remember.IsChecked==true}});
        status.Text="识别设置已保存";
    }
}
