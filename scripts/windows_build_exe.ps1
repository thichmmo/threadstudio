# Threads Studio Pro — Build Standalone Windows .EXE Portable Package via PyInstaller
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$RootDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location -LiteralPath $RootDir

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

$VenvPy = Join-Path $RootDir ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $VenvPy)) {
    Write-Host "Chua co .venv -> Dang chay cai dat moi truong truoc (-NoLaunch)..." -ForegroundColor Yellow
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "windows_setup.ps1") -NoLaunch
    if ($LASTEXITCODE -ne 0) {
        throw "[LOI] Cai dat moi truong truoc khi build that bai (exit code: $LASTEXITCODE)."
    }
}

# Ensure real standalone portable FFmpeg & FFprobe (>10MB) exist in .\bin before building
$BinDir = Join-Path $RootDir "bin"
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
$LocalFFmpeg = Join-Path $BinDir "ffmpeg.exe"
$LocalFFprobe = Join-Path $BinDir "ffprobe.exe"

if (-not ((Test-RealStandaloneBinary $LocalFFmpeg) -and (Test-RealStandaloneBinary $LocalFFprobe))) {
    Write-Host "Chua co FFmpeg/FFprobe portable hop le trong bin\ -> Dang tim hoac tai ve..." -ForegroundColor Yellow
    $RealFF = Resolve-RealLocalBinary -ExeName "ffmpeg.exe"
    $RealFP = Resolve-RealLocalBinary -ExeName "ffprobe.exe"
    if ($RealFF -and $RealFP) {
        Copy-Item -LiteralPath $RealFF -Destination $LocalFFmpeg -Force
        Copy-Item -LiteralPath $RealFP -Destination $LocalFFprobe -Force
    } else {
        $ZipTmp = Join-Path $BinDir "ffmpeg_win64.zip"
        $ExtractTmp = Join-Path $BinDir "_ff_extract"
        $FfUrl = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"
        try {
            & curl.exe -fL --retry 3 -o $ZipTmp $FfUrl
            if ($LASTEXITCODE -ne 0) {
                throw "[LOI] Tai FFmpeg portable that bai (curl exit code: $LASTEXITCODE)."
            }
            if (Test-Path -LiteralPath $ExtractTmp) {
                Remove-Item -LiteralPath $ExtractTmp -Recurse -Force
            }
            Expand-Archive -LiteralPath $ZipTmp -DestinationPath $ExtractTmp -Force
            $FoundFF = Get-ChildItem -LiteralPath $ExtractTmp -Recurse -Filter "ffmpeg.exe" |
                Sort-Object Length -Descending | Select-Object -First 1
            $FoundFP = Get-ChildItem -LiteralPath $ExtractTmp -Recurse -Filter "ffprobe.exe" |
                Sort-Object Length -Descending | Select-Object -First 1
            if ($FoundFF -and $FoundFP) {
                Copy-Item -LiteralPath $FoundFF.FullName -Destination $LocalFFmpeg -Force
                Copy-Item -LiteralPath $FoundFP.FullName -Destination $LocalFFprobe -Force
            }
        } finally {
            Remove-Item -LiteralPath $ZipTmp -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $ExtractTmp -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

if (-not ((Test-RealStandaloneBinary $LocalFFmpeg) -and (Test-RealStandaloneBinary $LocalFFprobe))) {
    throw "[LOI] Thieu FFmpeg/FFprobe portable doc lap (>10MB) trong bin\. Huy build de tranh tao ban EXE loi!"
}

$InitPyPath = Join-Path $RootDir "src\threadstudio\__init__.py"
if (-not (Test-Path -LiteralPath $InitPyPath)) {
    throw "[LOI] Khong tim thay file $InitPyPath de doc phien ban!"
}
$InitPyContent = Get-Content -LiteralPath $InitPyPath -Raw -Encoding UTF8
$VerMatch = [regex]::Match($InitPyContent, '__version__\s*=\s*["'']([^"'']+)["'']')
if (-not $VerMatch.Success) {
    throw "[LOI] Khong doc duoc __version__ trong $InitPyPath!"
}
$AppVersion = $VerMatch.Groups[1].Value.Trim()
$RepoSlug = if (-not [string]::IsNullOrWhiteSpace($env:GITHUB_REPOSITORY)) { $env:GITHUB_REPOSITORY } else { "thichmmo/threadstudio" }

Write-Host "`n[1/5] Cai dat PyInstaller va dong goi ThreadsStudioPro.exe (v$AppVersion) ..." -ForegroundColor Cyan
$env:FLUENT_BLUE_QT_BINDING = "PyQt6"
& $VenvPy -m pip install --upgrade "pyinstaller>=6.6.0" --quiet
if ($LASTEXITCODE -ne 0) {
    throw "[LOI] Cai dat PyInstaller that bai (exit code: $LASTEXITCODE)."
}
& $VenvPy -m PyInstaller --noconfirm --clean (Join-Path $RootDir "ThreadsStudioPro.spec")
if ($LASTEXITCODE -ne 0) {
    throw "[LOI] Dong goi PyInstaller that bai (exit code: $LASTEXITCODE)."
}

$DistApp = Join-Path $RootDir "dist\ThreadsStudioPro"
if (-not (Test-Path -LiteralPath (Join-Path $DistApp "ThreadsStudioPro.exe"))) {
    throw "[LOI] Khong tim thay file ThreadsStudioPro.exe sau khi build!"
}

Write-Host "[2/5] Sao chep kho media assets\, FFmpeg portable va HUONG_DAN_WINDOWS.txt vao ban EXE ..." -ForegroundColor Cyan
Copy-Item -LiteralPath (Join-Path $RootDir "assets") -Destination (Join-Path $DistApp "assets") -Recurse -Force
$DistBin = Join-Path $DistApp "bin"
New-Item -ItemType Directory -Force -Path $DistBin | Out-Null
Copy-Item -LiteralPath $LocalFFmpeg -Destination (Join-Path $DistBin "ffmpeg.exe") -Force
Copy-Item -LiteralPath $LocalFFprobe -Destination (Join-Path $DistBin "ffprobe.exe") -Force
if (-not ((Test-RealStandaloneBinary (Join-Path $DistBin "ffmpeg.exe")) -and (Test-RealStandaloneBinary (Join-Path $DistBin "ffprobe.exe")))) {
    throw "[LOI] Sao chep FFmpeg/FFprobe vao dist\ThreadsStudioPro\bin\ that bai!"
}
Copy-Item -LiteralPath (Join-Path $RootDir "HUONG_DAN_WINDOWS.txt") -Destination (Join-Path $DistApp "HUONG_DAN_WINDOWS.txt") -Force

Write-Host "[3/5] Tao file 1_Tao_Icon_Desktop_Va_Mo_App.bat ben trong ban EXE ..." -ForegroundColor Cyan
$ShortcutBat = @'
@echo off
setlocal
set "APP_DIR=%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$appDir = $env:APP_DIR.TrimEnd('\'); if ($appDir -match '^[A-Za-z]:$') { $appDir += '\' }; Get-ChildItem -LiteralPath $appDir -Recurse -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue; $ws = New-Object -ComObject WScript.Shell; $desk = [Environment]::GetFolderPath('Desktop'); $sc = $ws.CreateShortcut((Join-Path $desk 'Threads Studio Pro.lnk')); $exe = Join-Path $appDir 'ThreadsStudioPro.exe'; $sc.TargetPath = $exe; $sc.WorkingDirectory = $appDir; $sc.IconLocation = ($exe + ',0'); $sc.Save()"
echo Da mo khoa Windows SmartScreen va tao bieu tuong Threads Studio Pro ngoai Desktop!
timeout /t 2 >nul
start "" "%~dp0ThreadsStudioPro.exe"
'@
Set-Content -LiteralPath (Join-Path $DistApp "1_Tao_Icon_Desktop_Va_Mo_App.bat") -Value ($ShortcutBat.Trim()) -Encoding ASCII

Write-Host "[4/5] Nen thanh goi Full Portable ThreadsStudioPro-Windows-x64-Portable.zip ..." -ForegroundColor Cyan
$OutZip = Join-Path $RootDir "dist\ThreadsStudioPro-Windows-x64-Portable.zip"
if (Test-Path -LiteralPath $OutZip) { Remove-Item -LiteralPath $OutZip -Force }
Compress-Archive -Path $DistApp -DestinationPath $OutZip -Force

Write-Host "[5/5] Dong goi OTA Patch nhe (ThreadsStudioPro-OTA-Patch-x64.zip) & tao update-manifest.json ..." -ForegroundColor Cyan
$OtaStageRoot = Join-Path $RootDir "dist\_ota_patch"
$OtaStageApp  = Join-Path $OtaStageRoot "ThreadsStudioPro"
$OtaZip       = Join-Path $RootDir "dist\ThreadsStudioPro-OTA-Patch-x64.zip"
if (Test-Path -LiteralPath $OtaStageRoot) { Remove-Item -LiteralPath $OtaStageRoot -Recurse -Force }
if (Test-Path -LiteralPath $OtaZip) { Remove-Item -LiteralPath $OtaZip -Force }

try {
    New-Item -ItemType Directory -Force -Path $OtaStageApp | Out-Null
    Copy-Item -LiteralPath (Join-Path $DistApp "ThreadsStudioPro.exe") -Destination (Join-Path $OtaStageApp "ThreadsStudioPro.exe") -Force
    Copy-Item -LiteralPath (Join-Path $DistApp "_internal") -Destination (Join-Path $OtaStageApp "_internal") -Recurse -Force

    $OtaAssetsDir = Join-Path $OtaStageApp "assets"
    New-Item -ItemType Directory -Force -Path $OtaAssetsDir | Out-Null
    if (Test-Path -LiteralPath (Join-Path $DistApp "assets\app_icon.ico")) {
        Copy-Item -LiteralPath (Join-Path $DistApp "assets\app_icon.ico") -Destination (Join-Path $OtaAssetsDir "app_icon.ico") -Force
    }
    if (Test-Path -LiteralPath (Join-Path $DistApp "assets\app_icon.png")) {
        Copy-Item -LiteralPath (Join-Path $DistApp "assets\app_icon.png") -Destination (Join-Path $OtaAssetsDir "app_icon.png") -Force
    }
    if (Test-Path -LiteralPath (Join-Path $DistApp "assets\mesale")) {
        Copy-Item -LiteralPath (Join-Path $DistApp "assets\mesale") -Destination (Join-Path $OtaAssetsDir "mesale") -Recurse -Force
    }

    Copy-Item -LiteralPath (Join-Path $DistApp "HUONG_DAN_WINDOWS.txt") -Destination (Join-Path $OtaStageApp "HUONG_DAN_WINDOWS.txt") -Force
    Copy-Item -LiteralPath (Join-Path $DistApp "1_Tao_Icon_Desktop_Va_Mo_App.bat") -Destination (Join-Path $OtaStageApp "1_Tao_Icon_Desktop_Va_Mo_App.bat") -Force

    Compress-Archive -Path $OtaStageApp -DestinationPath $OtaZip -Force
} finally {
    Remove-Item -LiteralPath $OtaStageRoot -Recurse -Force -ErrorAction SilentlyContinue
}

$FullHash = (Get-FileHash -LiteralPath $OutZip -Algorithm SHA256).Hash.ToLowerInvariant()
$FullSize = [int64](Get-Item -LiteralPath $OutZip).Length
$OtaHash  = (Get-FileHash -LiteralPath $OtaZip -Algorithm SHA256).Hash.ToLowerInvariant()
$OtaSize  = [int64](Get-Item -LiteralPath $OtaZip).Length

[string[]]$Changelog = @()
if (Get-Command git -ErrorAction SilentlyContinue) {
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $prevTagOut = @(& git describe --tags --abbrev=0 --exclude "v$AppVersion" 2>$null)
        $prevTag = if ($LASTEXITCODE -eq 0 -and $prevTagOut.Count -gt 0) { "$($prevTagOut[0])".Trim() } else { "" }
        if ([string]::IsNullOrWhiteSpace($prevTag)) {
            $prevTagOut = @(& git describe --tags --abbrev=0 "HEAD~1" 2>$null)
            $prevTag = if ($LASTEXITCODE -eq 0 -and $prevTagOut.Count -gt 0) { "$($prevTagOut[0])".Trim() } else { "" }
        }
        if (-not [string]::IsNullOrWhiteSpace($prevTag)) {
            $rawCommits = & git -c core.quotepath=false log "$prevTag..HEAD" --no-merges --max-count=15 --pretty=format:%s 2>$null
        } else {
            $rawCommits = & git -c core.quotepath=false log -n 10 --no-merges --pretty=format:%s 2>$null
        }
        if ($LASTEXITCODE -eq 0 -and $rawCommits) {
            $Changelog = @(
                $rawCommits |
                    ForEach-Object { $_.Trim() } |
                    Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
                    Select-Object -Unique
            )
        }
    } catch {
        $Changelog = @()
    } finally {
        $ErrorActionPreference = $prevEap
    }
}
if ($Changelog.Count -eq 0) {
    $Changelog = @(
        "Hỗ trợ cập nhật OTA 1-click trực tiếp trong ứng dụng (tải gói vá nhẹ, giữ nguyên FFmpeg & kho media)",
        "Cải thiện hiệu năng render, độ ổn định và trải nghiệm giao diện Threads Studio Pro",
        "Sửa các lỗi nhỏ và tối ưu đóng gói bản Windows Portable x64"
    )
}

$ManifestPath = Join-Path $RootDir "dist\update-manifest.json"
$Manifest = [ordered]@{
    version          = $AppVersion
    tag              = "v$AppVersion"
    published_at     = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    force_update     = $false
    min_patch_from   = "2.2.0"
    changelog        = [string[]]$Changelog
    release_page_url = "https://github.com/$RepoSlug/releases/tag/v$AppVersion"
    ota              = [ordered]@{
        url        = "https://github.com/$RepoSlug/releases/download/v$AppVersion/ThreadsStudioPro-OTA-Patch-x64.zip"
        sha256     = $OtaHash
        size_bytes = $OtaSize
    }
    full             = [ordered]@{
        url        = "https://github.com/$RepoSlug/releases/download/v$AppVersion/ThreadsStudioPro-Windows-x64-Portable.zip"
        sha256     = $FullHash
        size_bytes = $FullSize
    }
}
$ManifestJson = $Manifest | ConvertTo-Json -Depth 6
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($ManifestPath, ($ManifestJson + "`n"), $Utf8NoBom)

$FullMB = [math]::Round($FullSize / 1MB, 2)
$OtaMB  = [math]::Round($OtaSize / 1MB, 2)

Write-Host "`n============================================================" -ForegroundColor Green
Write-Host "  XUAT FILE EXE WINDOWS & GOI OTA THANH CONG! (v$AppVersion)" -ForegroundColor Green
Write-Host "  -> File EXE     : $DistApp\ThreadsStudioPro.exe" -ForegroundColor Green
Write-Host "  -> Full ZIP     : $OutZip ($FullMB MB / $FullSize bytes)" -ForegroundColor Green
Write-Host "     SHA-256      : $FullHash" -ForegroundColor Green
Write-Host "  -> OTA Patch    : $OtaZip ($OtaMB MB / $OtaSize bytes)" -ForegroundColor Green
Write-Host "     SHA-256      : $OtaHash" -ForegroundColor Green
Write-Host "  -> OTA Manifest : $ManifestPath" -ForegroundColor Green
Write-Host "============================================================`n" -ForegroundColor Green
explorer.exe $DistApp
