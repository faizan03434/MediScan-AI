@echo off
echo ============================================
echo MediScan AI - Mobile App (LAN Mode)
echo ============================================
echo.
echo Starting Expo with LAN mode...
echo This mode uses local network connection.
echo.
echo Make sure:
echo 1. Phone and computer are on SAME WiFi
echo 2. No VPN is running
echo 3. Windows Firewall allows port 8081
echo.
echo ============================================
cd /d "d:\Medical Mobile APP\apps\mobile"
npx expo start --lan --clear
pause
