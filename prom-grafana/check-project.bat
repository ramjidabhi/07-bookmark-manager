@echo off
REM Verify metrics flow app -> Prometheus -> Grafana dashboard. Usage: check-project.bat "C:\path\to\project" [--traffic 20]
if "%~1"=="" (
    echo Usage: check-project.bat "C:\path\to\your\project" [--traffic 20]
    exit /b 2
)
python "%~dp0monitoring_cli.py" project check %*
pause
