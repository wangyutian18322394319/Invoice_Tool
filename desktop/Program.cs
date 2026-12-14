using Avalonia;
using Avalonia.Controls.ApplicationLifetimes;
using Avalonia.Styling;
using FluentAvalonia.Styling;
using System.Threading;

namespace InvoiceDesk;

internal static class Program
{
    [STAThread]
    public static void Main(string[] args)
    {
        if (args is ["--invoice-excel-server"])
        {
            Environment.ExitCode = ExcelBridge.Serve();
            return;
        }
        if (args is ["--invoice-excel"])
        {
            Environment.ExitCode = ExcelBridge.Run();
            return;
        }
        using var mutex = new Mutex(true, @"Local\InvoiceDeskFluent", out var first);
        if (first) AppBuilder.Configure<DeskApp>().UsePlatformDetect().StartWithClassicDesktopLifetime(args);
    }
}

public sealed class DeskApp : Application
{
    public override void Initialize()
    {
        RequestedThemeVariant = ThemeVariant.Light;
        Styles.Add(new FluentAvaloniaTheme { PreferSystemTheme = false,
            PreferUserAccentColor = false, CustomAccentColor = Avalonia.Media.Color.Parse(DeskWindow.AccentBlue) });
    }

    public override void OnFrameworkInitializationCompleted()
    {
        if (ApplicationLifetime is IClassicDesktopStyleApplicationLifetime desktop)
            desktop.MainWindow = new DeskWindow(desktop.Args?.FirstOrDefault());
        base.OnFrameworkInitializationCompleted();
    }
}
