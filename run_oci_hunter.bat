@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul

if not exist ".venv\Scripts\python.exe" (
    echo.
    echo [ERROR] The Python environment was not found.
    echo Run this once in PowerShell inside this folder:
    echo     python -m venv .venv
    echo     .\.venv\Scripts\python.exe -m pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)

if not exist ".env" (
    echo.
    echo [ERROR] The .env file was not found.
    echo Copy .env.example to .env and fill in your values.
    echo.
    pause
    exit /b 1
)

echo Starting OCI Hunter. Leave this window open while it runs.
echo To stop safely, press Ctrl+C or close this window.
echo.
".venv\Scripts\python.exe" "oci_hunter.py"
set "EXITCODE=%ERRORLEVEL%"

echo.
echo OCI Hunter stopped with exit code %EXITCODE%.
echo Check oci_hunter.log and your Telegram messages for details.
echo.
pause
exit /b %EXITCODE%
