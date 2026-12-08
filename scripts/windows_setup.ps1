# Threads Studio Pro — 1-Click Automated Windows 10/11 Setup & Desktop Shortcut Creator
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$RootDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RootDir

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "   THREADS STUDIO PRO - CAI DAT TU DONG TREN WINDOWS" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "Thu muc goc: $RootDir`n"

function Find-RealPython {
    $candidates = @(
        @("py", "-3.11"),
        @("py", "-3.12"),
        @("py", "-3.10"),
        @("python", "")
    )
    foreach ($c in $candidates) {
        $cmd = $c[0]
        $arg = $c[1]
        try {
            $exe = (Get-Command $cmd -ErrorAction SilentlyContinue).Source
            if (-not $exe) { continue }
            if ($exe -like "*WindowsApps\python*") { continue }
            $ver = if ($arg) { & $cmd $arg -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null }
                   else      { & $cmd -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null }
            if ($LASTEXITCODE -eq 0 -and $ver -match "^3\.(10|11|12|13)$") {
                return @{ Cmd = $cmd; Arg = $arg; Version = $ver }
            }
        } catch {}
    }
    # Check standard per-user Python install paths
    $localPy = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python31*\python.exe" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
    if ($localPy) {
        return @{ Cmd = $localPy.FullName; Arg = ""; Version = "3.11+" }
    }
    return $null
}

# 1. Ensure Python 3.10+
Write-Host "[1/5] Kiem tra Python 3.10+ ..." -ForegroundColor Yellow
$PyInfo = Find-RealPython
if (-not $PyInfo) {
    Write-Host "  -> May chua co Python. Dang tu dong cai Python 3.11 qua WinGet..." -ForegroundColor Magenta
    winget install -e --id Python.Python.3.11 --scope user --accept-package-agreements --accept-source-agreements
    $env:PATH = [System.Environment]::GetEnvironmentVariable("Path", "User") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "Machine")
    $PyInfo = Find-RealPython
    if (-not $PyInfo) {
        Write-Host "[LOI] Khong tim thay Python sau khi cai. Hay tai Python 3.11 tai https://www.python.org/downloads/ (nho tich Add Python to PATH)." -ForegroundColor Red
        exit 1
    }
}
Write-Host "  -> Da san sang Python $($PyInfo.Version)" -ForegroundColor Green

# 2. Ensure Portable FFmpeg & FFprobe in .\bin (zero Admin / zero PATH hassle)
Write-Host "`n[2/5] Kiem tra FFmpeg & FFprobe ..." -ForegroundColor Yellow
$BinDir = Join-Path $RootDir "bin"
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
$LocalFFmpeg = Join-Path $BinDir "ffmpeg.exe"
$LocalFFprobe = Join-Path $BinDir "ffprobe.exe"
$SysFFmpeg = Get-Command ffmpeg -ErrorAction SilentlyContinue

if ((Test-Path $LocalFFmpeg) -and (Test-Path $LocalFFprobe)) {
    Write-Host "  -> Da co san FFmpeg portable trong thu muc bin\" -ForegroundColor Green
} elseif ($SysFFmpeg) {
    Write-Host "  -> Da phat hien FFmpeg tren he thong: $($SysFFmpeg.Source)" -ForegroundColor Green
} else {
    Write-Host "  -> Dang tai FFmpeg portable (BtbN Win64) thang vao thu muc bin\ ..." -ForegroundColor Magenta
    $ZipTmp = Join-Path $BinDir "ffmpeg_win64.zip"
    $ExtractTmp = Join-Path $BinDir "_ff_extract"
    $FfUrl = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"
    & curl.exe -L --retry 3 -o $ZipTmp $FfUrl
    if (Test-Path $ExtractTmp) { Remove-Item -Recurse -Force $ExtractTmp }
    Expand-Archive -Path $ZipTmp -DestinationPath $ExtractTmp -Force
    $FoundFF = Get-ChildItem -Path $ExtractTmp -Recurse -Filter "ffmpeg.exe" | Select-Object -First 1
    $FoundFP = Get-ChildItem -Path $ExtractTmp -Recurse -Filter "ffprobe.exe" | Select-Object -First 1
    if ($FoundFF -and $FoundFP) {
        Copy-Item $FoundFF.FullName $LocalFFmpeg -Force
        Copy-Item $FoundFP.FullName $LocalFFprobe -Force
        Write-Host "  -> Da cai xong FFmpeg portable vao bin\ffmpeg.exe" -ForegroundColor Green
    } else {
        Write-Host "  [CANH BAO] Khong giai nen duoc FFmpeg. Thu cai qua winget..." -ForegroundColor Yellow
        winget install -e --id Gyan.FFmpeg --accept-package-agreements --accept-source-agreements
    }
    Remove-Item -Force $ZipTmp -ErrorAction SilentlyContinue
    Remove-Item -Recurse -Force $ExtractTmp -ErrorAction SilentlyContinue
}

