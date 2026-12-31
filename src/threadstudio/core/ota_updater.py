"""Self-contained OTA auto-updater for Threads Studio Pro (Windows frozen EXE + Git source mode)."""
from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
import base64
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import urlparse
import uuid
import zipfile

import requests

from .. import __version__
from .platform_utils import app_root, is_dir_writable, run_subprocess_safe, with_win_retry, writable_data_root

logger = logging.getLogger("threadstudio")

DEFAULT_OTA_MANIFEST_URL = (
    "https://github.com/thichmmo/threadstudio/releases/latest/download/update-manifest.json"
)
GITHUB_LATEST_RELEASE_API = "https://api.github.com/repos/thichmmo/threadstudio/releases/latest"

_USER_AGENT = "ThreadsStudioPro-OTA/2.3"
_LOCAL_HTTP_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CHUNK_SIZE = 65536


@dataclass
class ReleaseInfo:
    version: str
    tag: str
    published_at: str = ""
    force_update: bool = False
    min_patch_from: str = "2.2.0"
    changelog: list[str] = field(default_factory=list)
    ota_url: str = ""
    ota_sha256: str = ""
    ota_size_bytes: int = 0
    full_url: str = ""
    full_sha256: str = ""
    full_size_bytes: int = 0
    release_page_url: str = "https://github.com/thichmmo/threadstudio/releases"


@dataclass
class UpdateCheckResult:
    current_version: str
    has_update: bool
    release: ReleaseInfo | None = None
    package_kind: str = "ota"
    download_url: str = ""
    download_sha256: str = ""
    download_size_bytes: int = 0
    error: str = ""


def parse_version(ver: str) -> tuple[int, ...]:
    """Parse semantic/numeric version string (e.g. 'v2.3.0', '2.10.1-beta.1') into an int tuple."""
    raw = (ver or "").strip()
    if not raw:
        return (0,)
    if raw[0] in ("v", "V"):
        raw = raw[1:].strip()
    core = re.split(r"[-+]", raw, maxsplit=1)[0]
    nums = re.findall(r"\d+", core)
    if not nums:
        nums = re.findall(r"\d+", raw)
    if not nums:
        return (0,)
    return tuple(int(part) for part in nums)


def is_newer_version(latest: str, current: str) -> bool:
    """Return True iff `latest` is strictly greater than `current` (zero-padding differing lengths)."""
    a = parse_version(latest)
    b = parse_version(current)
    width = max(len(a), len(b))
    a_pad = a + (0,) * (width - len(a))
    b_pad = b + (0,) * (width - len(b))
    return a_pad > b_pad


def format_bytes(num_bytes: int) -> str:
    """Format byte size cleanly for UI display ('0 B', '512 KB', '61.4 MB', etc.)."""
    n = max(0, int(num_bytes or 0))
    if n < 1024:
        return f"{n} B"
    if n < 1024 ** 2:
        kb = n / 1024.0
        if kb >= 100.0 or abs(kb - round(kb)) < 0.05:
            return f"{int(round(kb))} KB"
        return f"{kb:.1f} KB"
    if n < 1024 ** 3:
        mb = n / float(1024 ** 2)
        return f"{mb:.1f} MB"
    gb = n / float(1024 ** 3)
    return f"{gb:.2f} GB"


def is_frozen_app() -> bool:
    """Return True when running inside a packaged PyInstaller binary."""
    return bool(getattr(sys, "frozen", False))


def _validate_update_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("URL cập nhật bị trống.")
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme == "https" and host:
        return cleaned
    if scheme == "http" and host in _LOCAL_HTTP_HOSTS:
        return cleaned
    raise ValueError(
        f"URL cập nhật không hợp lệ (chỉ chấp nhận HTTPS hoặc localhost để kiểm thử): {cleaned!r}"
    )


def _safe_nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def _parse_changelog(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str):
        lines: list[str] = []
        for ln in raw.splitlines():
            stripped = ln.strip()
            if not stripped:
                continue
            stripped = re.sub(r"^[-*•]+\s+", "", stripped).strip()
            if stripped:
                lines.append(stripped)
        return lines
    return []


def _extract_sha256_digest(val: Any) -> str:
    s = str(val or "").strip().lower()
    if s.startswith("sha256:"):
        s = s.split(":", 1)[1].strip()
    return s if re.fullmatch(r"[0-9a-f]{64}", s) else ""


