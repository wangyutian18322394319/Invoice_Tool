using Avalonia;
using Avalonia.Controls;
using Avalonia.Controls.Primitives;
using Avalonia.Input;
using Avalonia.Layout;
using Avalonia.Media;
using Avalonia.Media.Imaging;

namespace InvoiceDesk;

internal sealed class DocumentView : Grid
{
    private readonly Engine engine;
    private readonly Image image = new() { Stretch=Stretch.Uniform, HorizontalAlignment=HorizontalAlignment.Center };
    private readonly ScrollViewer scroll = new() {
        HorizontalScrollBarVisibility = ScrollBarVisibility.Auto,
        VerticalScrollBarVisibility = ScrollBarVisibility.Auto
    };
    private readonly TextBlock label = new() { VerticalAlignment=VerticalAlignment.Center };
    private readonly Button previous = new() { Content="‹", MinWidth=32 };
    private readonly Button next = new() { Content="›", MinWidth=32 };
    private readonly Button reset = new() { Content="适合窗口" };
    private readonly TextBlock percentage = new() { VerticalAlignment=VerticalAlignment.Center };
    private int? pendingPage;
    private string path;
    private int page, pages, generation;
    private double zoom;
    public event Action<double>? ZoomChanged;
    private bool attached, loading;
    private Bitmap? bitmap;

    public DocumentView(Engine engine,string path,double initialZoom=1)
    {
        this.engine=engine;this.path=path;zoom=initialZoom; RowDefinitions=new RowDefinitions("Auto,*");
        percentage.Text = zoom.ToString("0%");
        Children.Add(DeskWindow.Row(previous,label,next,percentage,reset));
        ToolTip.SetTip(percentage,"相对于适合窗口的大小。Ctrl＋滚轮缩放，滚轮上下浏览。");
        ToolTip.SetTip(previous,"上一页"); ToolTip.SetTip(next,"下一页");
        ToolTip.SetTip(scroll,"滚轮上下滚动，按住 Ctrl 并滚动滚轮可缩放");
        scroll.Content=image; scroll.Background=Brush.Parse("#EAF1FB");Grid.SetRow(scroll,1);Children.Add(scroll);
        previous.Click+=(_,_)=>{if(page>0){page--;Reload();}};
        next.Click+=(_,_)=>{if(page+1<pages){page++;Reload();}};
        reset.Click+=(_,_)=>{SetZoom(1);scroll.Offset=default;};
        scroll.AddHandler(PointerWheelChangedEvent,(_,e)=>{
            if(bitmap==null || !e.KeyModifiers.HasFlag(KeyModifiers.Control) || e.Delta.Y==0)return;
            SetZoom(Math.Clamp(zoom*Math.Pow(1.16,e.Delta.Y),0.5,5));e.Handled=true;
        },Avalonia.Interactivity.RoutingStrategies.Tunnel);
        scroll.SizeChanged+=(_,_)=>SizeImage();
        AttachedToVisualTree+=(_,_)=>{attached=true;Reload();};
        DetachedFromVisualTree+=(_,_)=>{attached=false;generation++;Clear();};
    }
    public void SetSource(string value)
    {
        if(path==value)return;path=value;page=0;pendingPage=null;SetZoom(1);Reload();
    }
    public void ShowSourcePage(int number)
    {
        if (path == "" || number < 1) return;
        if (pages == 0) { pendingPage = number; return; }
        if (number > pages) { label.Text = $"记录页码 {number} 超出原件 {pages} 页"; return; }
        if (page == number - 1) return;
        page = number - 1;
        Reload();
    }
    private void SetZoom(double value)
    {
        if (value == zoom) return;
        zoom = value;
        percentage.Text = zoom.ToString("0%");
        SizeImage();
        ZoomChanged?.Invoke(value);
    }
    private void Clear(){image.Source=null;bitmap?.Dispose();bitmap=null;}
    private void Reload()
    {
        generation++;Clear();pages=0;previous.IsEnabled=next.IsEnabled=false;
        label.Text=path==""?"暂无预览":"读取中…";scroll.Offset=default;
        if(attached && path!="" && !loading)_=LoadLatest();
    }
    private async Task LoadLatest()
    {
        loading=true;
        try {
            while(attached && path!=""){
                int request=generation;
                await Task.Delay(55);
                if(request!=generation)continue;
                try {
                    var result=await engine.Image(path,page);
                    if(request!=generation)continue;
                    var loaded=await Task.Run(()=>{
                        var png=result["png"]?.GetValue<byte[]>() ?? Convert.FromBase64String(result.Str("data"));
                        using var stream=new MemoryStream(png);
                        return new Bitmap(stream);
                    });
                    if(request!=generation){loaded.Dispose();continue;}
                    bitmap=loaded;image.Source=bitmap;pages=(int?)result["pages"]??0;
                    label.Text=$"{page+1} / {pages}";previous.IsEnabled=page>0;next.IsEnabled=page+1<pages;SizeImage();
                    if (pendingPage is int requested)
                    {
                        pendingPage = null;
                        ShowSourcePage(requested);
                        if (request != generation) continue;
                    }
                } catch(Exception ex){if(request!=generation)continue;label.Text="预览失败";ToolTip.SetTip(label,ex.Message);}
                break;
            }
        } finally {loading=false;}
    }
    private void SizeImage()
    {
        if(bitmap==null||scroll.Bounds.Width<1||scroll.Bounds.Height<1)return;
        var size=bitmap.PixelSize;
        double scale=Math.Min(Math.Max(1,scroll.Bounds.Width-18)/size.Width,Math.Max(1,scroll.Bounds.Height-18)/size.Height)*zoom;
        image.Width=size.Width*scale;image.Height=size.Height*scale;
    }
}
