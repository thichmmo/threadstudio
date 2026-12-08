"""Cross-platform runtime helpers for Windows (.exe / portable), macOS, and Linux."""
from __future__ import annotations

from collections.abc import Callable
import ctypes
from functools import lru_cache
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, TypeVar

T = TypeVar("T")

# Serialize process creation microsecond window on Windows so parallel threads never leak file handles
_WIN_SPAWN_LOCK = threading.Lock()
_FFMPEG_WARMED_UP = False


def is_frozen_exe() -> bool:
    """Return True when running inside a packaged PyInstaller executable."""
    return bool(getattr(sys, "frozen", False))


def app_root() -> Path:
    """Return the writable application directory (next to ThreadsStudioPro.exe or repo root)."""
    if is_frozen_exe():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[3]


def bundle_root() -> Path:
    """Return PyInstaller's _MEIPASS internal bundle folder if frozen, else app_root()."""
    meipass = getattr(sys, "_MEIPASS", None)
    if is_frozen_exe() and meipass:
        return Path(meipass).resolve()
    return app_root()


def asset_path(*parts: str) -> Path:
    """Locate an asset, preferring the external `assets/` folder next to the EXE over _MEIPASS."""
    external = app_root().joinpath("assets", *parts)
    if external.exists():
        return external
    bundled = bundle_root().joinpath("assets", *parts)
    if bundled.exists():
        return bundled
    return external


def subprocess_no_window_kwargs() -> dict[str, Any]:
    """Prevent console subprocesses (ffmpeg/ffprobe) from flashing black CMD windows on Windows."""
    if sys.platform == "win32":
        flag = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return {"creationflags": flag}
    return {}


@lru_cache(maxsize=8)
def resolve_binary(name: str) -> str:
    """Resolve full path to bundled `bin/ffmpeg.exe` / `ffprobe.exe` or system PATH binary."""
    exe_name = f"{name}.exe" if sys.platform == "win32" and not name.lower().endswith(".exe") else name
    for folder in (app_root() / "bin", app_root() / "ffmpeg" / "bin", bundle_root() / "bin"):
        cand = folder / exe_name
        if cand.exists():
            return str(cand)
    found = shutil.which(name) or shutil.which(exe_name)
    return found or name


def is_win_sharing_violation(exc: BaseException) -> bool:
    """Return True if exception is a transient Windows file-lock / Defender scan error (WinError 32 or 5)."""
    winerr = getattr(exc, "winerror", None)
    if winerr in (5, 32):
        return True
    msg = str(exc).lower()
    return "winerror 32" in msg or "being used by another process" in msg or "permission denied" in msg


def with_win_retry(fn: Callable[[], T], *, attempts: int = 8, base_delay: float = 0.16) -> T:
    """Retry file I/O or process spawn when Windows Defender / indexer briefly locks a new file."""
    last_exc: BaseException | None = None
    for i in range(max(1, attempts)):
        try:
            return fn()
        except OSError as exc:
            last_exc = exc
            if i < attempts - 1 and (sys.platform == "win32" or is_win_sharing_violation(exc)):
                time.sleep(min(2.2, base_delay * (1.6 ** i)))
                continue
            raise
    assert last_exc is not None
    raise last_exc


