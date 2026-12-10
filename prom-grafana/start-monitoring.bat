@echo off
echo ===================================================
echo Starting Prometheus ^& Grafana Stack...
echo ===================================================
if not exist ".env" (
    if exist ".env.example" (
        copy /Y ".env.example" ".env" >nul
    )
)
docker compose up -d
echo.
echo ===================================================
echo Prometheus: http://127.0.0.1:9090
echo Grafana:    http://127.0.0.1:3000
echo ===================================================
pause
