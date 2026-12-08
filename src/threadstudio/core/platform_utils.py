"""Cross-platform runtime helpers for Windows (.exe / portable), macOS, and Linux."""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import subprocess
import sys
from typing import Any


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


def configure_runtime_environment() -> None:
    """Configure Windows Taskbar AppUserModelID, portable FFmpeg PATH, and Playwright browser paths."""
    root = app_root()
    bundled = bundle_root()

    # 1. Prepend portable & common OS binary locations so ffmpeg/ffprobe are always discovered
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

        # Set explicit Windows AppUserModelID so Taskbar displays our custom studio icon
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

    # 2. Support portable Playwright browsers folder (`<app_root>/browsers`) if shipped alongside EXE
    portable_browsers = root / "browsers"
    if portable_browsers.exists() and "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(portable_browsers)
