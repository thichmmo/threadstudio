"""Cross-platform runtime helpers for Windows (.exe / portable), macOS, and Linux."""
from __future__ import annotations

from collections.abc import Callable
import ctypes
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, TypeVar
import uuid

T = TypeVar("T")

# Serialize Qt text/image rendering across worker & UI threads (pure stdlib lock; NO Qt imports here)
QT_RENDER_LOCK = threading.RLock()

# Serialize process creation microsecond window on Windows so parallel threads never leak file handles
_WIN_SPAWN_LOCK = threading.Lock()
_WARMUP_LOCK = threading.Lock()
_FFMPEG_WARMED_UP = False

_BIN_CACHE_LOCK = threading.Lock()
_BIN_CACHE: dict[str, str] = {}

_DATA_ROOT_LOCK = threading.Lock()
_WRITABLE_DATA_ROOT: Path | None = None

_STDERR_LOCK_INDICATORS = (
    "being used by another process",
    "sharing violation",
    "winerror 32",
    "winerror 33",
    "resource temporarily unavailable",
)


def is_frozen_exe() -> bool:
    """Return True when running inside a packaged PyInstaller executable."""
    return bool(getattr(sys, "frozen", False))


def app_root() -> Path:
    """Return the application directory (next to ThreadsStudioPro.exe or repo root)."""
    if is_frozen_exe():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[3]


def bundle_root() -> Path:
    """Return PyInstaller's _MEIPASS internal bundle folder if frozen, else app_root()."""
    meipass = getattr(sys, "_MEIPASS", None)
    if is_frozen_exe() and meipass:
        return Path(meipass).resolve()
    return app_root()


