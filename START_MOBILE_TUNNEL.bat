@echo off
echo ============================================
echo MediScan AI - Mobile App (Tunnel Mode)
echo ============================================
echo.
echo Starting Expo with TUNNEL mode...
echo This mode works even if WiFi/LAN has issues.
echo.
echo NOTE: Tunnel mode is slower but more reliable.
echo Wait for QR code to appear (may take 30-60 seconds).
echo.
echo ============================================
cd /d "d:\Medical Mobile APP\apps\mobile"
npx expo start --tunnel --clear
pause
