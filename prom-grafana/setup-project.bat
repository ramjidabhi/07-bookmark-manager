@echo off
REM One-shot: requirements -> inject -> register Prometheus target -> Grafana dashboard -> end-to-end check
REM Usage: setup-project.bat "C:\path\to\your\project" [extra options, e.g. --port 8080 --no-inject]
if "%~1"=="" (
    echo Usage: setup-project.bat "C:\path\to\your\project" [options]
    exit /b 2
)
python "%~dp0monitoring_cli.py" project setup %*
echo.
echo Re-check any time with:
echo   python "%~dp0monitoring_cli.py" project check %1 --traffic 20
pause
