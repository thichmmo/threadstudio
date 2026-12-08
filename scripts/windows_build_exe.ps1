# Threads Studio Pro — Build Standalone Windows .EXE Portable Package via PyInstaller
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$RootDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RootDir

$VenvPy = Join-Path $RootDir ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPy)) {
    Write-Host "Chua co .venv -> Dang chay cai dat moi truong truoc..." -ForegroundColor Yellow
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "windows_setup.ps1")
}

Write-Host "`n[1/4] Cai dat PyInstaller va dong goi ThreadsStudioPro.exe ..." -ForegroundColor Cyan
& $VenvPy -m pip install --upgrade "pyinstaller>=6.6.0" --quiet
& $VenvPy -m PyInstaller --noconfirm --clean (Join-Path $RootDir "ThreadsStudioPro.spec")

$DistApp = Join-Path $RootDir "dist\ThreadsStudioPro"
if (-not (Test-Path (Join-Path $DistApp "ThreadsStudioPro.exe"))) {
    Write-Host "[LOI] Khong tim thay file ThreadsStudioPro.exe sau khi build!" -ForegroundColor Red
    exit 1
}

Write-Host "[2/4] Sao chep kho khoanh/nhac assets\ va FFmpeg portable vao ban EXE ..." -ForegroundColor Cyan
Copy-Item -Path (Join-Path $RootDir "assets") -Destination (Join-Path $DistApp "assets") -Recurse -Force
if (Test-Path (Join-Path $RootDir "bin\ffmpeg.exe")) {
    New-Item -ItemType Directory -Force -Path (Join-Path $DistApp "bin") | Out-Null
    Copy-Item (Join-Path $RootDir "bin\ffmpeg.exe") (Join-Path $DistApp "bin\ffmpeg.exe") -Force
    if (Test-Path (Join-Path $RootDir "bin\ffprobe.exe")) {
        Copy-Item (Join-Path $RootDir "bin\ffprobe.exe") (Join-Path $DistApp "bin\ffprobe.exe") -Force
    }
}

Write-Host "[3/4] Tao file Tao_Shortcut_Ra_Desktop.bat ben trong ban EXE ..." -ForegroundColor Cyan
$ShortcutBat = @'
@echo off
setlocal
set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-ChildItem -Path '%APP_DIR%' -Recurse -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue; $ws = New-Object -ComObject WScript.Shell; $desk = [Environment]::GetFolderPath('Desktop'); $sc = $ws.CreateShortcut((Join-Path $desk 'Threads Studio Pro.lnk')); $sc.TargetPath = '%APP_DIR%\ThreadsStudioPro.exe'; $sc.WorkingDirectory = '%APP_DIR%'; $sc.IconLocation = '%APP_DIR%\ThreadsStudioPro.exe,0'; $sc.Save()"
echo Da tao bieu tuong Threads Studio Pro ngoai Man hinh Desktop!
timeout /t 3
'@
Set-Content -Path (Join-Path $DistApp "Tao_Shortcut_Ra_Desktop.bat") -Value $ShortcutBat -Encoding ASCII

Write-Host "[4/4] Nen thanh goi ThreadsStudioPro-Windows-Portable.zip ..." -ForegroundColor Cyan
$OutZip = Join-Path $RootDir "dist\ThreadsStudioPro-Windows-Portable.zip"
if (Test-Path $OutZip) { Remove-Item -Force $OutZip }
Compress-Archive -Path "$DistApp\*" -DestinationPath $OutZip -Force

Write-Host "`n============================================================" -ForegroundColor Green
Write-Host "  XUAT FILE EXE WINDOWS THANH CONG!" -ForegroundColor Green
Write-Host "  -> File EXE : $DistApp\ThreadsStudioPro.exe" -ForegroundColor Green
Write-Host "  -> File ZIP : $OutZip" -ForegroundColor Green
Write-Host "============================================================`n" -ForegroundColor Green
explorer.exe $DistApp
