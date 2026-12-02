@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
set "PYTHON_MANAGER_AUTOMATIC_INSTALL=0"
set "PYLAUNCHER_ALLOW_INSTALL="
pushd "%~dp0.." || (
    echo [错误] 无法打开项目目录。 1>&2
    set "stock_exit=1"
    goto finish
)
set "stock_python=py -3"
%stock_python% -I -c "import sys; sys.exit(not (sys.version_info[:2] >= (3, 11) and sys.prefix == sys.base_prefix))" >nul 2>&1 && goto launch
set "stock_python=py -3.11"
%stock_python% -I -c "import sys; sys.exit(not (sys.version_info[:2] >= (3, 11) and sys.prefix == sys.base_prefix))" >nul 2>&1 && goto launch
set "stock_python=python"
%stock_python% -I -c "import sys; sys.exit(not (sys.version_info[:2] >= (3, 11) and sys.prefix == sys.base_prefix))" >nul 2>&1 && goto launch
echo [错误] 需要 Python 3.11 或更高版本。请安装 64 位 CPython，并启用 Windows Python 启动器或将 python.exe 加入 PATH。 1>&2
echo Python 下载地址：https://www.python.org/downloads/windows/ 1>&2
set "stock_exit=2"
goto leave

:launch
%stock_python% -I -X utf8 "bin\bootstrap.py" %*
set "stock_exit=%errorlevel%"
:leave
popd

:finish
timeout /t 6 /nobreak >nul 2>&1 || powershell.exe -NoProfile -NonInteractive -Command "Start-Sleep -Seconds 6"
exit /b %stock_exit%
