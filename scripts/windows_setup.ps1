# Threads Studio Pro — 1-Click Automated Windows 10/11 Setup & Desktop Shortcut Creator
param(
    [switch]$NoLaunch
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$RootDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location -LiteralPath $RootDir

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "   THREADS STUDIO PRO - CAI DAT TU DONG TREN WINDOWS" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "Thu muc goc: $RootDir`n"

function Find-RealPython {
    $candidates = @(
        @("py", "-3.11"),
        @("py", "-3.12"),
        @("py", "-3.13"),
        @("py", "-3.14"),
        @("py", "-3.10"),
        @("py", "-3"),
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
            if ($LASTEXITCODE -eq 0 -and $ver -match "^3\.(1[0-9]|[2-9]\d)$") {
                return @{ Cmd = $cmd; Arg = $arg; Version = $ver }
            }
        } catch {}
    }
    # Check standard per-user Python install paths
    $localPys = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue |
        Sort-Object FullName -Descending
    foreach ($py in $localPys) {
        try {
            $ver = & $py.FullName -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
            if ($LASTEXITCODE -eq 0 -and $ver -match "^3\.(1[0-9]|[2-9]\d)$") {
                return @{ Cmd = $py.FullName; Arg = ""; Version = $ver }
            }
        } catch {}
    }
    return $null
}

function Test-RealStandaloneBinary {
    param(
        [string]$Path,
        [long]$MinBytes = 10MB
    )
    if (-not (Test-Path -LiteralPath $Path)) { return $false }
    $item = Get-Item -LiteralPath $Path -ErrorAction SilentlyContinue
    return ($null -ne $item -and -not $item.PSIsContainer -and $item.Length -gt $MinBytes)
}

function Resolve-RealLocalBinary {
    param(
        [string]$ExeName,
        [long]$MinBytes = 10MB
    )
    # 1. Check command on PATH and resolve symlinks / reparse points
    $cmdInfo = Get-Command $ExeName -ErrorAction SilentlyContinue
    if ($cmdInfo -and $cmdInfo.Source) {
        $src = $cmdInfo.Source
        $item = Get-Item -LiteralPath $src -ErrorAction SilentlyContinue
        $resolvedPath = $src
        if ($item -and $item.Target) {
            $targetVal = @($item.Target)[0]
            if ($targetVal) {
                if ([System.IO.Path]::IsPathRooted($targetVal)) {
                    $resolvedPath = $targetVal
                } else {
                    $resolvedPath = Join-Path $item.DirectoryName $targetVal
                }
            }
        }
        if (Test-RealStandaloneBinary -Path $resolvedPath -MinBytes $MinBytes) {
            return (Resolve-Path -LiteralPath $resolvedPath).Path
        }
    }

    # 2. Resolve real binary inside WinGet Packages (avoids tiny WinGet Links shims)
    $wgRoot = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Packages"
    if (Test-Path -LiteralPath $wgRoot) {
        $wgFound = Get-ChildItem -Path (Join-Path $wgRoot "*\*\bin\$ExeName") -ErrorAction SilentlyContinue |
            Where-Object { $_.Length -gt $MinBytes } |
            Sort-Object Length -Descending |
            Select-Object -First 1
        if (-not $wgFound) {
            $wgFound = Get-ChildItem -LiteralPath $wgRoot -Directory -Filter "*FFmpeg*" -ErrorAction SilentlyContinue |
                ForEach-Object { Get-ChildItem -LiteralPath $_.FullName -Recurse -Filter $ExeName -ErrorAction SilentlyContinue } |
                Where-Object { $_.Length -gt $MinBytes } |
                Sort-Object Length -Descending |
                Select-Object -First 1
        }
        if ($wgFound) {
            return $wgFound.FullName
        }
    }

    return $null
}