def run_subprocess_safe(
    cmd: list[str],
    *,
    capture_output: bool = True,
    text: bool = False,
    timeout: float | None = 120,
    attempts: int = 7,
) -> subprocess.CompletedProcess[Any]:
    """Thread-safe, Windows-Defender-resilient subprocess runner (prevents WinError 32 & CMD flashes)."""
    resolved_cmd = list(cmd)
    if resolved_cmd:
        resolved_cmd[0] = resolve_binary(resolved_cmd[0])

    extra_kw = subprocess_no_window_kwargs()
    last_res: subprocess.CompletedProcess[Any] | None = None
    last_exc: BaseException | None = None

    for i in range(max(1, attempts)):
        try:
            if sys.platform == "win32":
                # Lock only around Popen creation so handles from concurrent file writes never leak
                with _WIN_SPAWN_LOCK:
                    proc = subprocess.Popen(
                        resolved_cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE if capture_output else subprocess.DEVNULL,
                        stderr=subprocess.PIPE if capture_output else subprocess.DEVNULL,
                        text=text,
                        encoding="utf-8" if text else None,
                        errors="replace" if text else None,
                        close_fds=True,
                        **extra_kw,
                    )
            else:
                proc = subprocess.Popen(
                    resolved_cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE if capture_output else subprocess.DEVNULL,
                    stderr=subprocess.PIPE if capture_output else subprocess.DEVNULL,
                    text=text,
                    encoding="utf-8" if text else None,
                    errors="replace" if text else None,
                    close_fds=True,
                )

            try:
                out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise

            res = subprocess.CompletedProcess(resolved_cmd, proc.returncode, out, err)
            last_res = res

            # Also retry if FFmpeg failed because Windows Defender briefly locked an input/output media file
            err_str = (err if isinstance(err, str) else (err or b"").decode("utf-8", errors="ignore")).lower()
            if (
                res.returncode != 0
                and i < attempts - 1
                and ("permission denied" in err_str or "being used by another process" in err_str)
            ):
                time.sleep(min(2.0, 0.20 * (1.6 ** i)))
                continue

            return res
        except OSError as exc:
            last_exc = exc
            if i < attempts - 1 and is_win_sharing_violation(exc):
                time.sleep(min(2.4, 0.20 * (1.65 ** i)))
                continue
            raise

    if last_res is not None:
        return last_res
    assert last_exc is not None
    raise last_exc


def warmup_ffmpeg_once() -> None:
    """Run `ffmpeg -version` once sequentially so Windows Defender finishes scanning ffmpeg.exe before parallel TTS."""
    global _FFMPEG_WARMED_UP
    if _FFMPEG_WARMED_UP:
        return
    try:
        run_subprocess_safe(["ffmpeg", "-version"], capture_output=True, timeout=15, attempts=6)
        _FFMPEG_WARMED_UP = True
    except Exception:
        pass


def configure_runtime_environment() -> None:
    """Configure Windows Taskbar AppUserModelID, portable FFmpeg PATH, and Playwright browser paths."""
    root = app_root()
    bundled = bundle_root()

    candidate_bins: list[Path] = [
        root / "bin",
        root / "ffmpeg" / "bin",
        bundled / "bin",
    ]

    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        user_prof = os.environ.get("USERPROFILE", "")
        if local_app:
            la = Path(local_app)
            candidate_bins.append(la / "Microsoft" / "WinGet" / "Links")
            winget_pkgs = la / "Microsoft" / "WinGet" / "Packages"
            if winget_pkgs.exists():
                for ff_exe in winget_pkgs.glob("Gyan.FFmpeg*/ffmpeg-*/bin"):
                    candidate_bins.append(ff_exe)
        if user_prof:
            candidate_bins.append(Path(user_prof) / "scoop" / "shims")
        candidate_bins.extend([
            Path(r"C:\ffmpeg\bin"),
            Path(r"C:\ProgramData\chocolatey\bin"),
        ])

        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("vn.mesale.threadsstudiopro")
        except Exception:
            pass
    else:
        candidate_bins.extend([
            Path.home() / ".local" / "bin",
            Path("/opt/homebrew/bin"),
            Path("/usr/local/bin"),
        ])

    cur_path = os.environ.get("PATH", "")
    cur_parts = cur_path.split(os.pathsep) if cur_path else []
    prepend: list[str] = []
    for p in candidate_bins:
        s = str(p)
        if p.exists() and s not in cur_parts and s not in prepend:
            prepend.append(s)
    if prepend:
        os.environ["PATH"] = os.pathsep.join(prepend + cur_parts)

    portable_browsers = root / "browsers"
    if portable_browsers.exists() and "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(portable_browsers)