def _parse_manifest_payload(data: dict[str, Any]) -> ReleaseInfo:
    ota_obj = data.get("ota") if isinstance(data.get("ota"), dict) else {}
    full_obj = data.get("full") if isinstance(data.get("full"), dict) else {}

    raw_tag = str(data.get("tag") or data.get("tag_name") or "").strip()
    raw_ver = str(data.get("version") or "").strip().lstrip("vV")
    if not raw_ver and raw_tag:
        raw_ver = raw_tag.lstrip("vV")
    if not raw_tag and raw_ver:
        raw_tag = f"v{raw_ver}"

    ota_url = str(data.get("ota_url") or ota_obj.get("url") or "").strip()
    ota_sha256 = str(data.get("ota_sha256") or ota_obj.get("sha256") or "").strip().lower()
    if ota_sha256.startswith("sha256:"):
        ota_sha256 = ota_sha256.split(":", 1)[1].strip()
    ota_size = _safe_nonneg_int(
        data.get("ota_size_bytes")
        if data.get("ota_size_bytes") is not None
        else (ota_obj.get("size_bytes") if ota_obj.get("size_bytes") is not None else ota_obj.get("size"))
    )

    full_url = str(data.get("full_url") or full_obj.get("url") or "").strip()
    full_sha256 = str(data.get("full_sha256") or full_obj.get("sha256") or "").strip().lower()
    if full_sha256.startswith("sha256:"):
        full_sha256 = full_sha256.split(":", 1)[1].strip()
    full_size = _safe_nonneg_int(
        data.get("full_size_bytes")
        if data.get("full_size_bytes") is not None
        else (full_obj.get("size_bytes") if full_obj.get("size_bytes") is not None else full_obj.get("size"))
    )

    return ReleaseInfo(
        version=raw_ver,
        tag=raw_tag,
        published_at=str(data.get("published_at") or "").strip(),
        force_update=bool(data.get("force_update", False)),
        min_patch_from=str(data.get("min_patch_from") or "2.2.0").strip(),
        changelog=_parse_changelog(data.get("changelog")),
        ota_url=ota_url,
        ota_sha256=ota_sha256,
        ota_size_bytes=ota_size,
        full_url=full_url,
        full_sha256=full_sha256,
        full_size_bytes=full_size,
        release_page_url=str(
            data.get("release_page_url")
            or data.get("html_url")
            or "https://github.com/thichmmo/threadstudio/releases"
        ).strip(),
    )


def _parse_github_release_payload(data: dict[str, Any]) -> ReleaseInfo:
    tag = str(data.get("tag_name") or "").strip()
    version = tag.lstrip("vV") or str(data.get("name") or "").strip().lstrip("vV")
    if not tag and version:
        tag = f"v{version}"

    ota_url = ""
    ota_sha = ""
    ota_size = 0
    full_url = ""
    full_sha = ""
    full_size = 0
    fallback_zip: tuple[str, str, int] | None = None

    assets = data.get("assets")
    if isinstance(assets, list):
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "").strip()
            dl_url = str(asset.get("browser_download_url") or "").strip()
            if not name.lower().endswith(".zip") or not dl_url:
                continue
            size_b = _safe_nonneg_int(asset.get("size"))
            sha_hex = _extract_sha256_digest(asset.get("digest"))
            low_name = name.lower()
            if ("ota" in low_name or "patch" in low_name) and not ota_url:
                ota_url, ota_sha, ota_size = dl_url, sha_hex, size_b
            elif ("portable" in low_name or "full" in low_name or "windows" in low_name) and not full_url:
                full_url, full_sha, full_size = dl_url, sha_hex, size_b
            elif fallback_zip is None:
                fallback_zip = (dl_url, sha_hex, size_b)

    if not full_url and fallback_zip is not None:
        full_url, full_sha, full_size = fallback_zip

    return ReleaseInfo(
        version=version,
        tag=tag,
        published_at=str(data.get("published_at") or "").strip(),
        force_update=False,
        min_patch_from="2.2.0",
        changelog=_parse_changelog(data.get("body")),
        ota_url=ota_url,
        ota_sha256=ota_sha,
        ota_size_bytes=ota_size,
        full_url=full_url,
        full_sha256=full_sha,
        full_size_bytes=full_size,
        release_page_url=str(
            data.get("html_url") or "https://github.com/thichmmo/threadstudio/releases"
        ).strip(),
    )


