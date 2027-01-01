@echo off
chcp 65001 >nul
setlocal
set "VBS_PATH=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\KasuganoSoraQQBot.vbs"
if exist "%VBS_PATH%" goto :do_del
echo.
echo 当前未检测到开机自启项，无需取消。
echo.
pause
exit /b 0

:do_del
del /f /q "%VBS_PATH%"
if exist "%VBS_PATH%" goto :del_err
echo.
echo 已取消开机静默后台自启！
echo.
pause
exit /b 0

:del_err
echo.
echo [错误] 删除开机自启项失败，请检查文件是否被占用或安全软件拦截。
echo.
pause
exit /b 1
