@echo off
setlocal
cd /d "%~dp0"
if exist "%~dp0.venv\Scripts\pythonw.exe" (
    start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0run_studio.py"
    exit /b 0
)
if exist "%~dp0dist\ThreadsStudioPro\ThreadsStudioPro.exe" (
    start "" "%~dp0dist\ThreadsStudioPro\ThreadsStudioPro.exe"
    exit /b 0
)
if exist "%~dp0ThreadsStudioPro.exe" (
    start "" "%~dp0ThreadsStudioPro.exe"
    exit /b 0
)
set "SYS_PY="
for /f "delims=" %%P in ('where python 2^>nul') do (
    if not defined SYS_PY (
        echo "%%P" | findstr /i "WindowsApps" >nul
        if errorlevel 1 set "SYS_PY=%%P"
    )
)
if defined SYS_PY goto :run_sys_py
echo Moi truong chua duoc cai dat. Dang chay 1_Cai_Dat_Windows.bat ...
call "%~dp01_Cai_Dat_Windows.bat"
exit /b %errorlevel%

:run_sys_py
"%SYS_PY%" "%~dp0run_studio.py"
exit /b %errorlevel%