def check_for_update(
    manifest_url: str = DEFAULT_OTA_MANIFEST_URL,
    current_version: str | None = None,
    *,
    timeout: float = 10.0,
) -> UpdateCheckResult:
    """Fetch release manifest (with GitHub Latest Release API fallback) and pick the right package."""
    cur_ver = (current_version or __version__ or "0.0.0").strip()
    target_url = (manifest_url or DEFAULT_OTA_MANIFEST_URL).strip()

    try:
        validated_url = _validate_update_url(target_url)
    except ValueError as exc:
        return UpdateCheckResult(current_version=cur_ver, has_update=False, error=str(exc))

    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "application/json",
    }

    try:
        resp = requests.get(validated_url, timeout=timeout, headers=headers)
        release: ReleaseInfo
        if resp.status_code == 404 and validated_url.rstrip("/") == DEFAULT_OTA_MANIFEST_URL.rstrip("/"):
            gh_resp = requests.get(
                GITHUB_LATEST_RELEASE_API,
                timeout=timeout,
                headers={
                    "User-Agent": _USER_AGENT,
                    "Accept": "application/vnd.github+json",
                },
            )
            if gh_resp.status_code != 200:
                return UpdateCheckResult(
                    current_version=cur_ver,
                    has_update=False,
                    error=f"Không tìm thấy bản phát hành mới trên GitHub (HTTP {gh_resp.status_code}).",
                )
            gh_data = gh_resp.json()
            if not isinstance(gh_data, dict):
                return UpdateCheckResult(
                    current_version=cur_ver,
                    has_update=False,
                    error="Dữ liệu phản hồi từ GitHub Releases API không hợp lệ.",
                )
            release = _parse_github_release_payload(gh_data)
        elif resp.status_code != 200:
            return UpdateCheckResult(
                current_version=cur_ver,
                has_update=False,
                error=f"Máy chủ cập nhật trả về mã HTTP {resp.status_code}.",
            )
        else:
            payload = resp.json()
            if not isinstance(payload, dict):
                return UpdateCheckResult(
                    current_version=cur_ver,
                    has_update=False,
                    error="File manifest cập nhật không phải JSON object hợp lệ.",
                )
            if "tag_name" in payload and "version" not in payload and "ota_url" not in payload:
                release = _parse_github_release_payload(payload)
            else:
                release = _parse_manifest_payload(payload)
    except requests.RequestException as exc:
        return UpdateCheckResult(
            current_version=cur_ver,
            has_update=False,
            error=f"Không thể kết nối máy chủ cập nhật: {exc}",
        )
    except Exception as exc:
        return UpdateCheckResult(
            current_version=cur_ver,
            has_update=False,
            error=f"Lỗi đọc dữ liệu cập nhật: {exc}",
        )

    if not release.version:
        return UpdateCheckResult(
            current_version=cur_ver,
            has_update=False,
            error="Manifest cập nhật thiếu thông tin phiên bản.",
        )

    has_update = is_newer_version(release.version, cur_ver)

    if not is_frozen_app():
        package_kind = "source"
        if release.ota_url:
            dl_url, dl_sha, dl_size = release.ota_url, release.ota_sha256, release.ota_size_bytes
        else:
            dl_url, dl_sha, dl_size = release.full_url, release.full_sha256, release.full_size_bytes
    else:
        root = app_root()
        can_patch_ota = (
            bool(release.ota_url)
            and (not is_newer_version(release.min_patch_from, cur_ver))
            and (root / "bin" / "ffmpeg.exe").is_file()
            and (root / "assets" / "sample_media").is_dir()
        )
        if can_patch_ota:
            package_kind = "ota"
            dl_url, dl_sha, dl_size = release.ota_url, release.ota_sha256, release.ota_size_bytes
        elif release.full_url:
            package_kind = "full"
            dl_url, dl_sha, dl_size = release.full_url, release.full_sha256, release.full_size_bytes
        elif release.ota_url:
            package_kind = "ota"
            dl_url, dl_sha, dl_size = release.ota_url, release.ota_sha256, release.ota_size_bytes
        else:
            package_kind = "full"
            dl_url, dl_sha, dl_size = "", "", 0

    if dl_url:
        try:
            dl_url = _validate_update_url(dl_url)
        except ValueError as exc:
            return UpdateCheckResult(
                current_version=cur_ver,
                has_update=False,
                release=release,
                package_kind=package_kind,
                error=str(exc),
            )

    return UpdateCheckResult(
        current_version=cur_ver,
        has_update=has_update,
        release=release,
        package_kind=package_kind,
        download_url=dl_url,
        download_sha256=dl_sha,
        download_size_bytes=dl_size,
        error="",
    )


