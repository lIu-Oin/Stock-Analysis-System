@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0package.ps1"
set "package_exit=%errorlevel%"
echo(
if not "%package_exit%"=="0" echo 打包失败，退出码：%package_exit%
echo 按任意键关闭窗口。
pause >nul
exit /b %package_exit%
