@echo off
echo ============================================
echo MediScan AI - Starting All Services
echo ============================================
echo.

start "Backend API" cmd /k "cd /d d:\Medical Mobile APP\backend\MediScan.API && dotnet run"
timeout /t 5 >nul

start "AI Server" cmd /k "cd /d d:\Medical Mobile APP\ai-server && .venv\Scripts\Activate.ps1 && python main.py"
timeout /t 5 >nul

start "Admin Dashboard" cmd /k "cd /d d:\Medical Mobile APP\apps\web-admin && npm run dev"
timeout /t 5 >nul

start "Mobile App" cmd /k "cd /d d:\Medical Mobile APP\apps\mobile && npx expo start"

echo.
echo ============================================
echo All services starting...
echo ============================================
echo Backend API:       http://localhost:5000
echo AI Server:         http://localhost:8000
echo Admin Dashboard:   http://localhost:5173
echo Mobile App:        Check Expo terminal for QR code
echo.
echo Database:          backend\MediScan.API\mediscan_dev.db
echo Images:            storage\scans\
echo ============================================
pause
