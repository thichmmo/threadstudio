# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for building standalone ThreadsStudioPro.exe on Windows x64."""
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules, copy_metadata

ROOT = Path(SPECPATH).resolve()

datas = []
binaries = []
hiddenimports = [
    "PyQt6.QtCore",
    "PyQt6.QtGui",
    "PyQt6.QtWidgets",
    "PyQt6.QtMultimedia",
    "PyQt6.QtMultimediaWidgets",
    "PyQt6.QtSvg",
    "PIL._tkinter_finder",
]

for pkg in ("fluent_blue", "capcut_tts_api", "edge_tts", "soundfile", "playwright"):
    try:
        p_datas, p_bins, p_hidden = collect_all(pkg)
        datas += p_datas
        binaries += p_bins
        hiddenimports += p_hidden
    except Exception:
        pass

for meta_pkg in ("fluent-blue", "edge-tts", "playwright", "soundfile", "aiohttp", "requests"):
    try:
        datas += copy_metadata(meta_pkg)
    except Exception:
        pass

hiddenimports += collect_submodules("threadstudio")

icon_ico = ROOT / "assets" / "app_icon.ico"

a = Analysis(
    [str(ROOT / "run_studio.py")],
    pathex=[str(ROOT / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=list(dict.fromkeys(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "scipy", "IPython", "pytest"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ThreadsStudioPro",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(icon_ico) if icon_ico.exists() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="ThreadsStudioPro",
)