# 3. Create Windows Virtual Environment & Install Dependencies
Write-Host "`n[3/5] Khoi tao moi truong .venv va cai thu vien AI Voice / UI ..." -ForegroundColor Yellow
$VenvPy = Join-Path $RootDir ".venv\Scripts\python.exe"
$VenvPyw = Join-Path $RootDir ".venv\Scripts\pythonw.exe"

# Recreate .venv if it doesn't exist or was copied over from macOS/Linux
if (-not (Test-Path $VenvPy)) {
    if (Test-Path (Join-Path $RootDir ".venv")) {
        Remove-Item -Recurse -Force (Join-Path $RootDir ".venv")
    }
    if ($PyInfo.Arg) {
        & $PyInfo.Cmd $PyInfo.Arg -m venv (Join-Path $RootDir ".venv")
    } else {
        & $PyInfo.Cmd -m venv (Join-Path $RootDir ".venv")
    }
}

& $VenvPy -m pip install --upgrade pip wheel --quiet
& $VenvPy -m pip install -r (Join-Path $RootDir "requirements.txt")
& $VenvPy -m pip install -e $RootDir --no-deps

# 4. Install Playwright Chromium for Threads URL Scraping
Write-Host "`n[4/5] Cai dat nhan trinh duyet Chromium (de cao link Threads) ..." -ForegroundColor Yellow
try {
    & $VenvPy -m playwright install chromium
} catch {
    Write-Host "  [Luu y] Bo qua Chromium hoac mang cham — che do Kich ban nhap tay van chay 100%." -ForegroundColor DarkYellow
}

# 5. Create Desktop Shortcut (`Threads Studio Pro.lnk`) with custom Mê Sale Studio icon
Write-Host "`n[5/5] Tao bieu tuong 'Threads Studio Pro' ra ngoai Man hinh chinh (Desktop) ..." -ForegroundColor Yellow
$DesktopDir = [Environment]::GetFolderPath("Desktop")
$ShortcutPath = Join-Path $DesktopDir "Threads Studio Pro.lnk"
$IconPath = Join-Path $RootDir "assets\app_icon.ico"
$RunScript = Join-Path $RootDir "run_studio.py"

$WshShell = New-Object -ComObject WScript.Shell
$Shortcut = $WshShell.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath = $VenvPyw
$Shortcut.Arguments = "`"$RunScript`""
$Shortcut.WorkingDirectory = $RootDir
$Shortcut.Description = "Threads Studio Pro - Tao Video 9:16 Da Luong & Safe-Zone Me Sale"
if (Test-Path $IconPath) {
    $Shortcut.IconLocation = "$IconPath,0"
}
$Shortcut.Save()

Write-Host "`n============================================================" -ForegroundColor Green
Write-Host "  HOAN TAT 100%! DA TAO ICON NGOAI MAN HINH DESKTOP WINDOWS!" -ForegroundColor Green
Write-Host "  -> Bieu tuong Desktop: $ShortcutPath" -ForegroundColor Green
Write-Host "  -> Dang mo Threads Studio Pro ngay bay gio..." -ForegroundColor Green
Write-Host "============================================================`n" -ForegroundColor Green

Start-Process -FilePath $VenvPyw -ArgumentList "`"$RunScript`"" -WorkingDirectory $RootDir
