@echo off
setlocal
chcp 65001 >nul
set "INVOICE_ENGINE=python"
start "" "%~dp0发票整理工具.exe"
endlocal
