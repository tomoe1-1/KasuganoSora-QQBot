@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "PY="
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not defined PY if exist "%~dp0runtime\python\python.exe" set "PY=%~dp0runtime\python\python.exe"
if not defined PY set "PY=python"

echo 正在构建 Windows 64 位绿色便携部署包（安全脱敏通用版）...
"%PY%" "%~dp0scripts\build_release.py"
set "BUILD_RC=%errorlevel%"
echo.
if not "%BUILD_RC%"=="0" (
    echo [错误] 部署包构建失败（错误码 %BUILD_RC%），请查看上方日志！
    pause
    exit /b %BUILD_RC%
)
pause
exit /b 0