# 1. Ensure Python 3.10+
Write-Host "[1/5] Kiem tra Python 3.10+ ..." -ForegroundColor Yellow
$PyInfo = Find-RealPython
if (-not $PyInfo) {
    Write-Host "  -> May chua co Python. Dang tu dong cai Python 3.11 qua WinGet..." -ForegroundColor Magenta
    & winget install -e --id Python.Python.3.11 --scope user --accept-package-agreements --accept-source-agreements
    if ($LASTEXITCODE -ne 0) {
        throw "[LOI] Cai dat Python qua WinGet that bai (exit code: $LASTEXITCODE). Hay tai Python 3.11+ tai https://www.python.org/downloads/ (nho tich Add Python to PATH)."
    }
    $env:PATH = [System.Environment]::GetEnvironmentVariable("Path", "User") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "Machine")
    $PyInfo = Find-RealPython
    if (-not $PyInfo) {
        throw "[LOI] Khong tim thay Python 3.10+ sau khi cai. Hay tai Python 3.11+ tai https://www.python.org/downloads/ (nho tich Add Python to PATH)."
    }
}
Write-Host "  -> Da san sang Python $($PyInfo.Version)" -ForegroundColor Green

# 2. Ensure Portable FFmpeg & FFprobe in .\bin (always real standalone >10MB binaries)
Write-Host "`n[2/5] Kiem tra FFmpeg & FFprobe portable trong bin\ ..." -ForegroundColor Yellow
$BinDir = Join-Path $RootDir "bin"
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
$LocalFFmpeg = Join-Path $BinDir "ffmpeg.exe"
$LocalFFprobe = Join-Path $BinDir "ffprobe.exe"

if ((Test-RealStandaloneBinary $LocalFFmpeg) -and (Test-RealStandaloneBinary $LocalFFprobe)) {
    Write-Host "  -> Da co san FFmpeg & FFprobe portable trong thu muc bin\" -ForegroundColor Green
} else {
    $RealFF = Resolve-RealLocalBinary -ExeName "ffmpeg.exe"
    $RealFP = Resolve-RealLocalBinary -ExeName "ffprobe.exe"
    if ($RealFF -and $RealFP) {
        Write-Host "  -> Tim thay FFmpeg doc lap tren may, dang sao chep vao bin\ ..." -ForegroundColor Cyan
        Copy-Item -LiteralPath $RealFF -Destination $LocalFFmpeg -Force
        Copy-Item -LiteralPath $RealFP -Destination $LocalFFprobe -Force
        Write-Host "  -> Da sao chep xong FFmpeg & FFprobe vao bin\" -ForegroundColor Green
    } else {
        Write-Host "  -> Dang tai FFmpeg portable (BtbN Win64 GPL) thang vao thu muc bin\ ..." -ForegroundColor Magenta
        $ZipTmp = Join-Path $BinDir "ffmpeg_win64.zip"
        $ExtractTmp = Join-Path $BinDir "_ff_extract"
        $FfUrl = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"
        try {
            & curl.exe -fL --retry 3 -o $ZipTmp $FfUrl
            if ($LASTEXITCODE -ne 0) {
                throw "[LOI] Tai FFmpeg portable that bai (curl exit code: $LASTEXITCODE). Vui long kiem tra ket noi mang."
            }
            if (Test-Path -LiteralPath $ExtractTmp) {
                Remove-Item -LiteralPath $ExtractTmp -Recurse -Force
            }
            Expand-Archive -LiteralPath $ZipTmp -DestinationPath $ExtractTmp -Force
            $FoundFF = Get-ChildItem -LiteralPath $ExtractTmp -Recurse -Filter "ffmpeg.exe" |
                Sort-Object Length -Descending | Select-Object -First 1
            $FoundFP = Get-ChildItem -LiteralPath $ExtractTmp -Recurse -Filter "ffprobe.exe" |
                Sort-Object Length -Descending | Select-Object -First 1
            if (-not $FoundFF -or -not $FoundFP) {
                throw "[LOI] Khong tim thay ffmpeg.exe hoac ffprobe.exe trong goi FFmpeg da tai ve."
            }
            Copy-Item -LiteralPath $FoundFF.FullName -Destination $LocalFFmpeg -Force
            Copy-Item -LiteralPath $FoundFP.FullName -Destination $LocalFFprobe -Force
            Write-Host "  -> Da cai xong FFmpeg & FFprobe portable vao bin\" -ForegroundColor Green
        } finally {
            Remove-Item -LiteralPath $ZipTmp -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $ExtractTmp -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    if (-not ((Test-RealStandaloneBinary $LocalFFmpeg) -and (Test-RealStandaloneBinary $LocalFFprobe))) {
        throw "[LOI] File bin\ffmpeg.exe hoac bin\ffprobe.exe khong hop le (yeu cau ban doc lap >10MB)."
    }
}

# 3. Create Windows Virtual Environment & Install Dependencies
Write-Host "`n[3/5] Khoi tao moi truong .venv va cai thu vien AI Voice / UI ..." -ForegroundColor Yellow
$VenvDir = Join-Path $RootDir ".venv"
$VenvPy = Join-Path $RootDir ".venv\Scripts\python.exe"
$VenvPyw = Join-Path $RootDir ".venv\Scripts\pythonw.exe"

# Recreate .venv if it doesn't exist or was copied over from macOS/Linux
if (-not (Test-Path -LiteralPath $VenvPy)) {
    if (Test-Path -LiteralPath $VenvDir) {
        Remove-Item -LiteralPath $VenvDir -Recurse -Force
    }
    if ($PyInfo.Arg) {
        & $PyInfo.Cmd $PyInfo.Arg -m venv $VenvDir
    } else {
        & $PyInfo.Cmd -m venv $VenvDir
    }
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $VenvPy)) {
        throw "[LOI] Tao moi truong ao .venv that bai (exit code: $LASTEXITCODE)."
    }
}

