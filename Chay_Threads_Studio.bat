@echo off
cd /d "%~dp0"
if exist "%~dp0dist\ThreadsStudioPro\ThreadsStudioPro.exe" (
    start "" "%~dp0dist\ThreadsStudioPro\ThreadsStudioPro.exe"
    exit /b 0
)
if exist "%~dp0ThreadsStudioPro.exe" (
    start "" "%~dp0ThreadsStudioPro.exe"
    exit /b 0
)
if exist "%~dp0.venv\Scripts\pythonw.exe" (
    start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0run_studio.py"
    exit /b 0
)
echo Moi truong chua duoc cai dat. Dang chay 1_Cai_Dat_Windows.bat ...
call "%~dp01_Cai_Dat_Windows.bat"
