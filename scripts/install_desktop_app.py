"""Create a native macOS Desktop .app bundle (`Threads Studio Pro.app`) with custom Retina icon."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

os.environ.setdefault("FLUENT_BLUE_QT_BINDING", "PyQt6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
DESKTOP_APP = Path.home() / "Desktop" / "Threads Studio Pro.app"
ICON_PNG = ROOT / "assets" / "app_icon.png"


def render_app_icon_png(dest_png: Path) -> None:
    """Render a sleek 1024x1024 macOS squircle icon for Threads Studio Pro."""
    from fluent_blue.compatibility.qt import (
        QColor,
        QFont,
        QGuiApplication,
        QImage,
        QLinearGradient,
        QPainter,
        QPainterPath,
        QPen,
        QPointF,
        QRectF,
        Qt,
    )

    _app = QGuiApplication.instance() or QGuiApplication([])
    size = 1024
    img = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(QColor(0, 0, 0, 0))

    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    # macOS Big Sur / Sequoia standard squircle inset (824x824 centered inside 1024x1024)
    pad = 100.0
    box = QRectF(pad, pad, size - 2 * pad, size - 2 * pad)
    radius = 185.0

    # Subtle outer glow / shadow
    shadow_rect = QRectF(pad, pad + 14, size - 2 * pad, size - 2 * pad)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(0, 0, 0, 90))
    p.drawRoundedRect(shadow_rect, radius, radius)

    # Rich dark studio gradient background
    bg_grad = QLinearGradient(QPointF(pad, pad), QPointF(size - pad, size - pad))
    bg_grad.setColorAt(0.0, QColor("#182036"))
    bg_grad.setColorAt(0.55, QColor("#0F1524"))
    bg_grad.setColorAt(1.0, QColor("#1E162B"))
    p.setBrush(bg_grad)
    p.setPen(QPen(QColor(255, 255, 255, 42), 5.0))
    p.drawRoundedRect(box, radius, radius)

    # Stylized 9:16 vertical video frame inside the icon
    frame_rect = QRectF(332, 208, 360, 560)
    frame_grad = QLinearGradient(QPointF(332, 208), QPointF(692, 768))
    frame_grad.setColorAt(0.0, QColor(59, 130, 246, 55))
    frame_grad.setColorAt(1.0, QColor(249, 115, 22, 65))
    p.setBrush(frame_grad)
    p.setPen(QPen(QColor(255, 255, 255, 95), 7.0))
    p.drawRoundedRect(frame_rect, 48, 48)

    # Clean white Threads card mini-mockup at top of 9:16 frame
    card_rect = QRectF(368, 252, 288, 170)
    p.setBrush(QColor(255, 255, 255, 245))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(card_rect, 28, 28)

    # Avatar dot + text bars inside mini Threads card
    p.setBrush(QColor("#2563EB"))
    p.drawEllipse(QRectF(392, 276, 40, 40))
    p.setBrush(QColor("#1E293B"))
    p.drawRoundedRect(QRectF(446, 286, 150, 18), 9, 9)
    p.setBrush(QColor("#64748B"))
    p.drawRoundedRect(QRectF(392, 336, 236, 16), 8, 8)
    p.drawRoundedRect(QRectF(392, 366, 186, 16), 8, 8)

    # Vibrant Play triangle in the lower half of the 9:16 frame
    play_grad = QLinearGradient(QPointF(455, 470), QPointF(590, 610))
    play_grad.setColorAt(0.0, QColor("#FF7A18"))
    play_grad.setColorAt(1.0, QColor("#F97316"))
    play_path = QPainterPath()
    play_path.moveTo(468, 478)
    play_path.lineTo(586, 548)
    play_path.lineTo(468, 618)
    play_path.closeSubpath()
    p.setBrush(play_grad)
    p.drawPath(play_path)

    # Official Mê Sale bag badge in bottom-right corner if available
    bag_logo = ROOT / "assets" / "mesale" / "mesale_app_avatar.png"
    badge_rect = QRectF(610, 612, 184, 184)
    p.setBrush(QColor("#FFFFFF"))
    p.setPen(QPen(QColor("#F97316"), 8.0))
    p.drawRoundedRect(badge_rect, 46, 46)
    if bag_logo.exists():
        logo_img = QImage(str(bag_logo))
        if not logo_img.isNull():
            p.drawImage(QRectF(626, 628, 152, 152), logo_img)
    else:
        font = QFont("Helvetica Neue", 64, QFont.Weight.Bold)
        p.setFont(font)
        p.setPen(QColor("#EA580C"))
        p.drawText(badge_rect, int(Qt.AlignmentFlag.AlignCenter), "M")

    p.end()
    dest_png.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(dest_png), "PNG")


def build_icns(src_png: Path, dest_icns: Path) -> None:
    """Convert 1024x1024 PNG into native Apple .icns bundle via sips + iconutil."""
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "AppIcon.iconset"
        iconset.mkdir(parents=True, exist_ok=True)
        sizes = [16, 32, 128, 256, 512]
        for sz in sizes:
            subprocess.run(
                ["sips", "-z", str(sz), str(sz), str(src_png), "--out", str(iconset / f"icon_{sz}x{sz}.png")],
                check=True,
                capture_output=True,
            )
            sz2 = sz * 2
            subprocess.run(
                ["sips", "-z", str(sz2), str(sz2), str(src_png), "--out", str(iconset / f"icon_{sz}x{sz}@2x.png")],
                check=True,
                capture_output=True,
            )
        dest_icns.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(dest_icns)], check=True, capture_output=True)


def create_desktop_app() -> Path:
    render_app_icon_png(ICON_PNG)

    if DESKTOP_APP.exists():
        shutil.rmtree(DESKTOP_APP)

    contents = DESKTOP_APP / "Contents"
    macos_dir = contents / "MacOS"
    res_dir = contents / "Resources"
    macos_dir.mkdir(parents=True, exist_ok=True)
    res_dir.mkdir(parents=True, exist_ok=True)

    build_icns(ICON_PNG, res_dir / "AppIcon.icns")

    info_plist = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDisplayName</key>
    <string>Threads Studio Pro</string>
    <key>CFBundleExecutable</key>
    <string>ThreadsStudioApp</string>
    <key>CFBundleIconFile</key>
    <string>AppIcon</string>
    <key>CFBundleIdentifier</key>
    <string>vn.mesale.threadsstudiopro</string>
    <key>CFBundleInfoDictionaryVersion</key>
    <string>6.0</string>
    <key>CFBundleName</key>
    <string>Threads Studio Pro</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>2.0</string>
    <key>CFBundleVersion</key>
    <string>2.0</string>
    <key>LSMinimumSystemVersion</key>
    <string>11.0</string>
    <key>LSUIElement</key>
    <true/>
    <key>NSHighResolutionCapable</key>
    <true/>
</dict>
</plist>
"""
    (contents / "Info.plist").write_text(info_plist, encoding="utf-8")

    venv_python = ROOT / ".venv" / "bin" / "python"
    log_file = ROOT / "user_data" / "studio_gui.log"
    launcher_script = f"""#!/bin/bash
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
export PYTHONIOENCODING="utf-8"
export FLUENT_BLUE_QT_BINDING="PyQt6"
cd "{ROOT}" || exit 1
mkdir -p "{ROOT / 'user_data'}"
exec "{venv_python}" "{ROOT / 'run_studio.py'}" >> "{log_file}" 2>&1
"""
    exe_path = macos_dir / "ThreadsStudioApp"
    exe_path.write_text(launcher_script, encoding="utf-8")
    exe_path.chmod(exe_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    subprocess.run(["xattr", "-cr", str(DESKTOP_APP)], capture_output=True)
    subprocess.run(["touch", str(DESKTOP_APP)], capture_output=True)
    return DESKTOP_APP


def main() -> None:
    if sys.platform != "darwin":
        print(
            "install_desktop_app.py is macOS-only (.app bundle creation requires macOS tools).\n"
            "On Windows, please run 1_Cai_Dat_Windows.bat to install and create the Desktop shortcut.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    out = create_desktop_app()
    print(f"Created Desktop app: {out}")


if __name__ == "__main__":
    main()