& $VenvPy -m pip install --upgrade pip wheel --quiet
if ($LASTEXITCODE -ne 0) {
    throw "[LOI] Cap nhat pip/wheel that bai (exit code: $LASTEXITCODE)."
}
& $VenvPy -m pip install -r (Join-Path $RootDir "requirements.txt")
if ($LASTEXITCODE -ne 0) {
    throw "[LOI] Cai dat cac thu vien trong requirements.txt that bai (exit code: $LASTEXITCODE)."
}
& $VenvPy -m pip install -e $RootDir --no-deps
if ($LASTEXITCODE -ne 0) {
    throw "[LOI] Cai dat goi threadstudio (-e .) that bai (exit code: $LASTEXITCODE)."
}

# 4. Install Playwright Chromium for Threads URL Scraping
Write-Host "`n[4/5] Cai dat nhan trinh duyet Chromium (de cao link Threads) ..." -ForegroundColor Yellow
& $VenvPy -m playwright install chromium
if ($LASTEXITCODE -ne 0) {
    throw "[LOI] Cai dat nhan trinh duyet Playwright Chromium that bai (exit code: $LASTEXITCODE). Vui long kiem tra mang va chay lai."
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
if (Test-Path -LiteralPath $IconPath) {
    $Shortcut.IconLocation = "$IconPath,0"
}
$Shortcut.Save()

Write-Host "`n============================================================" -ForegroundColor Green
Write-Host "  HOAN TAT 100%! DA TAO ICON NGOAI MAN HINH DESKTOP WINDOWS!" -ForegroundColor Green
Write-Host "  -> Bieu tuong Desktop: $ShortcutPath" -ForegroundColor Green
if (-not $NoLaunch) {
    Write-Host "  -> Dang mo Threads Studio Pro ngay bay gio..." -ForegroundColor Green
}
Write-Host "============================================================`n" -ForegroundColor Green

if (-not $NoLaunch) {
    Start-Process -FilePath $VenvPyw -ArgumentList "`"$RunScript`"" -WorkingDirectory $RootDir
}
