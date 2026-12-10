@echo off
setlocal enabledelayedexpansion

echo ======================================================================
echo   UNIVERSAL MONITORING AUTOMATION ENGINE
echo ======================================================================
echo.

if "%~1"=="" (
    echo [INFO] Running monitoring on current directory: %CD%
    python auto_monitoring.py --apply
) else if "%~1"=="--all" (
    echo [INFO] Applying monitoring to ALL projects in workspace...
    python auto_monitoring.py --all --apply
) else (
    echo [INFO] Applying monitoring to project: %~1
    python auto_monitoring.py "%~1" --apply
)

echo.
echo ======================================================================
echo Monitoring is Live!
echo   Universal Dashboard: http://localhost:3000/d/universal-app-dashboard/universal-multi-app-production-dashboard
echo   Prometheus Targets:  http://localhost:9090/targets
echo ======================================================================
pause
