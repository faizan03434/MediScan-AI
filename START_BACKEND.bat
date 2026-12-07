@echo off
echo ============================================
echo Starting MediScan Backend API
echo ============================================
cd /d "d:\Medical Mobile APP\backend\MediScan.API"
echo.
echo Checking database...
if exist mediscan_dev.db (
    echo ✓ Database found: mediscan_dev.db
) else (
    echo ℹ Database will be auto-created on first run
)
echo.
echo Starting API server on http://localhost:5000
echo Press Ctrl+C to stop
echo ============================================
dotnet run
