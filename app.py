"""Start the Avalonia desktop app from the historical Python entry point."""
import os
import shutil
import subprocess
import sys
from pathlib import Path


def main():
    root = Path(__file__).resolve().parent
    release = root.parent / "发票整理工具_Avalonia版" / "发票整理工具.exe"
    if release.is_file():
        return subprocess.call([str(release), *sys.argv[1:]])
    local_sdk = Path(os.environ.get("LOCALAPPDATA", "")) / "InvoiceDev/dotnet8/dotnet.exe"
    dotnet = str(local_sdk) if local_sdk.is_file() else shutil.which("dotnet")
    if not dotnet:
        raise SystemExit("请安装 .NET 8 SDK，或直接启动发布目录里的发票整理工具.exe。")
    return subprocess.call([dotnet, "run", "--project", str(root / "desktop"), "--", *sys.argv[1:]])


if __name__ == "__main__":
    sys.exit(main())
