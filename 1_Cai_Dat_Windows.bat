@echo off
title Threads Studio Pro - Cai Dat Tu Dong Tren Windows
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\windows_setup.ps1"
if errorlevel 1 (
    echo.
    echo [!] Co loi xay ra trong qua trinh cai dat. Vui long xem thong bao phia tren.
    pause
)
