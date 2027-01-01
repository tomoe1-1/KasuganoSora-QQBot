@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "PY="
if exist "%~dp0runtime\python\python.exe" set "PY=%~dp0runtime\python\python.exe"
if not defined PY if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not defined PY goto :find_py
goto :do_install

:find_py
for /f "delims=" %%i in ('where python 2^>nul') do (
    echo "%%i" | findstr /I "WindowsApps" >nul || (
        if not defined PY set "PY=%%i"
    )
)

:do_install
if not defined PY goto :no_py
"%PY%" "%~dp0scripts\web_panel.py" --install-autostart
if errorlevel 1 goto :err_write

echo.
echo 已注册开机静默后台自启！
echo   下次电脑开机时，将在后台静默自动启动：
echo   设置面板 ^(http://127.0.0.1:8765^) + 内置 NapCatQQ + 春日野穹机器人（无黑框窗口）。
echo   如需取消，请双击「取消开机后台自启.bat」。
echo.
pause
exit /b 0

:no_py
echo 未找到内置 python.exe，无法注册开机自启。
echo 请确认已完整解压部署包（runtime\python\）。
pause
exit /b 1

:err_write
echo 写入开机自启脚本失败，请检查权限或安全软件拦截。
pause
exit /b 1
