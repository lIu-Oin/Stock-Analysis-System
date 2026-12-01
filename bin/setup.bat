@echo off
setlocal DisableDelayedExpansion
set "STOCK_ANALYSIS_SETUP_ONLY=1"
call "%~dp0run.bat" %*
exit /b %errorlevel%
