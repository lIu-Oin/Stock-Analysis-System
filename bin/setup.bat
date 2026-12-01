@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
set "STOCK_ANALYSIS_SETUP_ONLY=1"
if not exist "%~dp0run.bat" (
    echo [错误] 初始化脚本所在目录中找不到 run.bat。 1>&2
    goto finish
)
call "%~dp0run.bat"
goto finish

:finish
echo.
echo 请手动关闭此窗口退出。
:hold
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -Command "try { [Console]::TreatControlCAsInput = $true } catch {}; while ($true) { Start-Sleep -Seconds 3600 }"
goto hold
