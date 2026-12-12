param(
    [string]$ReleaseDirectory = (Join-Path (Split-Path $PSScriptRoot -Parent) '发票整理工具_Rust版'),
    [switch]$IncludeLegacy,
    [string]$PdfiumDirectory
)
$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    $env:PYTHONUTF8 = '1'
    $dotnet = 'dotnet'
    $localSdk = Join-Path $env:LOCALAPPDATA 'InvoiceDev/dotnet8/dotnet.exe'
    if (Test-Path -LiteralPath $localSdk) { $dotnet = $localSdk }
    & cargo build --release --locked --manifest-path engine/Cargo.toml
    if ($LASTEXITCODE) { throw 'Rust 引擎编译失败' }
    & $dotnet publish desktop -c Release -r win-x64 --self-contained true -o $ReleaseDirectory
    if ($LASTEXITCODE) { throw 'Avalonia 前端编译失败' }
    $engine = Join-Path $ReleaseDirectory 'engine'
    New-Item -ItemType Directory $engine -Force | Out-Null
    Copy-Item -LiteralPath 'engine/target/release/invoice-core.exe' -Destination $engine -Force
    if (!$PdfiumDirectory) {
        $PdfiumDirectory = & .\.venv\Scripts\python.exe -c 'from pathlib import Path; import pypdfium2_raw as r; print(Path(r.__file__).parent)'
        if ($LASTEXITCODE) { throw '缺少 PDFium，请安装开发依赖或指定 -PdfiumDirectory' }
    }
    $version = Get-Content -LiteralPath (Join-Path $PdfiumDirectory 'version.json') -Raw | ConvertFrom-Json
    if ($version.build -ne 7891) { throw '请使用匹配的 PDFium 7891（pypdfium2 5.10.1）' }
    $licenses = Join-Path $PdfiumDirectory 'licenses'
    if (!(Test-Path -LiteralPath $licenses)) {
        $licenses = Join-Path (Split-Path $PdfiumDirectory -Parent) 'pypdfium2-5.10.1.dist-info/licenses'
    }
    foreach ($file in @('pdfium.dll','version.json')) {
        $from = Join-Path $PdfiumDirectory $file
        Copy-Item -LiteralPath $from -Destination $engine -Force
        Copy-Item -LiteralPath $from -Destination 'engine/target/release/' -Force
    }
    $notices = Join-Path $engine 'licenses'
    New-Item -ItemType Directory $notices -Force | Out-Null
    Get-ChildItem -LiteralPath $licenses | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination $notices -Recurse -Force
    }
    Copy-Item -LiteralPath README.md -Destination (Join-Path $ReleaseDirectory '使用说明.md') -Force
    if (!$IncludeLegacy) { return }
    $template = (Resolve-Path 'data/public/验收单.xls').Path
    $exclude = @('tkinter','numpy','scipy','torch','matplotlib','pandas','tensorflow','IPython','pytest','pygame') |
        ForEach-Object { '--exclude-module'; $_ }
    & .\.venv\Scripts\python.exe -m PyInstaller --noconfirm --onedir --console --name invoice-engine --distpath dist_native_engine --workpath build_native_engine --specpath build_native_engine --add-data "$template;." --collect-all pypdfium2_raw --hidden-import win32timezone @exclude desktop_worker.py
    if ($LASTEXITCODE) { throw '后台引擎打包失败' }
    Get-ChildItem -LiteralPath 'dist_native_engine/invoice-engine' | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination $engine -Recurse -Force
    }
    Copy-Item -LiteralPath 'engine/legacy.cmd' -Destination (Join-Path $ReleaseDirectory '使用旧引擎.cmd') -Force
} finally { Pop-Location }
