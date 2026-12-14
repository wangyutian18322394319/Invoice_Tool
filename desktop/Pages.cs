using Avalonia.Platform.Storage;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Controls.Primitives;
using Avalonia.Controls.Templates;
using Avalonia.Layout;
using Avalonia.Media;
using System.Diagnostics;
using System.Text.Json.Nodes;

namespace InvoiceDesk;

public sealed partial class DeskWindow
{
    private static ListBox List(List<JsonObject> rows, Func<JsonObject,string> title, Func<JsonObject,string> detail,
        string selected="", bool multi=false)
    {
        var box=new ListBox { ItemsSource=rows, SelectionMode=multi?SelectionMode.Multiple|SelectionMode.Toggle:SelectionMode.Single,
            ItemTemplate=new FuncDataTemplate<JsonObject>((r,_)=> {
                // Avalonia clears the item while recycling an off-screen row.
                if (r is null) return null;
                var name=Label(title(r),14,true); name.TextWrapping=TextWrapping.NoWrap; name.TextTrimming=TextTrimming.CharacterEllipsis;
                var info=Label(detail(r),12); info.TextWrapping=TextWrapping.NoWrap; info.TextTrimming=TextTrimming.CharacterEllipsis;
                return new StackPanel { Spacing=2,Children={name,info} };
            }) };
        if(!multi || selected!="")box.SelectedItem=rows.FirstOrDefault(r=>r.Str("id")==selected)??rows.FirstOrDefault();
        return box;
    }
    private static JsonObject? Selected(ListBox list)=>list.SelectedItem as JsonObject;
    private static string[] Ids(ListBox list)=>list.SelectedItems?.OfType<JsonObject>().Select(r=>r.Str("id")).ToArray()??Array.Empty<string>();
    private static string Id(ListBox list)=>Selected(list)?.Str("id")??throw new InvalidOperationException("请先选择一条记录。");
    private static string[] RequiredIds(ListBox list)
    {
        var ids=Ids(list);return ids.Length>0?ids:throw new InvalidOperationException("请先选择记录。");
    }
    private static string InvoiceLine(JsonObject i)=>$"{i.Str("number")}   {i.Str("status")}   ¥ {i.Str("total_gross")}";
    private static Grid Section(Control heading, Control body)
    {
        var g=new Grid{RowDefinitions=new RowDefinitions("Auto,*"),RowSpacing=8};
        Add(g,heading,0);Add(g,body,1);return g;
    }
    private static Grid Split(Control left,Control right,string widths="*,*")
    {
        var g=new Grid{ColumnDefinitions=new ColumnDefinitions(widths),ColumnSpacing=12};
        Add(g,left,0);Add(g,right,0,1);return g;
    }
    private async Task Import(string kind,bool directory=false)
    {
        string? folder=null; string[] files=Array.Empty<string>();
        if(Guiding && kind=="invoices" && !directory){
            var start=await StorageProvider.TryGetFolderFromPathAsync(Path.Combine(project!.Str("root"),"练习素材","待导入发票"));
            var selected=await StorageProvider.OpenFilePickerAsync(new Avalonia.Platform.Storage.FilePickerOpenOptions {
                Title="选择练习发票 PDF",AllowMultiple=true,SuggestedStartLocation=start,
                FileTypeFilter=new[]{new Avalonia.Platform.Storage.FilePickerFileType("PDF 发票"){Patterns=new[]{"*.pdf"}}}
            });
            files=selected.Select(f=>f.TryGetLocalPath()).OfType<string>().ToArray();
            if(files.Length==0)return;
        }
        else if(directory){folder=await Folder("选择发票文件夹");if(folder==null)return;}
        else {
            string[] patterns=kind=="payments"?new[]{"*.png","*.jpg","*.jpeg","*.webp","*.bmp","*.pdf"}:
                kind=="forms"?new[]{"*.pdf"}:new[]{"*.pdf","*.xml"};
            files=await Pick("选择要导入的文件",true,patterns);if(files.Length==0)return;
        }
        if(Guiding && kind=="invoices"){
            if(folder!=null){files=Directory.GetFiles(folder,"*.pdf");folder=null;}
            foreach(var path in files){
                using var stream=File.OpenRead(path);
                var hash=Convert.ToHexString(await System.Security.Cryptography.SHA256.HashDataAsync(stream));
                if(!practiceHashes.Contains(hash)){await Notice("选择练习发票","请选择配套的芯片.pdf 和电线电缆.pdf。处理自己的发票时可退出引导。");return;}
            }
            files=files.OrderBy(path=>Path.GetFileName(path)=="芯片.pdf"?0:1).ToArray();
        }
        await Run(new {op="import",kind,paths=files,folder},"导入文件");
    }
    private async Task<Dictionary<string,string>?> EditFields(string title,JsonObject source,params (string Key,string Label)[] fields)
    {
        var stack=Column();var boxes=new Dictionary<string,TextBox>();
        foreach(var (key,label) in fields){
            var box=new TextBox{Text=source[key] is JsonArray?string.Join("\n",source.Strings(key)):source.Str(key),
                AcceptsReturn=key=="invoice_numbers",MinHeight=key=="invoice_numbers"?64:32};
            if(Guiding && step==2 && key=="quantity"){ box.Classes.Add("tour-target"); ToolTip.SetTip(box,"按线缆原票填写 100，然后保存"); }
            boxes.Add(key,box);stack.Children.Add(Label(label,13));stack.Children.Add(box);
        }
        return await Dialog(title,new ScrollViewer{MaxHeight=440,MinWidth=330,Content=stack},"保存")
            ?boxes.ToDictionary(k=>k.Key,k=>(k.Value.Text??"").Trim()):null;
    }
    private Control ImportPage()
    {
        var forms=List(Forms,f=>f.Str("name"),f=>$"{f.Str("date")}   已匹配 {f.Strings("invoice_ids").Length} 张");
        var invoices=List(Invoices,i=>i.Str("filename"),InvoiceLine,multi:true);
        var fbar=Row(Label($"学校报销单  {Forms.Count}",16,true),ActionButton("导入报销单",()=>Import("forms"),true),
            ActionButton("修改字段",async()=>{
                var f=Selected(forms)??throw new InvalidOperationException("请先选择报销单。");
                var v=await EditFields("报销单字段",f,("date","报销日期"),("project_code","项目编号"),("invoice_numbers","发票号码（每行一个）"));
                if(v!=null)await Run(new{op="form_fields",id=f.Str("id"),values=new{date=v["date"],project_code=v["project_code"],
                    invoice_numbers=v["invoice_numbers"].Split(new[]{'\n',',','，',' '},StringSplitOptions.RemoveEmptyEntries|StringSplitOptions.TrimEntries)}},"保存字段");
            }),ActionButton("图像识别",async()=>{var id=Id(forms);if(await ConfirmApi())await Run(new{op="form_ocr",id},"识别报销单");}));
        var ibar=Row(Label($"发票  {Invoices.Count}",16,true),ActionButton("选择发票",()=>Import("invoices"),true),
            ActionButton("导入文件夹",()=>Import("invoices",true)),ActionButton("移出项目",async()=>{
                var ids=RequiredIds(invoices);if(await Dialog("移出所选发票",Label($"将 {ids.Length} 张发票移出当前项目？"),"移出"))
                    await Run(new{op="remove",ids},"移出发票");
            }));
        if(Guiding)
        {
            var imported=Invoices.SelectMany(i=>i.Strings("hashes")).ToHashSet(StringComparer.OrdinalIgnoreCase);
            if(practiceHashes.IsSubsetOf(imported)) SetTourTask(null,"两张 PDF 均已导入。点击下一步识别明细。",true);
            else SetTourTask(ibar.Children[1],"点击“选择发票”，在练习文件夹中选中芯片.pdf 和电线电缆.pdf，再点“打开”。");

        }
        var g=new Grid{RowDefinitions=new RowDefinitions("2*,3*"),RowSpacing=10};
        Add(g,Card(Section(fbar,forms)),0);Add(g,Card(Section(ibar,invoices)),1);return g;
    }
    private async Task<bool> ConfirmApi()
    {
        if (Guiding)
        {
            await Notice("本地练习", "报销单和付款凭证已备好，按下方提示继续即可。退出引导后可使用在线识别。");
            return false;
        }
        return await Dialog("使用图像识别",Label("所选单据页面将发送至识别设置中的 API。"),"开始识别");
    }
    private Control RecognitionPage()
    {
        var list=List(Invoices,i=>i.Str("name"),InvoiceLine,multi:true);
        async Task Recognize(string[] ids){
            if(ids.Length==0){await Notice("没有待处理发票","当前项目的发票均已识别。");return;}
            if(!Guiding && Invoices.Any(i=>ids.Contains(i.Str("id")) && i.Str("pdf")!="") && !await ConfirmApi())return;
            await Run(new{op="recognize",ids,practice_pdf=Guiding},"识别发票");
        }
        var recognizeAll=ActionButton("识别全部待处理",()=>Recognize(Invoices.Where(i=>i.Str("state")!="recognized").Select(i=>i.Str("id")).ToArray()),true);
        var actions=Row(recognizeAll,ActionButton("识别所选",()=>Recognize(RequiredIds(list))));
        if(Guiding){
            if(Invoices.Count==2 && Invoices.All(i=>i.Str("state")=="recognized"))
                SetTourTask(null,"两张 PDF 已载入示例明细。点击下一步，对照原件检查数量和金额。",true);
            else if (!apiExampleSeen)
            {
                SetTourTask(settingsButton, "识别自己的 PDF 前，需要在顶部“识别设置”填写 DeepSeek API 密钥。点击查看示例，练习可跳过。");
                actions.Children.Add(ActionButton("跳过设置演示", () => {
                    ContinueToRecognition();
                    return Task.CompletedTask;
                }));
            }
            else SetTourTask(recognizeAll,"点击“识别全部待处理”。这两张练习 PDF 使用预置识别结果，无需 API 密钥。");
        }
        return Card(Section(actions,list));
    }
    private Control ReviewPage()
    {
        var invoices = Invoices;
        bool Pending(JsonObject row) => row.Strings("issues").Length > 0;
        int remaining = invoices.Count(Pending);
        var filter = new ComboBox {
            ItemsSource = new[] { "全部", "待核对", "已核对" }, SelectedIndex = reviewFilter,
            HorizontalAlignment = HorizontalAlignment.Stretch
        };
        var visible = invoices.Where(row => reviewFilter == 0 || Pending(row) == (reviewFilter == 1)).ToList();
        var list=List(visible,i=>i.Str("name"),InvoiceLine,invoiceId);
        var detail=new ContentControl { HorizontalContentAlignment=HorizontalAlignment.Stretch, VerticalContentAlignment=VerticalAlignment.Stretch };
        filter.SelectionChanged += (_, _) => {
            if (filter.SelectedIndex < 0 || reviewFilter == filter.SelectedIndex) return;
            reviewFilter = filter.SelectedIndex;
            Render();
        };
        void Show(){
            var i=Selected(list);
            if(i==null) { SetTourTask(remaining==0?null:filter,remaining==0?"两张票已核对。点击下一步关联付款。":"切换到待核对，选择一张票。",remaining==0); detail.Content=Label("当前筛选下没有发票。"); return; }
            invoiceId=i.Str("id");
            var rows = i.Rows("items");
            var items=List(rows,v=>v.Str("name")+"  "+v.Str("spec")+
                (v.Strings("issues").Length>0?"　·　"+string.Join("；",v.Strings("issues")):""),
                v=>$"{v.Str("quantity")} {v.Str("unit")}    含税单价 {v.Str("unit_price")}    价税合计 {v.Str("gross")}    税额 {v.Str("tax")}");
            var preview = new DocumentView(images, i.Str("pdf"), reviewZoom);
            preview.ZoomChanged += value => reviewZoom = value;
            var problems = Column();
            var rowMessages = new HashSet<string>();
            foreach (var row in rows)
            {
                foreach (string problem in row.Strings("issues"))
                {
                    rowMessages.Add(problem);
                    var button = ActionButton(problem, () => {
                        items.SelectedItem = row;
                        items.ScrollIntoView(row);
                        if (int.TryParse(row.Str("page"), out int page)) preview.ShowSourcePage(page);
                        return Task.CompletedTask;
                    });
                    problems.Children.Add(button);
                }
            }
            foreach (var comparison in i.Rows("comparison"))
            {
                string Value(string key) => comparison[key]?.ToString() ?? "待核实";
                problems.Children.Add(Label($"{comparison.Str("label")}　票面 {Value("face")}　明细 {Value("items")}　差额（票面－明细） {Value("difference")}", 13, true));
            }
            var otherIssues = i.Strings("issues").Where(s => !rowMessages.Contains(s)).ToArray();
            if (otherIssues.Length != 0) problems.Children.Add(Label(string.Join("　·　", otherIssues), 12));
            async Task EditItem(bool add){
                var it=add?new JsonObject{["page"]=1}:Selected(items)??throw new InvalidOperationException("请先选择明细。");
                var v=await EditFields(add?"新增明细":"编辑明细",it,("name","材料名称"),("spec","规格型号"),("unit","单位"),
                    ("quantity","数量"),("net","不含税金额"),("tax","税额"),("gross_amount","折扣含税金额"),("page","页码"));
                if(v!=null)await Run(new{op="item",id=invoiceId,item=it.Str("id"),values=v},"保存明细");
            }
            var confirm=ActionButton(!Pending(i) ? "已核对" : remaining == 1 ? "完成核对" : "确认并核对下一张",async()=>{
                var note=new TextBox{Watermark="核对备注"};
                if((i["complete"]?.GetValue<bool>()!=true||i.Strings("warnings").Length>0)
                    && !await Dialog("记录人工核对结果",Column(Label(string.Join("\n",i.Strings("warnings"))),note),"确认"))return;
                var current=invoiceId;
                int index = invoices.FindIndex(row => row.Str("id") == current);
                invoiceId=invoices.Skip(index+1).Concat(invoices.Take(index)).FirstOrDefault(Pending)?.Str("id")??current;
                if(!await Run(new{op="review",id=current,note=note.Text??""},"确认发票"))invoiceId=current;
            },true);
            confirm.IsEnabled = Pending(i) && i.Str("state") == "recognized";
            var edit=ActionButton("编辑明细",()=>EditItem(false));
            if(Guiding){
                var cable=rows.FirstOrDefault(r=>r.Str("name")=="电线电缆");
                if(cable!=null && (!decimal.TryParse(cable.Str("quantity"),out var qty)||qty!=100)){
                    SetTourTask(edit,"原票上的电线电缆为 100 米。点击“编辑明细”，把数量填为 100，再点“保存”。");
                    confirm.IsEnabled=false;
                }
                else if(Pending(i)) SetTourTask(confirm,"对照原件检查数量和金额，然后点击蓝框确认这张发票。");
                else if(remaining>0) SetTourTask(list,"这张票已核对。请在列表中选择另一张待核对发票。");
                else SetTourTask(null,"两张票已核对。点击下一步关联付款。",true);
            }
            var bar=Actions(confirm,edit,ActionButton("新增明细",()=>EditItem(true)),
            ActionButton("删除明细",async()=>{var item=Id(items);if(await Dialog("删除明细",Label("删除所选材料明细？"),"删除"))
                await Run(new{op="delete_item",id=invoiceId,item},"删除明细");}),
            ActionButton("票面信息",async()=>{
                var v=await EditFields("票面信息",i,("number","发票号码"),("seller","供应商"),("buyer","购买方"),("date","日期"),
                    ("total_net","不含税合计"),("total_tax","税额合计"),("total_gross","价税合计"));
                if(v!=null)await Run(new{op="edit",id=invoiceId,values=v},"保存票面信息");
            }));
            var g=new Grid{RowDefinitions=new RowDefinitions("3*,2*,Auto,Auto"),RowSpacing=6};
            Add(g,preview,0);Add(g,items,1);
            Add(g,new ScrollViewer{MaxHeight=105,Content=problems},2);
            Add(g,bar,3);detail.Content=g;
        }
        list.SelectionChanged+=(_,_)=>Show();Show();
        return Split(Card(Section(Column(Label($"项目发票 · 还剩 {remaining} 张",16,true), filter),list)),Card(detail),"2*,5*");
    }
    private static WrapPanel Actions(params Control[] controls)
    {
        var panel=new WrapPanel(); foreach(var c in controls){c.Margin=new Thickness(0,0,6,4);panel.Children.Add(c);}return panel;
    }
    private ComboBox GroupPicker()
    {
        var f=Forms;var box=new ComboBox{ItemsSource=f,MaxWidth=420,MinWidth=160,
            ItemTemplate=new FuncDataTemplate<JsonObject>((r,_)=>r is null ? null : Label(r.Str("name"),13))};
        box.SelectedItem=f.FirstOrDefault(x=>x.Str("id")==formId)??f.FirstOrDefault();
        formId=(box.SelectedItem as JsonObject)?.Str("id")??"";
        box.SelectionChanged+=(_,_)=>{
            formId=(box.SelectedItem as JsonObject)?.Str("id")??"";
            groupInvoices=[]; groupPayments=[];
            Render();
        };return box;
    }
    private Control GroupPage()
    {
        var picker=GroupPicker();var form=Forms.FirstOrDefault(f=>f.Str("id")==formId);
        var members=form?.Strings("invoice_ids")??Array.Empty<string>();
        var invoices=Invoices; var payments=Payments;
        var inv=List(invoices,i=>i.Str("name"),i=>(members.Contains(i.Str("id"))?"本报销单 · ":"未加入 · ")+InvoiceLine(i),multi:true);
        var pay=List(payments,r=>r.Str("name"),r=>$"已关联 {r.Strings("invoice_ids").Length} 张发票",multi:true);
        foreach(var i in invoices.Where(i=>groupInvoices.Contains(i.Str("id")))) inv.SelectedItems!.Add(i);
        foreach(var r in payments.Where(r=>groupPayments.Contains(r.Str("id")))) pay.SelectedItems!.Add(r);
        var leftPreview=new DocumentView(images,"");var rightPreview=new DocumentView(images,"");
        var association=Label("选择发票或付款记录以查看关联",12);
        var totals=Label("",14,true);
        var groupDetails=new ContentControl { HorizontalContentAlignment=HorizontalAlignment.Stretch };
        var groups=project!.Rows("payment_groups");
        var invoiceById=invoices.ToDictionary(row=>row.Str("id"));
        var recordById=payments.ToDictionary(row=>row.Str("id"));
        int? shownGroup=null;
        string Money(JsonObject row, string key) => row[key] is {} amount ? $"¥ {amount}" : "待核实";
        void ShowPaymentGroup(JsonObject? focus)
        {
            int? index=(int?)focus?["payment_group"];
            if(index==null)
            {
                totals.Text=focus==null?"选择发票或付款记录以核对金额":"该单据尚无付款关联";
                shownGroup=null; groupDetails.Content=null; return;
            }
            if(index==shownGroup)return;
            shownGroup=index;
            var group=groups[index.Value];
            int missing=(int)group["missing"]!;
            totals.Text=$"发票合计 {Money(group,"face")}　　"+
                (missing==0?"实付合计 ":"已知实付小计 ")+Money(group,"subtotal")+
                (missing==0?"":$"（{missing} 份待核实）")+
                $"　　差额（发票－实付） {Money(group,"difference")}";
            var invoiceButtons = new List<Control>();
            foreach(var ident in group.Strings("invoices"))
            {
                var invoice=invoiceById[ident];
                invoiceButtons.Add(ActionButton($"{invoice.Str("number")} · {Money(invoice,"total_gross")}",()=>{
                    leftPreview.SetSource(invoice.Str("pdf"));
                    return Task.CompletedTask;
                }));
            }
            var paymentButtons = new List<Control>();
            foreach(var ident in group.Strings("payments"))
            {
                var record=recordById[ident];
                paymentButtons.Add(ActionButton($"{record.Str("name")} · {Money(record,"amount")}",()=>{
                    rightPreview.SetSource(record.Str("source"));
                    return Task.CompletedTask;
                }));
            }
            groupDetails.Content=Split(Actions(invoiceButtons.ToArray()),Actions(paymentButtons.ToArray()));
        }
        Task Assign(string op)=>Run(new{op,form=formId,ids=RequiredIds(inv)},"更新报销单分组");
        Task Link(string op)=>Run(new{op,records=RequiredIds(pay),ids=RequiredIds(inv)},"更新付款关联");
        async Task Suggest(){
            var records=RequiredIds(pay);if(!await ConfirmApi())return;
            if(!await Run(new{op="suggest",form=formId,records},"识别付款记录"))return;
            var suggestions=project!.Rows("suggestions");
            if(suggestions.Count==0){await Notice("付款识别结果","没有可确认的匹配建议。");return;}
            var panel=Column();var checks=new List<(CheckBox,JsonObject)>();
            foreach(var s in suggestions){
                var record=Payments.First(r=>r.Str("id")==s.Str("record"));
                var invoice=Invoices.First(i=>i.Str("id")==s.Str("invoice"));
                var c=new CheckBox{IsChecked=true,Content=Label(record.Str("name")+" → "+invoice.Str("number")+"\n"+s.Str("reason"),13)};
                panel.Children.Add(c);checks.Add((c,s));
            }
            if(!await Dialog("确认付款关联建议",new ScrollViewer{MaxHeight=370,Content=panel},"确认所选关联"))return;
            var pairs=checks.Where(v=>v.Item1.IsChecked==true)
                .Select(v=>new {record=v.Item2.Str("record"),invoice=v.Item2.Str("invoice")}).ToArray();
            if(pairs.Length==0)return;
            if(engine.Native) await Run(new{op="link_pairs",pairs},"批量关联付款");
            else foreach(var pair in pairs)
                if(!await Run(new{op="link",records=new[]{pair.record},ids=new[]{pair.invoice}},"关联付款"))break;
        }
        Grid Pane(Control title,Control table,Control actions,Control preview){
            var g=new Grid{RowDefinitions=new RowDefinitions("Auto,2*,Auto,3*"),RowSpacing=6};
            Add(g,title,0);Add(g,table,1);Add(g,actions,2);Add(g,preview,3);return g;
        }
        var assign=ActionButton("加入本报销单",()=>Assign("assign"));
        var unassign=ActionButton("移出本报销单",()=>Assign("unassign"));
        var link=ActionButton("关联所选发票",()=>Link("link"),true);
        var unlink=ActionButton("解除关联",()=>Link("unlink"));
        var suggest=ActionButton("识别付款记录",Suggest);
        JsonObject? focusInvoice=Selected(inv), focusPayment=Selected(pay);
        void UpdateSelection(bool paymentFocused=false)
        {
            groupInvoices=Ids(inv); groupPayments=Ids(pay);
            var selectedRecords=payments.Where(r=>groupPayments.Contains(r.Str("id"))).ToList();
            var alreadyLinked=selectedRecords.Sum(r=>r.Strings("invoice_ids").Intersect(groupInvoices).Count());
            assign.IsEnabled=formId!="" && groupInvoices.Except(members).Any();
            unassign.IsEnabled=groupInvoices.Intersect(members).Any();
            link.IsEnabled=alreadyLinked < (long)groupInvoices.Length * groupPayments.Length;
            unlink.IsEnabled=alreadyLinked>0;
            suggest.IsEnabled=groupPayments.Length>0 && members.Length>0;
            var i=focusInvoice; var r=focusPayment;
            if(i!=null && r==null) r=payments.FirstOrDefault(p=>p.Strings("invoice_ids").Contains(i.Str("id")));
            if(r!=null && i==null) i=invoices.FirstOrDefault(p=>r.Strings("invoice_ids").Contains(p.Str("id")));
            leftPreview.SetSource(i?.Str("pdf")??""); rightPreview.SetSource(r?.Str("source")??"");
            association.Text=$"已选 {groupInvoices.Length} 张发票、{groupPayments.Length} 份付款记录";
            long combinations=(long)groupInvoices.Length*groupPayments.Length;
            if(combinations>0)
                association.Text+=$"　·　将新增 {combinations-alreadyLinked} 组，已有 {alreadyLinked} 组";
            if(Guiding){
                var matched=groups.Any(g=>g.Strings("invoices").Length==2 && g.Strings("payments").Length==1
                    && g.Str("difference")=="0.00" && g.Str("subtotal")=="275.00");
                if(matched) SetTourTask(null,"共用凭证已核对，发票与实付均为 275 元。点击下一步。",true);
                else if(groupInvoices.Length!=2) SetTourTask(inv,"在左侧依次点选芯片票和线缆票，将两张都选中。");
                else if(groupPayments.Length!=1) SetTourTask(pay,"在右侧点选 275 元的合并付款凭证。");
                else SetTourTask(link,"核对新增与已有的关联数，点击“关联所选发票”。");
            }
            ShowPaymentGroup(paymentFocused ? focusPayment??focusInvoice : focusInvoice??focusPayment);
        }
        inv.SelectionChanged+=(_,e)=>{focusInvoice=e.AddedItems.OfType<JsonObject>().LastOrDefault()??Selected(inv);UpdateSelection();};
        pay.SelectionChanged+=(_,e)=>{focusPayment=e.AddedItems.OfType<JsonObject>().LastOrDefault()??Selected(pay);UpdateSelection(true);};
        UpdateSelection();
        var left=Card(Pane(Label("发票（可多选）",16,true),inv,Actions(assign,unassign),leftPreview));
        var right=Card(Pane(Label("付款记录（可多选）",16,true),pay,Actions(link,unlink),rightPreview));
        var g=new Grid{RowDefinitions=new RowDefinitions("Auto,*,Auto"),RowSpacing=9};
        Add(g,Actions(picker,ActionButton("导入付款记录",()=>Import("payments")),suggest),0);
        Add(g,Split(left,right),1);
        Add(g,Column(association,totals,new ScrollViewer {MaxHeight=85,Content=groupDetails}),2);
        return g;
    }
    private Control OutputPage()
    {
        var picker=GroupPicker();var preview=step==4;
        Task Generate(bool all)=>Run(new{op=preview?"preview":"export",ids=all?Forms.Select(f=>f.Str("id")).ToArray():new[]{formId}},
            preview?"生成预览":"生成报销册");
        var header=Actions(picker,ActionButton(preview?"生成本组预览":"生成本组报销册",()=>Generate(false),true),
            ActionButton(preview?"预览全部":"生成全部",()=>Generate(true)));
        if(Guiding && preview){
            if(Forms.Any(f=>f.Str("id")==formId && f.Str("preview")!=""))
                SetTourTask(null,"预览已生成。检查两项材料及 275 元合计，再点击下一步。",true);
            else SetTourTask(header.Children[1],"点击“生成本组预览”，检查打印页中的项目编号、明细和合计。");
        }
        if(preview)return Section(header,new DocumentView(images,Forms.FirstOrDefault(f=>f.Str("id")==formId)?.Str("preview")??""));
        header.Children.Add(ActionButton("打开输出目录",()=>{
            Process.Start(new ProcessStartInfo(Path.Combine(project!.Str("root"),"output")){UseShellExecute=true});
            if(Guiding && project!.Rows("exports").Count>0){tourActive=false;Render();status.Text="练习完成。可在输出目录查看完整报销册 PDF。";}
            return Task.CompletedTask;}));
        if(Guiding){
            if(project!.Rows("exports").Count>0) SetTourTask(header.Children[3],"报销册已生成。点击“打开输出目录”找到完整 PDF，完成练习。");
            else SetTourTask(header.Children[1],"点击“生成本组报销册”，等待输出记录出现。");
        }
        var list=List(project!.Rows("exports").AsEnumerable().Reverse().ToList(),e=>e.Str("display_name"),
            e=>$"{e.Str("created")}   {e.Str("rows")} 项   ¥ {e.Str("total")}");
        return Card(Section(header,list));
    }
}