def _validate_zip_member_path(raw_name: str, extract_root: Path) -> Path | None:
    """Validate one ZipInfo filename against Zip-Slip traversal, drive prefixes, and absolute paths."""
    if not raw_name or "\x00" in raw_name:
        raise ValueError(f"Zip-Slip bị chặn: tên tệp không hợp lệ trong gói cập nhật ({raw_name!r}).")

    if raw_name.startswith(("/", "\\")):
        raise ValueError(f"Zip-Slip bị chặn: đường dẫn tuyệt đối trong gói cập nhật ({raw_name!r}).")

    win_p = PureWindowsPath(raw_name)
    posix_p = PurePosixPath(raw_name)
    if win_p.drive or win_p.is_absolute() or posix_p.is_absolute():
        raise ValueError(f"Zip-Slip bị chặn: phát hiện tiền tố ổ đĩa hoặc đường dẫn gốc ({raw_name!r}).")

    parts = [p for p in re.split(r"[\\/]+", raw_name) if p != ""]
    if not parts:
        return None
    for part in parts:
        if part in (".", "..") or ":" in part:
            raise ValueError(f"Zip-Slip bị chặn: phát hiện đường dẫn thoát thư mục ({raw_name!r}).")

    root_resolved = extract_root.resolve()
    target = (root_resolved / Path(*parts)).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"Zip-Slip bị chặn: đường dẫn vượt khỏi thư mục giải nén ({raw_name!r}).") from exc
    return target


def download_and_stage_update(
    result: UpdateCheckResult,
    *,
    on_progress: Callable[[int, int, float], None] | None = None,
    cancel_event: threading.Event | None = None,
    staging_root: Path | None = None,
) -> Path:
    """Stream-download update zip with live SHA-256 + speed tracking and Zip-Slip-safe extraction."""
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Đã hủy tải bản cập nhật.")

    dl_url = _validate_update_url(result.download_url)
    base_root = (
        Path(staging_root)
        if staging_root is not None
        else (writable_data_root() / "user_data" / "_ota_staging")
    )
    raw_ver = result.release.version if result.release else "pkg"
    safe_ver = re.sub(r"[^0-9A-Za-z._-]+", "_", raw_ver).strip("_") or "pkg"
    staging_dir = base_root / f"stage_{safe_ver}_{uuid.uuid4().hex[:8]}"
    staging_dir.mkdir(parents=True, exist_ok=True)
    zip_path = staging_dir / "update_pkg.zip"
    extract_dir = staging_dir / "extracted"

    try:
        hasher = hashlib.sha256()
        downloaded = 0
        samples: deque[tuple[float, int]] = deque()
        t_start = time.monotonic()
        samples.append((t_start, 0))

        with requests.get(
            dl_url,
            stream=True,
            timeout=(15.0, 60.0),
            headers={"User-Agent": _USER_AGENT},
        ) as resp:
            resp.raise_for_status()
            hdr_total = _safe_nonneg_int(resp.headers.get("Content-Length"))
            total_bytes = hdr_total if hdr_total > 0 else max(0, int(result.download_size_bytes or 0))

            with open(zip_path, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=_CHUNK_SIZE):
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError("Đã hủy tải bản cập nhật.")
                    if not chunk:
                        continue
                    fh.write(chunk)
                    hasher.update(chunk)
                    downloaded += len(chunk)

                    now = time.monotonic()
                    samples.append((now, downloaded))
                    while len(samples) > 2 and (now - samples[0][0]) > 1.5:
                        samples.popleft()
                    dt = now - samples[0][0]
                    if dt > 0.001:
                        speed_bps = max(0.0, (downloaded - samples[0][1]) / dt)
                    else:
                        total_dt = max(0.001, now - t_start)
                        speed_bps = max(0.0, downloaded / total_dt)

                    if on_progress is not None:
                        try:
                            on_progress(downloaded, total_bytes, speed_bps)
                        except Exception:
                            pass

        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Đã hủy tải bản cập nhật.")

        expected_sha = (result.download_sha256 or "").strip().lower()
        if expected_sha.startswith("sha256:"):
            expected_sha = expected_sha.split(":", 1)[1].strip()
        if expected_sha:
            actual_sha = hasher.hexdigest().lower()
            if actual_sha != expected_sha:
                try:
                    zip_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise ValueError(
                    f"Kiểm tra toàn vẹn SHA-256 thất bại (mong đợi {expected_sha[:12]}..., "
                    f"thực tế {actual_sha[:12]}...). Gói tải về đã bị xóa."
                )

        extract_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "r") as zf:
            infos = zf.infolist()
            validated_entries: list[tuple[zipfile.ZipInfo, Path | None]] = []
            for info in infos:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Đã hủy giải nén bản cập nhật.")
                # Reject Unix symlinks inside archives
                unix_mode = (info.external_attr >> 16) & 0o170000
                if unix_mode == 0o120000:
                    raise ValueError(
                        f"Zip-Slip bị chặn: phát hiện symlink không an toàn trong gói cập nhật ({info.filename!r})."
                    )
                target = _validate_zip_member_path(info.filename, extract_dir)
                validated_entries.append((info, target))

            for info, target in validated_entries:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Đã hủy giải nén bản cập nhật.")
                if target is None:
                    continue
                if info.is_dir() or info.filename.endswith(("/", "\\")):
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src_fh, open(target, "wb") as dst_fh:
                    shutil.copyfileobj(src_fh, dst_fh, length=_CHUNK_SIZE)

        top_entries = [p for p in extract_dir.iterdir() if p.name != "__MACOSX"]
        if len(top_entries) == 1 and top_entries[0].is_dir():
            return top_entries[0]
        return extract_dir
    except BaseException:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise


