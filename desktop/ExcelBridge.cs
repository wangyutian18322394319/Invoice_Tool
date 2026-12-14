using System.Globalization;
using System.Text.Json;
namespace InvoiceDesk;

// Isolated STA for the Windows-only Excel calls. Rust owns the job and its publication.
internal static class ExcelBridge
{
    private record Job(string Template, string Workbook, string Pdf, string Date,
        string Code, string[] Headers, JsonElement[][] Rows, decimal Total);

    // The engine closes stdin after an idle period. Jobs run on this STA only.
    public static int Serve()
    {
        using var input = new StreamReader(Console.OpenStandardInput());
        using var output = new StreamWriter(Console.OpenStandardOutput()) { AutoFlush = true };
        dynamic? app = null;
        try
        {
            app = StartExcel();
            while (input.ReadLine() is { } line)
            {
                var job = JsonSerializer.Deserialize<Job>(line)
                    ?? throw new InvalidDataException("缺少验收单数据");
                Write(job, app);
                output.WriteLine("{\"ok\":true}");
                // Release transient COM proxies between workbooks.
                GC.Collect();
                GC.WaitForPendingFinalizers();
            }
            return 0;
        }
        catch (Exception ex)
        {
            try { output.WriteLine(JsonSerializer.Serialize(new { error = ex.Message })); }
            catch (IOException) { }
            return 1;
        }
        finally { app?.Quit(); }
    }

    public static int Run()
    {
        try
        {
            var job = JsonSerializer.Deserialize<Job>(Console.OpenStandardInput())
                ?? throw new InvalidDataException("缺少验收单数据");
            dynamic app = StartExcel();
            try { Write(job, app); }
            finally { app.Quit(); }
            return 0;
        }
        catch (Exception ex)
        {
            using var output = Console.OpenStandardOutput();
            JsonSerializer.Serialize(output, new { error = ex.Message });
            return 1;
        }
    }

    private static object StartExcel()
    {
        if (!OperatingSystem.IsWindows()) throw new PlatformNotSupportedException();
        var type = Type.GetTypeFromProgID("Excel.Application") ??
            throw new InvalidOperationException("此自定义模板需要 Microsoft Excel。可改用软件自带的标准验收单模板。");
        dynamic app = Activator.CreateInstance(type)!;
        try
        {
            app.Visible = false;
            app.DisplayAlerts = false;
            app.AutomationSecurity = 3;
            app.AskToUpdateLinks = false;
            app.EnableEvents = false;
            app.ScreenUpdating = false;
            return app;
        }
        catch
        {
            app.Quit();
            throw;
        }
    }

