@echo off
setlocal DisableDelayedExpansion
call "%~dp0run.bat" %*
set "stock_exit=%errorlevel%"
pause >nul
exit /b %stock_exit%
