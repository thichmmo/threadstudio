@echo off
title Threads Studio Pro - Dong Goi Ra File EXE Doc Lap
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\windows_build_exe.ps1"
pause
