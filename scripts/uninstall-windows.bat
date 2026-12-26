@echo off
:: Mnemostroma - Windows Uninstaller Launcher
:: Double-click this file to uninstall Mnemostroma.
:: Requires administrator rights to delete Windows SCM service.

title Mnemostroma Uninstaller
color 0C
echo.
echo  ==========================================
echo    Mnemostroma - Uninstaller
echo  ==========================================
echo.

:: Check for admin rights
net session >nul 2>&1
if %errorLevel% neq 0 (
    echo  ERROR: Administrator privileges are required to uninstall the Windows service.
    echo  Please right-click this file and choose "Run as administrator".
    echo.
    pause
    exit /b 1
)

set PURGE_ARG=
if "%1"=="--purge" set PURGE_ARG=-Purge
if "%1"=="/purge" set PURGE_ARG=-Purge

echo  Downloading uninstaller, please wait...
echo.

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "Invoke-WebRequest -Uri 'https://raw.githubusercontent.com/GG-QandV/mnemostroma/main/scripts/uninstall-windows.ps1' -OutFile '%TEMP%\mnemo-uninstall.ps1'"

if %ERRORLEVEL% NEQ 0 (
    echo.
    echo  ERROR: Download failed. Check your internet connection.
    echo.
    pause
    exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%TEMP%\mnemo-uninstall.ps1" %PURGE_ARG%

if %ERRORLEVEL% NEQ 0 (
    echo.
    echo  NOT FULLY REMOVED. See the error above.
    echo.
    pause
    exit /b 1
)

echo.
echo  ==========================================
echo  Done. You can close this window.
echo  ==========================================
echo.
pause