def is_dir_writable(path: Path) -> bool:
    """Return True if `path` exists (or can be created) and accepts file creation."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".ts_write_probe_{os.getpid()}_{uuid.uuid4().hex[:6]}"
        with open(probe, "wb") as fh:
            fh.write(b"")
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass
        return True
    except OSError:
        return False


def writable_data_root() -> Path:
    """Return a writable root for user_data and generated assets.

    Prefers `app_root()` when writable (portable/dev mode); falls back to
    `%LOCALAPPDATA%\\ThreadsStudioPro` on Windows or `~/.local/share/ThreadsStudioPro`
    on POSIX when installed in a read-only location such as Program Files.
    """
    global _WRITABLE_DATA_ROOT
    if _WRITABLE_DATA_ROOT is not None:
        return _WRITABLE_DATA_ROOT

    with _DATA_ROOT_LOCK:
        if _WRITABLE_DATA_ROOT is not None:
            return _WRITABLE_DATA_ROOT

        root = app_root()
        if is_dir_writable(root):
            _WRITABLE_DATA_ROOT = root
            return root

        if sys.platform == "win32":
            local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
            fallback = Path(local_app) / "ThreadsStudioPro"
        else:
            xdg_data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
            fallback = Path(xdg_data) / "ThreadsStudioPro"

        try:
            fallback.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        _WRITABLE_DATA_ROOT = fallback
        return fallback


def asset_path(*parts: str) -> Path:
    """Locate an asset, preferring external `assets/`, then `_MEIPASS`, then writable data root."""
    external = app_root().joinpath("assets", *parts)
    if external.exists():
        return external
    bundled = bundle_root().joinpath("assets", *parts)
    if bundled.exists():
        return bundled
    data_root = writable_data_root()
    if data_root != app_root():
        user_asset = data_root.joinpath("assets", *parts)
        if user_asset.exists():
            return user_asset
        return user_asset
    return external


def subprocess_no_window_kwargs() -> dict[str, Any]:
    """Prevent console subprocesses (ffmpeg/ffprobe) from flashing black CMD windows on Windows."""
    if sys.platform == "win32":
        flag = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return {"creationflags": flag}
    return {}


def resolve_binary(name: str) -> str:
    """Resolve full path to bundled `bin/ffmpeg.exe` / `ffprobe.exe` or system PATH binary.

    Only resolved existing file paths are cached so unresolved binary names can be discovered
    later after PATH updates.
    """
    if not name:
        return name

    with _BIN_CACHE_LOCK:
        cached = _BIN_CACHE.get(name)
        if cached and Path(cached).is_file():
            return cached
        if cached is not None:
            _BIN_CACHE.pop(name, None)

    direct = Path(name)
    if direct.is_absolute() and direct.is_file():
        resolved = str(direct)
        with _BIN_CACHE_LOCK:
            _BIN_CACHE[name] = resolved
        return resolved

    exe_name = f"{name}.exe" if sys.platform == "win32" and not name.lower().endswith(".exe") else name
    for folder in (app_root() / "bin", app_root() / "ffmpeg" / "bin", bundle_root() / "bin"):
        cand = folder / exe_name
        if cand.is_file():
            resolved = str(cand)
            with _BIN_CACHE_LOCK:
                _BIN_CACHE[name] = resolved
            return resolved

    found = shutil.which(name) or shutil.which(exe_name)
    if found and Path(found).is_file():
        resolved = str(found)
        with _BIN_CACHE_LOCK:
            _BIN_CACHE[name] = resolved
        return resolved

    return name


def is_win_sharing_violation(exc: BaseException) -> bool:
    """Return True if exception is a transient Windows file-lock / Defender scan error (WinError 5, 32, 33)."""
    winerr = getattr(exc, "winerror", None)
    if winerr in (5, 32, 33):
        return True
    msg = str(exc).lower()
    return (
        "winerror 32" in msg
        or "winerror 33" in msg
        or "being used by another process" in msg
        or "sharing violation" in msg
        or "permission denied" in msg
    )


def with_win_retry(fn: Callable[[], T], *, attempts: int = 8, base_delay: float = 0.16) -> T:
    """Retry file I/O or process spawn when Windows Defender / indexer briefly locks a new file."""
    last_exc: BaseException | None = None
    for i in range(max(1, attempts)):
        try:
            return fn()
        except OSError as exc:
            last_exc = exc
            if i < attempts - 1 and is_win_sharing_violation(exc):
                time.sleep(min(2.2, base_delay * (1.6 ** i)))
                continue
            raise
    assert last_exc is not None
    raise last_exc


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write bytes to `path` via a unique sibling temp file and os.replace."""
    target = Path(path)
    with_win_retry(lambda: target.parent.mkdir(parents=True, exist_ok=True))
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
        with_win_retry(lambda: os.replace(tmp_path, target))
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Atomically write text to `path` via a unique sibling temp file and os.replace."""
    target = Path(path)
    with_win_retry(lambda: target.parent.mkdir(parents=True, exist_ok=True))
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp_path, "w", encoding=encoding) as fh:
            fh.write(text)
            fh.flush()
        with_win_retry(lambda: os.replace(tmp_path, target))
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    """Terminate a subprocess and any child/grandchild tree safely without flashing a console."""
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                **subprocess_no_window_kwargs(),
            )
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def _sleep_cancellable(delay: float, cancel_event: threading.Event | None) -> None:
    if cancel_event is None:
        time.sleep(delay)
        return
    if cancel_event.wait(delay):
        raise InterruptedError("Task cancelled")


def run_subprocess_safe(
    cmd: list[str],
    *,
    capture_output: bool = True,
    text: bool = False,
    timeout: float | None = 120,
    attempts: int = 7,
    cancel_event: threading.Event | None = None,
) -> subprocess.CompletedProcess[Any]:
    """Thread-safe, Windows-Defender-resilient, cancellable subprocess runner."""
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Task cancelled")

    resolved_cmd = list(cmd)
    if resolved_cmd:
        resolved_cmd[0] = resolve_binary(resolved_cmd[0])

    extra_kw = subprocess_no_window_kwargs()
    last_res: subprocess.CompletedProcess[Any] | None = None
    last_exc: BaseException | None = None
    stderr_lock_retries = 0
    max_stderr_lock_retries = 3
    poll_slice = 0.25

    for i in range(max(1, attempts)):
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Task cancelled")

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

            deadline = (time.monotonic() + timeout) if timeout is not None else None
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    _kill_process_tree(proc)
                    try:
                        proc.communicate(timeout=5)
                    except Exception:
                        pass
                    raise InterruptedError("Task cancelled")

                if cancel_event is None:
                    wait_slice = timeout
                else:
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            _kill_process_tree(proc)
                            try:
                                proc.communicate(timeout=5)
                            except Exception:
                                pass
                            raise subprocess.TimeoutExpired(resolved_cmd, timeout)
                        wait_slice = min(poll_slice, remaining)
                    else:
                        wait_slice = poll_slice

                try:
                    out, err = proc.communicate(timeout=wait_slice)
                    break
                except subprocess.TimeoutExpired:
                    if cancel_event is None:
                        _kill_process_tree(proc)
                        try:
                            proc.communicate(timeout=5)
                        except Exception:
                            pass
                        raise
                    if deadline is not None and time.monotonic() >= deadline:
                        _kill_process_tree(proc)
                        try:
                            proc.communicate(timeout=5)
                        except Exception:
                            pass
                        raise subprocess.TimeoutExpired(resolved_cmd, timeout)

            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Task cancelled")

            res = subprocess.CompletedProcess(resolved_cmd, proc.returncode, out, err)
            last_res = res

            # Only retry FFmpeg stderr on genuine transient sharing-lock indicators (capped at 3 retries)
            err_str = (err if isinstance(err, str) else (err or b"").decode("utf-8", errors="ignore")).lower()
            if (
                res.returncode != 0
                and i < attempts - 1
                and stderr_lock_retries < max_stderr_lock_retries
                and any(ind in err_str for ind in _STDERR_LOCK_INDICATORS)
            ):
                stderr_lock_retries += 1
                _sleep_cancellable(min(2.0, 0.20 * (1.6 ** i)), cancel_event)
                continue

            return res
        except InterruptedError:
            raise
        except OSError as exc:
            last_exc = exc
            if i < attempts - 1 and is_win_sharing_violation(exc):
                _sleep_cancellable(min(2.4, 0.20 * (1.65 ** i)), cancel_event)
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
    with _WARMUP_LOCK:
        if _FFMPEG_WARMED_UP:
            return
        try:
            res = run_subprocess_safe(["ffmpeg", "-version"], capture_output=True, timeout=15, attempts=6)
            if res.returncode == 0:
                _FFMPEG_WARMED_UP = True
        except Exception:
            pass


def configure_runtime_environment() -> None:
    """Configure Windows Taskbar AppUserModelID, portable FFmpeg PATH, and Playwright browser paths."""
    root = app_root()
    bundled = bundle_root()
    ffmpeg_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"

    # Keep app-local bin dirs ahead of PATH ONLY when bundled ffmpeg actually resides there
    local_bins: list[Path] = [
        root / "bin",
        root / "ffmpeg" / "bin",
        bundled / "bin",
    ]
    append_candidates: list[Path] = []

    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        user_prof = os.environ.get("USERPROFILE", "")
        if local_app:
            la = Path(local_app)
            append_candidates.append(la / "Microsoft" / "WinGet" / "Links")
            winget_pkgs = la / "Microsoft" / "WinGet" / "Packages"
            if winget_pkgs.is_dir():
                try:
                    for pkg_dir in winget_pkgs.iterdir():
                        if pkg_dir.is_dir() and "ffmpeg" in pkg_dir.name.lower():
                            for ff_exe in pkg_dir.rglob("ffmpeg.exe"):
                                append_candidates.append(ff_exe.parent)
                except OSError:
                    pass
                for pattern in ("*/bin/ffmpeg.exe", "*/*/bin/ffmpeg.exe"):
                    try:
                        for ff_exe in winget_pkgs.glob(pattern):
                            append_candidates.append(ff_exe.parent)
                    except OSError:
                        pass
        if user_prof:
            append_candidates.append(Path(user_prof) / "scoop" / "shims")
        append_candidates.extend([
            Path(r"C:\ffmpeg\bin"),
            Path(r"C:\ProgramData\chocolatey\bin"),
        ])

        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("vn.mesale.threadsstudiopro")
        except Exception:
            pass
    else:
        append_candidates.extend([
            Path.home() / ".local" / "bin",
            Path("/opt/homebrew/bin"),
            Path("/usr/local/bin"),
        ])

    cur_path = os.environ.get("PATH", "")
    cur_parts = [part for part in cur_path.split(os.pathsep) if part] if cur_path else []
    seen = {os.path.normcase(part) for part in cur_parts}

    prepend: list[str] = []
    for p in local_bins:
        if (p / ffmpeg_name).is_file():
            s = str(p)
            key = os.path.normcase(s)
            if key not in seen:
                prepend.append(s)
                seen.add(key)

    append: list[str] = []
    for p in append_candidates:
        if p.is_dir():
            s = str(p)
            key = os.path.normcase(s)
            if key not in seen:
                append.append(s)
                seen.add(key)

    if prepend or append:
        os.environ["PATH"] = os.pathsep.join(prepend + cur_parts + append)

    portable_browsers = root / "browsers"
    if portable_browsers.exists() and "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(portable_browsers)
