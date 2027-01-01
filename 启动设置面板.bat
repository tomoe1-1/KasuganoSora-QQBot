@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "PY="
if exist "%~dp0runtime\python\python.exe" set "PY=%~dp0runtime\python\python.exe"
if not defined PY if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not defined PY goto :find_sys_py
goto :run_panel

:find_sys_py
for /f "delims=" %%i in ('where python 2^>nul') do (
    echo "%%i" | findstr /I "WindowsApps" >nul || (
        if not defined PY set "PY=%%i"
    )
)

:run_panel
if defined PY goto :do_launch
echo.
echo [错误] 未找到内置 Python ^(runtime\python\python.exe^) 或系统 Python。
echo 请确认已经完整解压整个压缩包（不要直接在压缩包预览窗口里双击），
echo 并且解压目录没有被安全软件拦截删除。
echo.
pause
exit /b 1

:do_launch
echo 正在启动春日野穹设置面板...
echo Python 路径："%PY%"
echo 默认面板地址：http://127.0.0.1:8765 ^(端口被占时将自动顺延^)
echo.
"%PY%" "%~dp0scripts\web_panel.py" --open
if errorlevel 1 goto :on_err
exit /b 0

:on_err
echo.
echo [提示] 面板异常退出（错误码 %errorlevel%），请将上方报错截图发给我排查。
pause
exit /b 1