_WINDOWS_OTA_PS1_TEMPLATE = r"""param(
    [Parameter(Mandatory = $true)][int]$OldPid,
    [Parameter(Mandatory = $true)][string]$ExtractedDir,
    [Parameter(Mandatory = $true)][string]$AppDir,
    [Parameter(Mandatory = $true)][string]$BackupDir,
    [Parameter(Mandatory = $true)][string]$MarkerPath,
    [string]$PackageKind = "ota",
    [string]$NewVersion = "",
    [string]$RelaunchExeName = "ThreadsStudioPro.exe",
    [int]$SkipRelaunch = 0,
    [string]$StageRootToClean = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Write-MarkerJson {
    param(
        [string]$Path,
        [string]$Version,
        [bool]$Ok,
        [string]$ErrorText
    )
    try {
        $parentDir = Split-Path -Parent $Path
        if ($parentDir -and -not (Test-Path -LiteralPath $parentDir)) {
            New-Item -ItemType Directory -Path $parentDir -Force | Out-Null
        }
        $payload = @{
            version = $Version
            ok      = $Ok
            error   = $ErrorText
        } | ConvertTo-Json -Compress
        $tmpFile = "$Path.tmp.$([Guid]::NewGuid().ToString('N').Substring(0, 8))"
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText($tmpFile, $payload, $utf8NoBom)
        Move-Item -LiteralPath $tmpFile -Destination $Path -Force
    } catch {
        # Best-effort marker write
    }
}

function Invoke-WithRetry {
    param(
        [scriptblock]$Action,
        [int]$MaxAttempts = 12,
        [int]$DelayMs = 350
    )
    $lastErr = $null
    for ($i = 1; $i -le $MaxAttempts; $i++) {
        try {
            & $Action
            return
        } catch {
            $lastErr = $_
            if ($i -lt $MaxAttempts) {
                Start-Sleep -Milliseconds $DelayMs
            }
        }
    }
    throw $lastErr
}

function Move-WithRetry {
    param([string]$Src, [string]$Dst)
    $dstParent = Split-Path -Parent $Dst
    if ($dstParent -and -not (Test-Path -LiteralPath $dstParent)) {
        New-Item -ItemType Directory -Path $dstParent -Force | Out-Null
    }
    Invoke-WithRetry -Action {
        if (Test-Path -LiteralPath $Dst) {
            Remove-Item -LiteralPath $Dst -Recurse -Force -ErrorAction SilentlyContinue
        }
        Move-Item -LiteralPath $Src -Destination $Dst -Force
    }
}

function Copy-WithRetry {
    param([string]$Src, [string]$Dst)
    $dstParent = Split-Path -Parent $Dst
    if ($dstParent -and -not (Test-Path -LiteralPath $dstParent)) {
        New-Item -ItemType Directory -Path $dstParent -Force | Out-Null
    }
    Invoke-WithRetry -Action {
        if (Test-Path -LiteralPath $Dst) {
            Remove-Item -LiteralPath $Dst -Recurse -Force -ErrorAction SilentlyContinue
        }
        Copy-Item -LiteralPath $Src -Destination $Dst -Recurse -Force
    }
}

# 1. Wait up to 20s for the old application PID to exit cleanly
if ($OldPid -gt 0) {
    $deadline = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $deadline) {
        $p = Get-Process -Id $OldPid -ErrorAction SilentlyContinue
        if ($null -eq $p) {
            break
        }
        Start-Sleep -Milliseconds 250
    }
    Start-Sleep -Milliseconds 400
}

$preservedTop = @("user_data", "output", ".venv")
$backedUpRels = New-Object System.Collections.Generic.List[string]
$installedRels = New-Object System.Collections.Generic.List[string]

try {
    if (-not (Test-Path -LiteralPath $ExtractedDir)) {
        throw "Extracted payload directory not found: $ExtractedDir"
    }
    if (-not (Test-Path -LiteralPath $AppDir)) {
        New-Item -ItemType Directory -Path $AppDir -Force | Out-Null
    }
    if (Test-Path -LiteralPath $BackupDir) {
        Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    New-Item -ItemType Directory -Path $BackupDir -Force | Out-Null

    # 2. Collect swap plan while respecting preserved paths
    $swapPairs = New-Object System.Collections.Generic.List[hashtable]
    $topItems = @(Get-ChildItem -LiteralPath $ExtractedDir -Force)

    foreach ($item in $topItems) {
        if ($null -eq $item) { continue }
        $nameLower = $item.Name.ToLowerInvariant()
        if ($preservedTop -contains $nameLower) {
            continue
        }
        if ($PackageKind -ieq "ota" -and $nameLower -eq "bin") {
            continue
        }
        if ($PackageKind -ieq "ota" -and $nameLower -eq "assets" -and $item.PSIsContainer) {
            $assetChildren = @(Get-ChildItem -LiteralPath $item.FullName -Force)
            foreach ($child in $assetChildren) {
                if ($null -eq $child) { continue }
                if ($child.Name.ToLowerInvariant() -eq "sample_media") {
                    continue
                }
                $relPath = Join-Path "assets" $child.Name
                $swapPairs.Add(@{
                    Rel = $relPath
                    Src = $child.FullName
                    Dst = (Join-Path $AppDir $relPath)
                    Bak = (Join-Path $BackupDir $relPath)
                })
            }
            continue
        }
        $swapPairs.Add(@{
            Rel = $item.Name
            Src = $item.FullName
            Dst = (Join-Path $AppDir $item.Name)
            Bak = (Join-Path $BackupDir $item.Name)
        })
    }

    # 3. Backup existing targets to $BackupDir
    foreach ($pair in $swapPairs) {
        if (Test-Path -LiteralPath $pair.Dst) {
            Move-WithRetry -Src $pair.Dst -Dst $pair.Bak
            $backedUpRels.Add($pair.Rel)
        }
    }

    # 4. Copy new payload items into $AppDir (track before copy so partial files also roll back)
    foreach ($pair in $swapPairs) {
        $installedRels.Add($pair.Rel)
        Copy-WithRetry -Src $pair.Src -Dst $pair.Dst
    }

    # 5. Unblock downloaded files (Mark-of-the-Web cleanup, best-effort)
    Get-ChildItem -LiteralPath $AppDir -Recurse -File -ErrorAction SilentlyContinue | ForEach-Object {
        try {
            Unblock-File -LiteralPath $_.FullName -ErrorAction SilentlyContinue
        } catch {
        }
    }

    # 6. Write success marker
    Write-MarkerJson -Path $MarkerPath -Version $NewVersion -Ok $true -ErrorText ""

    # 7. Cleanup backup & staging artifacts (best-effort)
    try {
        if (Test-Path -LiteralPath $BackupDir) {
            Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    } catch {
    }
    if ($StageRootToClean) {
        try {
            if (Test-Path -LiteralPath $StageRootToClean) {
                Remove-Item -LiteralPath $StageRootToClean -Recurse -Force -ErrorAction SilentlyContinue
            }
        } catch {
        }
    }

    # 8. Relaunch application if requested
    if ($SkipRelaunch -eq 0 -and $RelaunchExeName) {
        $exePath = Join-Path $AppDir $RelaunchExeName
        if (Test-Path -LiteralPath $exePath) {
            Start-Process -FilePath $exePath -WorkingDirectory $AppDir
        }
    }
} catch {
    $errMsg = $_.Exception.Message

    # Automatic rollback: remove newly copied items, restore every backed-up item
    for ($i = $installedRels.Count - 1; $i -ge 0; $i--) {
        $rel = $installedRels[$i]
        $dstPath = Join-Path $AppDir $rel
        try {
            if (Test-Path -LiteralPath $dstPath) {
                Invoke-WithRetry -MaxAttempts 6 -DelayMs 250 -Action {
                    Remove-Item -LiteralPath $dstPath -Recurse -Force
                }
            }
        } catch {
        }
    }

    for ($i = $backedUpRels.Count - 1; $i -ge 0; $i--) {
        $rel = $backedUpRels[$i]
        $bakPath = Join-Path $BackupDir $rel
        $dstPath = Join-Path $AppDir $rel
        try {
            if (Test-Path -LiteralPath $bakPath) {
                Move-WithRetry -Src $bakPath -Dst $dstPath
            }
        } catch {
        }
    }

    Write-MarkerJson -Path $MarkerPath -Version $NewVersion -Ok $false -ErrorText $errMsg
    exit 1
}
"""


