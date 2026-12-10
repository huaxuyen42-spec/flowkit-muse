@echo off
setlocal
chcp 65001 >nul 2>&1
title FlowKit Launcher

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

if not exist "%ROOT%\.venv\Scripts\python.exe" (
    echo [ERROR] Khong tim thay moi truong Python tai:
    echo         "%ROOT%\.venv\Scripts\python.exe"
    echo.
    echo Hay chay setup.ps1 truoc khi mo FlowKit:
    echo   powershell -ExecutionPolicy Bypass -File "%ROOT%\setup.ps1"
    echo.
    if not defined FLOWKIT_NO_PAUSE pause
    exit /b 1
)

"%ROOT%\.venv\Scripts\python.exe" "%ROOT%\scripts\launch_flowkit.py" %*
set "EXIT_CODE=%ERRORLEVEL%"
if not "%EXIT_CODE%"=="0" (
    echo.
    echo [ERROR] Khong the khoi dong FlowKit. Ma loi: %EXIT_CODE%
    if not defined FLOWKIT_NO_PAUSE pause
    exit /b %EXIT_CODE%
)

endlocal
exit /b 0