    private static void Write(Job job, dynamic app)
    {
        dynamic? book = null;
        try
        {
            book = app.Workbooks.Open(job.Template, UpdateLinks: 0, ReadOnly: true,
                IgnoreReadOnlyRecommended: true, AddToMru: false);
            dynamic sheet = book.Worksheets[1];
            object[,] headers = sheet.Range["A4:F4"].Value2;
            for (int c = 1; c <= 6; ++c)
                if (Convert.ToString(headers[1,c])?.Trim() != job.Headers[c-1])
                    throw new InvalidDataException("第 4 行模板表头不匹配，请检查六列顺序");
            int end = Math.Min(10000, (int)sheet.UsedRange.Rows.Count + (int)sheet.UsedRange.Row - 1);
            if (end < 6 || job.Rows.Length == 0) throw new InvalidDataException("模板或明细为空");
            object[,] labels = sheet.Range[$"A5:A{end}"].Value2;
            int total = 0;
            for (int k = 1; k <= labels.Length; ++k)
            {
                var label = Convert.ToString(labels[k,1]) ?? "";
                if (string.Concat(label.Where(c => !char.IsWhiteSpace(c))) == "合计") { total = k+4; break; }
            }
            if (total < 6) throw new InvalidDataException("模板缺少合计行");
            int last = 4 + job.Rows.Length;
            if (total > 6) sheet.Rows[$"6:{total-1}"].Delete();
            if (last > 5)
            {
                sheet.Rows[$"6:{last}"].Insert();
                sheet.Range["A5:F5"].Copy(sheet.Range[$"A6:F{last}"]);
            }
            app.CutCopyMode = false;
            dynamic data = sheet.Range[$"A5:F{last}"];
            data.ClearContents();
            data.VerticalAlignment = -4108;
            data.ShrinkToFit = false;
            sheet.Range[$"A5:B{last}"].NumberFormat = "@";
            sheet.Range[$"F5:F{last}"].NumberFormat = "@";
            sheet.Range[$"B5:B{last}"].HorizontalAlignment = -4108;
            sheet.Range[$"C5:C{last}"].NumberFormat = "0";
            sheet.Range[$"D5:D{last}"].NumberFormat = "0.0000";
            sheet.Range[$"E5:E{last+1}"].NumberFormat = "0.00";
            sheet.Range[$"C5:E{last+1}"].ShrinkToFit = true;
            var values = new object?[job.Rows.Length,6];
            for (int r = 0; r < job.Rows.Length; r++)
            {
                var line = job.Rows[r];
                for (int c = 0; c < 6; ++c)
                {
                    if (c is 0 or 1 or 5) values[r,c] = line[c].GetString();
                    else if (c == 3)
                    {
                        if (line[c].GetBoolean()) values[r,c] = $"=E{r+5}/C{r+5}";
                    }
                    else if (line[c].ValueKind != JsonValueKind.Null)
                    {
                        var number = decimal.Parse(line[c].GetString()!, CultureInfo.InvariantCulture);
                        values[r,c] = (double)number;
                        if (c == 2 && decimal.Truncate(number) != number)
                            sheet.Cells[r+5,3].NumberFormat = "0.############";
                    }
                }
            }
            data.Value2 = values;
            sheet.Range[$"A5:B{last}"].WrapText = true;
            sheet.Range[$"F5:F{last}"].WrapText = true;
            data.Rows.AutoFit();
            for (int r = 5; r <= last; r++)
            {
                dynamic row = sheet.Rows[r];
                row.RowHeight = Math.Clamp((double)row.RowHeight + 2, 20.25, 409);
            }
            sheet.Cells[last+1,5].Formula = $"=SUM(E5:E{last})";
            sheet.Range["B2:C2"].ClearContents();
            if (job.Date.Length > 0)
            {
                var date = DateTime.ParseExact(job.Date,"yyyy-MM-dd",CultureInfo.InvariantCulture);
                sheet.Range["B2"].Value2 = date.Year;
                sheet.Range["D2"].Value2 = $"年  {date.Month}月";
                sheet.Range["E2"].Value2 = $" {date.Day} 日";
            }
            else
            {
                sheet.Range["D2"].Value2 = "年     月";
                sheet.Range["E2"].Value2 = "     日";
            }
            sheet.Range["A3"].Value2 = "单位名称：";
            sheet.Range["E3:F3"].NumberFormat = "@";
            sheet.Range["E3"].Value2 = job.Code;
            sheet.Range["E3:F3"].Borders[10].LineStyle = 1;
            for (int i = book.Worksheets.Count; i > 1; i--) book.Worksheets[i].Delete();
            SetupPrint(sheet,app,last);
            sheet.Calculate();
            book.SaveAs(job.Workbook, FileFormat: 51);
            sheet.ExportAsFixedFormat(0, job.Pdf, 0, true, false);
            book.Close(false);
            book = null;
            book = app.Workbooks.Open(job.Workbook, UpdateLinks: 0, ReadOnly: true);
            object[,] actual = book.Worksheets[1].Range[$"A5:F{last+1}"].Value2;
            Verify(job,values,actual);
        }
        finally
        {
            book?.Close(false);
        }
    }

    private static void SetupPrint(dynamic sheet, dynamic app, int last)
    {
        for (int r = last+3; r <= last+4; r++)
        {
            string note = Convert.ToString(sheet.Cells[r,1].Value2) ?? "";
            if (note.Length == 0 || app.WorksheetFunction.CountA(sheet.Range[$"B{r}:F{r}"]) > 0) continue;
            dynamic line = sheet.Range[$"A{r}:F{r}"];
            line.Merge();
            line.WrapText = true;
            line.HorizontalAlignment = -4131;
            line.RowHeight = Math.Min(400, Math.Ceiling(note.Length / 35.0) * 18 + 4);
        }
        sheet.ResetAllPageBreaks();
        // Commit all printer settings together before reading the real page breaks.
        app.PrintCommunication = false;
        try
        {
            dynamic layout = sheet.PageSetup;
            layout.PaperSize = 9;
            layout.Orientation = 1;
            layout.PrintArea = "$A$1:$F$" + (last+4);
            layout.PrintTitleRows = "$1:$4";
            layout.PrintTitleColumns = "";
            layout.CenterHorizontally = true;
            layout.Zoom = false;
            layout.FitToPagesWide = 1;
            layout.FitToPagesTall = false;
        }
        finally { app.PrintCommunication = true; }
        dynamic breaks = sheet.HPageBreaks;
        int count = breaks.Count;
        if (count > 0 && breaks[count].Location.Row > last && last > 5)
            breaks.Add(sheet.Rows[Math.Max(5,last-2)]);
    }

    private static void Verify(Job job, object?[,] values, object[,] actual)
    {
        for (int r = 0; r < job.Rows.Length; ++r)
        {
            for (int c = 0; c < 6; ++c)
            {
                object? expected = values[r,c];
                object? value = actual[r+1,c+1];
                bool ok;
                if (c is 0 or 1 or 5) ok = Convert.ToString(expected) == Convert.ToString(value);
                else if (expected == null) ok = value == null;
                else
                {
                    double amount = c == 3 ? (double)values[r,4]! / (double)values[r,2]! : (double)expected;
                    ok = value is double number && Math.Abs(amount-number) < 0.000001;
                }
                if (!ok) throw new InvalidDataException($"重新打开验收单后第 {r+5} 行第 {c+1} 列与原始明细不符");
            }
        }
        if (Math.Abs(Convert.ToDecimal(actual[job.Rows.Length+1,5]) - job.Total) > 0.000001m)
            throw new InvalidDataException("验收单合计金额与原票不一致");
    }
}