def _ps_single_quote(val: str) -> str:
    return "'" + val.replace("'", "''") + "'"


def _resolve_safe_stage_cleanup_dir(extracted_dir: Path) -> str:
    """Return staging root to clean up ONLY if `extracted_dir` lives inside our `stage_*` folder."""
    parent = extracted_dir.parent
    if parent.name == "extracted" and parent.parent.name.startswith("stage_"):
        return str(parent.parent)
    if parent.name.startswith("stage_"):
        return str(parent)
    return ""


def launch_windows_ota_swap(
    extracted_dir: Path,
    *,
    package_kind: str = "ota",
    new_version: str = "",
    current_pid: int | None = None,
    target_app_dir: Path | None = None,
    marker_dir: Path | None = None,
    relaunch_exe_name: str = "ThreadsStudioPro.exe",
    skip_relaunch: bool = False,
) -> Path:
    """Write and spawn a detached PowerShell OTA swapper with backup, automatic rollback, and relaunch."""
    if sys.platform != "win32":
        raise RuntimeError("Cập nhật OTA tự động (.exe) chỉ hỗ trợ trên Windows.")

    extracted_resolved = Path(extracted_dir).resolve()
    if not extracted_resolved.is_dir():
        raise FileNotFoundError(f"Thư mục gói cập nhật không tồn tại: {extracted_resolved}")

    app_dir = Path(target_app_dir).resolve() if target_app_dir is not None else app_root().resolve()
    m_dir = Path(marker_dir).resolve() if marker_dir is not None else (writable_data_root() / "user_data").resolve()
    marker_path = m_dir / ".just_updated"
    pid = int(current_pid) if current_pid is not None else os.getpid()

    script_parent = extracted_resolved.parent
    script_parent.mkdir(parents=True, exist_ok=True)
    script_path = script_parent / "_ota_apply.ps1"
    backup_dir = script_parent / f"_ota_backup_{uuid.uuid4().hex[:8]}"
    stage_clean = _resolve_safe_stage_cleanup_dir(extracted_resolved)

    # Write UTF-8 with BOM so Windows PowerShell 5.1 handles Unicode paths & Vietnamese strings cleanly
    with_win_retry(lambda: script_path.write_text(_WINDOWS_OTA_PS1_TEMPLATE, encoding="utf-8-sig"))

    ps_args = [
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-WindowStyle",
        "Hidden",
        "-File",
        str(script_path),
        "-OldPid",
        str(pid),
        "-ExtractedDir",
        str(extracted_resolved),
        "-AppDir",
        str(app_dir),
        "-BackupDir",
        str(backup_dir),
        "-MarkerPath",
        str(marker_path),
        "-PackageKind",
        str(package_kind or "ota"),
        "-NewVersion",
        str(new_version or ""),
        "-RelaunchExeName",
        str(relaunch_exe_name or "ThreadsStudioPro.exe"),
        "-SkipRelaunch",
        "1" if skip_relaunch else "0",
        "-StageRootToClean",
        stage_clean,
    ]

    # NOTE: On Windows PowerShell 5.1, combining DETACHED_PROCESS prevents ConsoleHost
    # initialization so `-File` exits silently without running; CREATE_NEW_PROCESS_GROUP |
    # CREATE_NO_WINDOW gives a clean headless background process that survives parent exit.
    detached_flags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    )

    if is_dir_writable(app_dir):
        subprocess.Popen(
            ["powershell.exe", *ps_args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=detached_flags,
        )
    else:
        # Target directory requires elevation (e.g. Program Files): safely spawn via Start-Process -Verb RunAs
        quoted_arg_items = ", ".join(_ps_single_quote(a) for a in ps_args)
        elevate_cmd = (
            f"Start-Process -FilePath 'powershell.exe' -Verb RunAs -WindowStyle Hidden "
            f"-ArgumentList @({quoted_arg_items})"
        )
        encoded = base64.b64encode(elevate_cmd.encode("utf-16le")).decode("ascii")
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-EncodedCommand", encoded],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=detached_flags,
        )

    return script_path


