param([string]$ReleaseDirectory = (Join-Path (Split-Path $PSScriptRoot -Parent) '发票整理工具_Avalonia版'))
$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    $env:PYTHONUTF8 = '1'
    $dotnet = 'dotnet'
    $localSdk = Join-Path $env:LOCALAPPDATA 'InvoiceDev/dotnet8/dotnet.exe'
    if (Test-Path -LiteralPath $localSdk) { $dotnet = $localSdk }
    & $dotnet publish desktop -c Release -r win-x64 --self-contained true -o $ReleaseDirectory
    if ($LASTEXITCODE) { throw 'Avalonia 前端编译失败' }
    $template = (Resolve-Path 'data/public/验收单.xls').Path
    $exclude = @('tkinter','numpy','scipy','torch','matplotlib','pandas','tensorflow','IPython','pytest','pygame') |
        ForEach-Object { '--exclude-module'; $_ }
    & .\.venv\Scripts\python.exe -m PyInstaller --noconfirm --onedir --console --name invoice-engine --distpath dist_native_engine --workpath build_native_engine --specpath build_native_engine --add-data "$template;." --collect-all pypdfium2_raw --hidden-import win32timezone @exclude desktop_worker.py
    if ($LASTEXITCODE) { throw '后台引擎打包失败' }
    $engine = Join-Path $ReleaseDirectory 'engine'
    New-Item -ItemType Directory $engine -Force | Out-Null
    Get-ChildItem -LiteralPath 'dist_native_engine/invoice-engine' | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination $engine -Recurse -Force
    }
    Copy-Item -LiteralPath README.md -Destination (Join-Path $ReleaseDirectory '使用说明.md') -Force
} finally { Pop-Location }