def apply_source_git_update(
    repo_root: Path | None = None,
    *,
    on_log: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[bool, str]:
    """Safely update a clean Git source checkout via `git pull --ff-only` and refresh requirements if changed."""
    def _emit(msg: str) -> None:
        logger.info("[OTA-Git] %s", msg)
        if on_log is not None:
            try:
                on_log(msg)
            except Exception:
                pass

    if cancel_event is not None and cancel_event.is_set():
        return False, "Đã hủy cập nhật mã nguồn."

    root = Path(repo_root).resolve() if repo_root is not None else app_root().resolve()
    if not (root / ".git").exists():
        return False, f"Thư mục mã nguồn không chứa kho Git hợp lệ: {root}"

    try:
        _emit("Đang kiểm tra trạng thái kho Git...")
        st_res = run_subprocess_safe(
            ["git", "-C", str(root), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=30,
            cancel_event=cancel_event,
        )
        if st_res.returncode != 0:
            err = (st_res.stderr or st_res.stdout or "").strip()
            return False, f"Không thể kiểm tra git status: {err}"
        if (st_res.stdout or "").strip():
            return (
                False,
                "Thư mục mã nguồn đang có thay đổi chưa commit. Vui lòng commit hoặc stash trước khi cập nhật.",
            )

        req_file = root / "requirements.txt"
        before_req_sha = (
            hashlib.sha256(req_file.read_bytes()).hexdigest() if req_file.is_file() else ""
        )

        _emit("Đang kéo mã nguồn mới nhất (git pull --ff-only)...")
        pull_res = run_subprocess_safe(
            ["git", "-C", str(root), "pull", "--ff-only"],
            capture_output=True,
            text=True,
            timeout=120,
            cancel_event=cancel_event,
        )
        if pull_res.returncode != 0:
            err = (pull_res.stderr or pull_res.stdout or "").strip()
            return False, f"Cập nhật Git thất bại (git pull --ff-only): {err}"
        if (pull_res.stdout or "").strip():
            _emit((pull_res.stdout or "").strip())

        after_req_sha = (
            hashlib.sha256(req_file.read_bytes()).hexdigest() if req_file.is_file() else ""
        )
        if req_file.is_file() and after_req_sha != before_req_sha:
            _emit("Phát hiện requirements.txt thay đổi — đang cập nhật thư viện Python...")
            pip_res = run_subprocess_safe(
                [sys.executable, "-m", "pip", "install", "-r", str(req_file)],
                capture_output=True,
                text=True,
                timeout=300,
                cancel_event=cancel_event,
            )
            if pip_res.returncode != 0:
                err = (pip_res.stderr or pip_res.stdout or "")[-400:].strip()
                return False, f"Đã kéo mã nguồn nhưng cài đặt requirements.txt thất bại: {err}"
            _emit("Đã cập nhật xong các gói phụ thuộc.")

        _emit("Cập nhật mã nguồn thành công!")
        return True, "Đã cập nhật mã nguồn thành công! Hãy khởi động lại ứng dụng để dùng phiên bản mới."
    except InterruptedError:
        return False, "Đã hủy cập nhật mã nguồn."
    except Exception as exc:
        return False, f"Lỗi khi cập nhật mã nguồn: {exc}"


def relaunch_current_app() -> None:
    """Spawn a detached copy of the current executable/script cleanly."""
    if is_frozen_app():
        cmd = [sys.executable, *sys.argv[1:]]
    else:
        cmd = [sys.executable, *sys.argv]

    if sys.platform == "win32":
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
        subprocess.Popen(
            cmd,
            cwd=str(app_root()),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
    else:
        subprocess.Popen(
            cmd,
            cwd=str(app_root()),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )


def consume_just_updated_marker(marker_dir: Path | None = None) -> dict[str, Any] | None:
    """Read and atomically delete `user_data/.just_updated` (returning parsed JSON dict or None)."""
    base = Path(marker_dir) if marker_dir is not None else (writable_data_root() / "user_data")
    marker_path = base / ".just_updated"
    if not marker_path.is_file():
        return None
    data: dict[str, Any] | None = None
    try:
        raw_text = with_win_retry(lambda: marker_path.read_text(encoding="utf-8-sig"))
        parsed = json.loads(raw_text)
        if isinstance(parsed, dict):
            data = parsed
    except Exception as exc:
        logger.warning("Không thể đọc tệp đánh dấu cập nhật %s: %s", marker_path, exc)
    finally:
        try:
            with_win_retry(lambda: marker_path.unlink(missing_ok=True))
        except OSError:
            pass
    return data
