"""High-craft Mê Sale Safe-Zone Banner, CTA Outro builder, and Animated UI Showcase renderer.

Designed specifically for TikTok/Reels/Shorts Safe-Zone compliance (Kiểu Fix 1):
- Clears right-side action buttons (x <= 956 on 1080px width) and bottom caption/music bar (y <= 1416).
- Uses cleaned official Mê Sale logo assets in `assets/mesale/` (stripped of competitor platform names).
- 100% vector geometry via QPainter + soft Gaussian shadows, zero cheap system emojis, zero URLs.
"""
from __future__ import annotations

from functools import lru_cache
import inspect
import math
import os
from pathlib import Path
import random
import shutil
import sys
import threading
import uuid

import numpy as np
from PIL import Image, ImageFilter
from fluent_blue.compatibility import qt as _qt_compat
from fluent_blue.compatibility.qt import (
    QBrush,
    QColor,
    QFont,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPointF,
    QRectF,
    Qt,
)

_QtGui = getattr(_qt_compat, "QtGui", None)
QRadialGradient = getattr(_qt_compat, "QRadialGradient", None) or getattr(_QtGui, "QRadialGradient", None)
if QRadialGradient is None:
    from PyQt6.QtGui import QRadialGradient  # type: ignore[assignment]

from ..core.models import LayoutConfig, SegmentItem
from ..core.platform_utils import QT_RENDER_LOCK, asset_path, run_subprocess_safe, with_win_retry

_UI_FONT_FAMILY = "Helvetica Neue" if sys.platform == "darwin" else "Segoe UI"
_UI_FONT_FAMILIES = (
    ["Helvetica Neue", "Apple Color Emoji", "Arial"]
    if sys.platform == "darwin"
    else ["Segoe UI", "Segoe UI Emoji", "Arial"]
)

_LOGO_BYTES_CACHE: dict[str, bytes] = {}
_LOGO_CACHE_LOCK = threading.Lock()

# Rotating pool of natural, 100% TikTok Anti-Ban Algospeak closing CTAs
MESALE_CTA_POOL: list[tuple[str, str]] = [
    (
        "Nhắn nhẹ hội hay chốt đơn Sàn Cam với Tóp Tóp: trước khi đặt nhớ dán link 3 giây qua Mê Sale bên dưới nha, "
        "giữ nguyên mọi mã ưu đãi mà cuối tháng gom lại cả khúc lúa uống trà sữa đó! 🧡💙",
        "Nhắn nhẹ hội hay chốt đơn Sàn Cam với Tóp Tóp, trước khi đặt nhớ dán link ba giây qua Mê Sale bên dưới nha, "
        "giữ nguyên mọi ưu đãi mà cuối tháng gom lại cả khúc lúa uống trà sữa đó!",
    ),
    (
        "Mách nhỏ mấy bà hay săn đồ đêm khuya trên Sàn Cam với Tóp Tóp nè: nhớ copy đường dẫn dán qua Mê Sale ở dưới trước khi đặt, "
        "vẫn áp đủ mã giảm sẵn có mà còn tích thêm lúa vào ống heo cực hời luôn!",
        "Mách nhỏ mấy bà hay săn đồ đêm khuya trên Sàn Cam với Tóp Tóp nè, nhớ sao chép đường dẫn dán qua Mê Sale ở dưới trước khi đặt, "
        "vẫn áp đủ mã giảm sẵn có mà còn tích thêm lúa vào ống heo cực hời luôn!",
    ),
    (
        "Bà nào tháng nào cũng chốt đơn mỏi tay thì nhớ ghé bảo bối Mê Sale bên dưới nha — "
        "chỉ mất 3 giây dán link trước khi đặt là mỗi đơn lại gom về một ít lúa đổi trà sữa full topping! ✨",
        "Bà nào tháng nào cũng chốt đơn mỏi tay thì nhớ ghé bảo bối Mê Sale bên dưới nha, "
        "chỉ mất ba giây dán link trước khi đặt là mỗi đơn lại gom về một ít lúa đổi trà sữa đó!",
    ),
]


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Task cancelled")


def _make_font(px: int, weight: QFont.Weight = QFont.Weight.Bold) -> QFont:
    f = QFont(_UI_FONT_FAMILY)
    f.setFamilies(_UI_FONT_FAMILIES)
    f.setPixelSize(px)
    f.setWeight(weight)
    return f


def _qimage_to_pil(qimg: QImage) -> Image.Image:
    if qimg.isNull() or qimg.width() <= 0 or qimg.height() <= 0:
        return Image.new("RGBA", (1, 1), (0, 0, 0, 0))
    conv = qimg.convertToFormat(QImage.Format.Format_RGBA8888)
    if conv.isNull() or conv.width() <= 0 or conv.height() <= 0:
        return Image.new("RGBA", (1, 1), (0, 0, 0, 0))
    ptr = conv.bits()
    if ptr is None:
        return Image.new("RGBA", (1, 1), (0, 0, 0, 0))
    ptr.setsize(conv.height() * conv.bytesPerLine())
    arr = np.frombuffer(ptr, np.uint8).reshape((conv.height(), conv.bytesPerLine() // 4, 4))
    return Image.fromarray(arr[:, : conv.width(), :].copy(), "RGBA")


def _pil_to_qimage(im: Image.Image) -> QImage:
    rgba = im.convert("RGBA")
    data = rgba.tobytes("raw", "RGBA")
    qimg = QImage(data, rgba.width, rgba.height, rgba.width * 4, QImage.Format.Format_RGBA8888)
    return qimg.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)


def _save_qimage_png(qimg: QImage, path: Path, *, atomic: bool = False) -> None:
    """Save QImage to PNG with Windows lock retry and size verification."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if not atomic:
        def _direct_save() -> None:
            with QT_RENDER_LOCK:
                ok = qimg.save(str(path), "PNG")
            if not ok or not path.is_file() or path.stat().st_size <= 0:
                raise PermissionError(f"Permission denied: QImage.save() failed for {path}")

        with_win_retry(_direct_save, attempts=4)
        return

    tmp = path.with_name(f".{path.stem}.{uuid.uuid4().hex[:8]}.tmp.png")
    try:
        def _tmp_save() -> None:
            with QT_RENDER_LOCK:
                ok = qimg.save(str(tmp), "PNG")
            if not ok or not tmp.is_file() or tmp.stat().st_size <= 0:
                raise PermissionError(f"Permission denied: QImage.save() failed for {tmp}")

        with_win_retry(_tmp_save, attempts=4)
        with_win_retry(lambda: os.replace(str(tmp), str(path)))
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


@lru_cache(maxsize=32)
def _build_shadow_rgba(
    rw: int,
    rh: int,
    radius_tenths: int,
    blur_px: int,
    color: tuple[int, int, int, int],
) -> tuple[bytes, int, int, int]:
    """Build and cache immutable RGBA bytes for a blurred rounded-rect shadow."""
    pad = blur_px * 2 + 8
    w = rw + pad * 2
    h = rh + pad * 2
    if w <= 4 or h <= 4:
        return b"", 0, 0, pad

    radius = radius_tenths / 10.0
    with QT_RENDER_LOCK:
        tmp = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
        tmp.fill(Qt.GlobalColor.transparent)
        tp = QPainter(tmp)
        try:
            tp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p = QPainterPath()
            p.addRoundedRect(QRectF(float(pad), float(pad), float(rw), float(rh)), radius, radius)
            tp.fillPath(p, QColor(*color))
        finally:
            tp.end()
        pil_tmp = _qimage_to_pil(tmp)

    blurred = pil_tmp.filter(ImageFilter.GaussianBlur(radius=blur_px * 0.5)).convert("RGBA")
    return blurred.tobytes("raw", "RGBA"), blurred.width, blurred.height, pad


def _draw_soft_shadow(
    painter: QPainter,
    rect: QRectF,
    radius: float,
    blur_px: int = 16,
    offset_y: float = 7.0,
    color: tuple[int, int, int, int] = (8, 15, 32, 115),
) -> None:
    rw = int(round(rect.width()))
    rh = int(round(rect.height()))
    if rw <= 0 or rh <= 0:
        return
    raw, w, h, pad = _build_shadow_rgba(rw, rh, int(round(radius * 10.0)), blur_px, color)
    if not raw or w <= 0 or h <= 0:
        return
    shadow_src = QImage(raw, w, h, w * 4, QImage.Format.Format_RGBA8888)
    shadow_img = shadow_src.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    painter.drawImage(QPointF(rect.x() - pad, rect.y() - pad + offset_y), shadow_img)


def _load_mesale_logo_bytes(kind: str = "full") -> bytes | None:
    """Load and cache immutable raw PNG bytes (never caches missing/corrupt fallback)."""
    with _LOGO_CACHE_LOCK:
        cached = _LOGO_BYTES_CACHE.get(kind)
    if cached is not None:
        return cached

    fname = "logo_full_clean.png" if kind == "full" else "logo_bag_clean.png"
    p = asset_path("mesale", fname)
    if not p.is_file():
        return None
    try:
        raw = p.read_bytes()
    except OSError:
        return None
    if not raw:
        return None

    with QT_RENDER_LOCK:
        probe = QImage.fromData(raw)
        ok = not probe.isNull()
    if not ok:
        return None

    with _LOGO_CACHE_LOCK:
        _LOGO_BYTES_CACHE[kind] = raw
    return raw


def _load_mesale_logo(kind: str = "full") -> QImage:
    """Return a fresh thread-local QImage decoded from cached PNG bytes."""
    raw = _load_mesale_logo_bytes(kind)
    if raw:
        img = QImage.fromData(raw)
        if not img.isNull():
            return img
    fallback = QImage(160, 160, QImage.Format.Format_ARGB32_Premultiplied)
    fallback.fill(Qt.GlobalColor.transparent)
    return fallback


def mesale_avatar_path() -> str:
    p = asset_path("mesale", "mesale_app_avatar.png")
    return str(p) if p.is_file() else ""


def build_mesale_cta_segment(index_seed: int | None = None) -> SegmentItem:
    """Create a natural Anti-Ban spoken & visual Threads CTA segment for Mê Sale."""
    if index_seed is None:
        raw_txt, spoken_txt = random.choice(MESALE_CTA_POOL)
    else:
        raw_txt, spoken_txt = MESALE_CTA_POOL[index_seed % len(MESALE_CTA_POOL)]

    return SegmentItem(
        seg_id="cta_mesale",
        is_root_post=False,
        username="meo.san.deal",
        avatar_local=mesale_avatar_path(),
        raw_text=raw_txt,
        spoken_text=spoken_txt,
        likes=random.randint(3200, 6800),
        replies=random.randint(110, 240),
        reposts=random.randint(180, 420),
    )


def _draw_four_point_star(p: QPainter, cx: float, cy: float, r: float, color: QColor) -> None:
    p.save()
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)
    inner = r * 0.28
    pts = [
        QPointF(cx, cy - r),
        QPointF(cx + inner, cy - inner),
        QPointF(cx + r, cy),
        QPointF(cx + inner, cy + inner),
        QPointF(cx, cy + r),
        QPointF(cx - inner, cy + inner),
        QPointF(cx - r, cy),
        QPointF(cx - inner, cy - inner),
    ]
    path = QPainterPath()
    path.moveTo(pts[0])
    for pt in pts[1:]:
        path.lineTo(pt)
    path.closeSubpath()
    p.drawPath(path)
    p.restore()


def _draw_five_stars(p: QPainter, x: float, cy: float, star_r: float, color: QColor) -> float:
    p.save()
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)
    step = star_r * 2.15
    for idx in range(5):
        scx = x + star_r + idx * step
        path = QPainterPath()
        for k in range(10):
            ang = -math.pi / 2 + k * (math.pi / 5)
            rad = star_r if k % 2 == 0 else star_r * 0.44
            px = scx + math.cos(ang) * rad
            py = cy + math.sin(ang) * rad
            if k == 0:
                path.moveTo(px, py)
            else:
                path.lineTo(px, py)
        path.closeSubpath()
        p.drawPath(path)
    p.restore()
    return x + 5 * step


def _draw_search_magnifier(p: QPainter, cx: float, cy: float, r: float, color: QColor) -> None:
    p.save()
    pen = QPen(color, max(2.6, r * 0.28), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    cr = r * 0.68
    p.drawEllipse(QPointF(cx - r * 0.14, cy - r * 0.14), cr, cr)
    p.drawLine(QPointF(cx + cr * 0.52, cy + cr * 0.52), QPointF(cx + r * 0.82, cy + r * 0.82))
    p.restore()


def _fit_single_line_text(
    painter: QPainter,
    text: str,
    max_w: int,
    max_px: int,
    min_px: int,
    weight: QFont.Weight,
) -> tuple[QFont, str]:
    """Shrink font size from max_px down to min_px until text fits max_w, then elide as guard."""
    limit_w = max(24, max_w)
    chosen_font = _make_font(min_px, weight)
    for px in range(max_px, min_px - 1, -1):
        cand = _make_font(px, weight)
        painter.setFont(cand)
        if painter.fontMetrics().horizontalAdvance(text) <= limit_w:
            chosen_font = cand
            break
    painter.setFont(chosen_font)
    elided = painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, limit_w)
    return chosen_font, elided


def _purge_png_frames(frames_dir: Path) -> None:
    """Delete any stale PNG frames before rendering a fresh sequence."""
    frames_dir.mkdir(parents=True, exist_ok=True)
    for old_png in frames_dir.glob("*.png"):
        try:
            old_png.unlink()
        except OSError:
            pass


def _run_ffmpeg_frames(
    *,
    frames_dir: Path,
    frame_pattern: str,
    fps: int,
    codec_args: list[str],
    out_file: Path,
    timeout: float = 120,
    cancel_event: threading.Event | None = None,
):
    """Run FFmpeg image2 encoding safely even when user/output directories contain '%'."""
    abs_out = str(out_file.resolve())
    sig_params = inspect.signature(run_subprocess_safe).parameters
    supports_cwd = "cwd" in sig_params or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in sig_params.values()
    )

    if supports_cwd:
        cmd = [
            "ffmpeg", "-y",
            "-framerate", str(fps),
            "-i", frame_pattern,
            *codec_args,
            abs_out,
        ]
        return run_subprocess_safe(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(frames_dir),
            cancel_event=cancel_event,
        )

    # Fallback when run_subprocess_safe lacks `cwd`: escape literal '%' in directory path for image2 printf
    escaped_dir = str(frames_dir.resolve()).replace("%", "%%")
    cmd = [
        "ffmpeg", "-y",
        "-framerate", str(fps),
        "-i", f"{escaped_dir}{os.sep}{frame_pattern}",
        *codec_args,
        abs_out,
    ]
    return run_subprocess_safe(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        cancel_event=cancel_event,
    )


def render_mesale_banner_qimage(
    layout: LayoutConfig,
    *,
    shimmer_phase: float = -1.0,
    with_shadow: bool = True,
) -> QImage:
    """Render the clean 2-line Kiểu Fix 1 Safe-Zone Mê Sale Bottom CTA Banner.

    Default width 77% of 1080 = 832px (centered x=124..956), height 132px.
    Contains ONLY:
    - Left: Clean official Mê Sale icon squircle
    - Middle Line 1: Bold title (e.g. `Mê Sale: Mua sắm & Hoàn tiền`)
    - Middle Line 2: `★★★★★ 4.9  •  Dán link 3 giây trước khi mua`
    - Right: Sleek orange search pill `🔍 Mê Sale`
    """
    with QT_RENDER_LOCK:
        body_w = max(560, min(1020, int(round(1080.0 * (layout.mesale_banner_w_pct / 100.0))) & ~1))
        body_h = 132
        pad_x = 22 if with_shadow else 2
        pad_y = 22 if with_shadow else 2
        W = max(64, (body_w + pad_x * 2) & ~1)
        H = max(64, (body_h + pad_y * 2) & ~1)

        img = QImage(W, H, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)

        p = QPainter(img)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

            rect = QRectF(float(pad_x), float(pad_y), float(body_w), float(body_h))
            radius = 30.0
            if with_shadow:
                # 3*sigma (blur_px=10 -> sigma=5 -> 15px) + offset_y=4px = 19px < pad_y=22px (zero clipping)
                _draw_soft_shadow(p, rect, radius, blur_px=10, offset_y=4.0, color=(8, 15, 32, 110))

            path = QPainterPath()
            path.addRoundedRect(rect, radius, radius)

            is_light = layout.mesale_banner_theme == "light"
            if not is_light:
                bg = QLinearGradient(rect.left(), rect.top(), rect.right(), rect.bottom())
                bg.setColorAt(0.0, QColor(13, 22, 42, 246))
                bg.setColorAt(0.55, QColor(18, 36, 76, 246))
                bg.setColorAt(1.0, QColor(14, 24, 52, 246))
                p.fillPath(path, QBrush(bg))

                p.save()
                p.setClipPath(path)
                glow_l = QRadialGradient(QPointF(rect.left() + 68, rect.center().y()), 125)
                glow_l.setColorAt(0.0, QColor(255, 107, 0, 54))
                glow_l.setColorAt(1.0, QColor(255, 107, 0, 0))
                p.fillRect(rect, QBrush(glow_l))
                p.restore()
            else:
                bg = QLinearGradient(rect.topLeft(), rect.bottomRight())
                bg.setColorAt(0.0, QColor(255, 255, 255, 250))
                bg.setColorAt(1.0, QColor(248, 250, 252, 250))
                p.fillPath(path, QBrush(bg))

            if 0.0 <= shimmer_phase <= 1.0:
                p.save()
                p.setClipPath(path)
                sx = rect.left() - 150.0 + shimmer_phase * (rect.width() + 300.0)
                shim = QLinearGradient(sx, rect.top(), sx + 120.0, rect.bottom())
                shim.setColorAt(0.0, QColor(255, 255, 255, 0))
                shim.setColorAt(0.5, QColor(255, 255, 255, 46 if not is_light else 90))
                shim.setColorAt(1.0, QColor(255, 255, 255, 0))
                p.fillRect(rect, QBrush(shim))
                p.restore()

            border_grad = QLinearGradient(rect.left(), 0, rect.right(), 0)
            border_grad.setColorAt(0.0, QColor("#FF6B00"))
            border_grad.setColorAt(0.5, QColor("#F59E0B"))
            border_grad.setColorAt(1.0, QColor("#3B82F6"))
            p.setPen(QPen(QBrush(border_grad), 3.0))
            p.drawPath(path)

            # 1. Left Official Clean Mê Sale Icon Squircle (94x94)
            ic_size = 94.0
            icon_box = QRectF(rect.left() + 18.0, rect.center().y() - ic_size / 2.0, ic_size, ic_size)
            ic_path = QPainterPath()
            ic_path.addRoundedRect(icon_box, 22.0, 22.0)
            p.fillPath(ic_path, QColor("#FFFFFF"))
            p.setPen(QPen(QColor("#E2E8F0") if is_light else QColor(255, 255, 255, 215), 1.5))
            p.drawPath(ic_path)

            full_logo = _load_mesale_logo("full")
            if not full_logo.isNull():
                logo_s = full_logo.scaled(80, 80, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
                p.drawImage(
                    QPointF(icon_box.center().x() - logo_s.width() / 2.0, icon_box.center().y() - logo_s.height() / 2.0),
                    logo_s,
                )

            # 2. Right Search Pill ("🔍 Mê Sale")
            pill_w, pill_h = 186.0, 68.0
            cta_rect = QRectF(rect.right() - pill_w - 18.0, rect.center().y() - pill_h / 2.0, pill_w, pill_h)
            cta_path = QPainterPath()
            cta_path.addRoundedRect(cta_rect, 24.0, 24.0)
            cta_g = QLinearGradient(cta_rect.left(), cta_rect.top(), cta_rect.right(), cta_rect.bottom())
            cta_g.setColorAt(0.0, QColor("#FF7A18"))
            cta_g.setColorAt(1.0, QColor("#EA580C"))
            p.fillPath(cta_path, QBrush(cta_g))
            p.setPen(QPen(QColor(255, 255, 255, 140), 1.4))
            p.drawPath(cta_path)

            _draw_search_magnifier(p, cta_rect.left() + 31.0, cta_rect.center().y(), 13.5, QColor("#FFFFFF"))
            p.setFont(_make_font(23, QFont.Weight.Bold))
            p.setPen(QColor("#FFFFFF"))
            p.drawText(
                QRectF(cta_rect.left() + 52.0, cta_rect.top(), cta_rect.width() - 58.0, cta_rect.height()),
                int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                "Mê Sale",
            )
            _draw_four_point_star(p, cta_rect.right() - 18.0, cta_rect.top() + 16.0, 7.0, QColor("#FEF08A"))

            # 3. Clean 2-Line Vertically Centered Middle Column (auto-fit & elide against narrow widths)
            tx = icon_box.right() + 18.0
            tw = max(120.0, cta_rect.left() - tx - 14.0)
            title_str = (layout.mesale_banner_title or "Mê Sale: Săn Deal & Hoàn Lúa").strip()
            sub_str = (layout.mesale_banner_subtitle or "Dán link 3 giây trước khi đặt").strip()

            title_max_w = int(math.floor(tw))
            title_font, title_fit = _fit_single_line_text(
                p,
                title_str,
                title_max_w,
                max_px=27,
                min_px=17,
                weight=QFont.Weight.Bold,
            )
            p.setFont(title_font)
            p.setPen(QColor("#0F172A") if is_light else QColor("#FFFFFF"))
            p.drawText(
                QRectF(tx, rect.top() + 25.0, float(title_max_w), 40.0),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                title_fit,
            )

            star_y = rect.top() + 88.0
            star_end = _draw_five_stars(p, tx, star_y, 8.2, QColor("#FBBF24"))
            rating_font = _make_font(19, QFont.Weight.Bold)
            p.setFont(rating_font)
            p.setPen(QColor("#EA580C") if is_light else QColor("#FDE047"))
            rating_w = p.fontMetrics().horizontalAdvance("4.9")
            p.drawText(
                QRectF(star_end + 6.0, star_y - 16.0, float(rating_w + 8), 32.0),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                "4.9",
            )

            sub_x = star_end + 6.0 + float(rating_w) + 10.0
            sub_max_w = max(40, int(math.floor((tx + tw) - sub_x)))
            sub_label = f"•  {sub_str}"
            sub_font, sub_fit = _fit_single_line_text(
                p,
                sub_label,
                sub_max_w,
                max_px=20,
                min_px=14,
                weight=QFont.Weight.Medium,
            )
            p.setFont(sub_font)
            p.setPen(QColor("#475569") if is_light else QColor("#CBD5E1"))
            p.drawText(
                QRectF(sub_x, star_y - 17.0, float(sub_max_w), 34.0),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                sub_fit,
            )
        finally:
            p.end()

        return img


def render_mesale_banner_overlay_asset(
    layout: LayoutConfig,
    out_dir: Path,
    fps: int = 24,
    *,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Render either an animated shimmer RGBA .mov loop or a crisp static RGBA .png for FFmpeg."""
    _check_cancel(cancel_event)
    out_dir.mkdir(parents=True, exist_ok=True)
    if not layout.mesale_banner_shimmer:
        out_png = out_dir / "mesale_banner.png"
        static_img = render_mesale_banner_qimage(layout, shimmer_phase=-1.0, with_shadow=True)
        _save_qimage_png(static_img, out_png, atomic=True)
        return out_png

    frames_dir = out_dir / "banner_frames"
    _purge_png_frames(frames_dir)
    loop_sec = 4.0
    n_frames = max(24, int(round(loop_sec * fps)))
    static_img = render_mesale_banner_qimage(layout, shimmer_phase=-1.0, with_shadow=True)
    out_mov = out_dir / "mesale_banner_shimmer.mov"

    try:
        # Encode the static banner PNG bytes ONCE and reuse raw bytes for frames 33..95
        static_tmp = frames_dir / "_static_base.png"
        _save_qimage_png(static_img, static_tmp, atomic=False)
        static_png_bytes = with_win_retry(static_tmp.read_bytes)
        try:
            static_tmp.unlink()
        except OSError:
            pass

        for i in range(n_frames):
            _check_cancel(cancel_event)
            t = i / n_frames
            frame_path = frames_dir / f"bf_{i:04d}.png"
            if t <= 0.34:
                qimg = render_mesale_banner_qimage(layout, shimmer_phase=(t / 0.34), with_shadow=True)
                _save_qimage_png(qimg, frame_path, atomic=False)
            else:
                def _write_static(p: Path = frame_path, data: bytes = static_png_bytes) -> None:
                    p.write_bytes(data)
                    if not p.is_file() or p.stat().st_size <= 0:
                        raise PermissionError(f"Permission denied: failed to write static banner frame {p}")

                with_win_retry(_write_static, attempts=4)

        _check_cancel(cancel_event)
        res = _run_ffmpeg_frames(
            frames_dir=frames_dir,
            frame_pattern="bf_%04d.png",
            fps=fps,
            codec_args=["-c:v", "png"],
            out_file=out_mov,
            timeout=120,
            cancel_event=cancel_event,
        )
        _check_cancel(cancel_event)
        if res.returncode != 0 or not out_mov.is_file():
            out_png = out_dir / "mesale_banner.png"
            _save_qimage_png(static_img, out_png, atomic=True)
            return out_png
        return out_mov
    finally:
        shutil.rmtree(frames_dir, ignore_errors=True)


def _render_cta_phone_frame(phase: float, w: int, h: int) -> QImage:
    """Render a clean animated Titanium iPhone 'Dán Link 3 Giây' frame for the closing CTA beat."""
    w = max(64, int(w) & ~1)
    h = max(64, int(h) & ~1)
    with QT_RENDER_LOCK:
        canvas = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
        bg = QLinearGradient(0, 0, w, h)
        bg.setColorAt(0.0, QColor("#0F172A"))
        bg.setColorAt(0.5, QColor("#172554"))
        bg.setColorAt(1.0, QColor("#0B1120"))

        p = QPainter(canvas)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            p.fillRect(0, 0, w, h, QBrush(bg))

            # Scale smoothly around reference 832x614 box
            sc = min(w / 832.0, h / 614.0)
            p.save()
            p.translate((w - 832.0 * sc) * 0.5, (h - 614.0 * sc) * 0.5)
            p.scale(sc, sc)

            enter = 1.0 - (1.0 - min(1.0, phase / 0.22)) ** 3
            float_y = math.sin(phase * math.pi * 2.0) * 4.5

            # Left Titanium Phone Frame (x=22..364, crisp 18px gap before benefit cards at x=382..808)
            phone_x = 22.0
            phone_w = 342.0
            frame_rect = QRectF(phone_x, 26.0 + (1.0 - enter) * 26.0 + float_y * 0.4, phone_w, 562.0)
            _draw_soft_shadow(p, frame_rect, 46.0, blur_px=18, offset_y=10.0, color=(5, 10, 24, 135))

            bezel = QPainterPath()
            bezel.addRoundedRect(frame_rect, 46.0, 46.0)
            t_grad = QLinearGradient(frame_rect.topLeft(), frame_rect.bottomRight())
            t_grad.setColorAt(0.0, QColor("#64748B"))
            t_grad.setColorAt(0.5, QColor("#1E293B"))
            t_grad.setColorAt(1.0, QColor("#475569"))
            p.fillPath(bezel, QBrush(t_grad))
            p.setPen(QPen(QColor(255, 255, 255, 115), 1.8))
            p.drawPath(bezel)

            scr = frame_rect.adjusted(10, 10, -10, -10)
            scr_path = QPainterPath()
            scr_path.addRoundedRect(scr, 38.0, 38.0)
            p.save()
            p.setClipPath(scr_path)
            p.fillRect(scr, QColor("#F8FAFC"))

            # Royal Blue Header inside phone
            hdr = QRectF(scr.left(), scr.top(), scr.width(), 198.0)
            hg = QLinearGradient(hdr.topLeft(), hdr.bottomRight())
            hg.setColorAt(0.0, QColor("#2563EB"))
            hg.setColorAt(1.0, QColor("#1D4ED8"))
            p.fillRect(hdr, QBrush(hg))

            di = QRectF(scr.center().x() - 44.0, scr.top() + 10.0, 88.0, 22.0)
            dip = QPainterPath()
            dip.addRoundedRect(di, 11.0, 11.0)
            p.fillPath(dip, QColor("#090D16"))

            bag_logo = _load_mesale_logo("bag")
            tile = QRectF(scr.left() + 16.0, scr.top() + 44.0, 42.0, 42.0)
            tp = QPainterPath()
            tp.addRoundedRect(tile, 11.0, 11.0)
            p.fillPath(tp, QColor("#FFFFFF"))
            if not bag_logo.isNull():
                bs = bag_logo.scaled(34, 34, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
                p.drawImage(QPointF(tile.center().x() - bs.width() / 2.0, tile.center().y() - bs.height() / 2.0), bs)

            p.setFont(_make_font(20, QFont.Weight.Bold))
            p.setPen(QColor("#FFFFFF"))
            p.drawText(
                QRectF(scr.left() + 68.0, scr.top() + 48.0, scr.width() - 80.0, 30.0),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                "Chào Mê Sale",
            )

            # Balance card inside phone
            bal = QRectF(scr.left() + 16.0, scr.top() + 98.0, scr.width() - 32.0, 84.0)
            bp = QPainterPath()
            bp.addRoundedRect(bal, 18.0, 18.0)
            p.fillPath(bp, QColor(255, 255, 255, 38))
            p.setFont(_make_font(14, QFont.Weight.Medium))
            p.setPen(QColor("#DBEAFE"))
            p.drawText(
                QRectF(bal.left() + 14.0, bal.top() + 10.0, bal.width() - 28.0, 20.0),
                int(Qt.AlignmentFlag.AlignLeft),
                "Ống heo tích lũy",
            )

            count_val = 465000 + int(20900 * min(1.0, max(0.0, (phase - 0.35) / 0.45)))
            val_s = f"+{count_val:,}".replace(",", ".")
            p.setFont(_make_font(29, QFont.Weight.Black))
            p.setPen(QColor("#FFFFFF"))
            p.drawText(
                QRectF(bal.left() + 14.0, bal.top() + 32.0, bal.width() - 28.0, 42.0),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                val_s,
            )

            # White Paste Link Card inside phone
            act = QRectF(scr.left() + 14.0, scr.top() + 214.0, scr.width() - 28.0, 290.0)
            ap = QPainterPath()
            ap.addRoundedRect(act, 22.0, 22.0)
            p.fillPath(ap, QColor("#FFFFFF"))

            full_logo = _load_mesale_logo("full")
            if not full_logo.isNull():
                fl = full_logo.scaled(108, 84, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
                p.drawImage(QPointF(act.center().x() - fl.width() / 2.0, act.top() + 14.0), fl)

            inp = QRectF(act.left() + 12.0, act.top() + 112.0, act.width() - 24.0, 58.0)
            ip = QPainterPath()
            ip.addRoundedRect(inp, 15.0, 15.0)
            p.fillPath(ip, QColor("#F1F5F9"))
            p.setPen(QPen(QColor("#CBD5E1"), 1.4))
            p.drawPath(ip)

            inp_font = _make_font(15, QFont.Weight.DemiBold)
            p.setFont(inp_font)
            p.setPen(QColor("#0F172A") if phase > 0.22 else QColor("#64748B"))
            link_lbl = "Son Tint Rom&nd Juicy #06..." if phase > 0.22 else "Dán đường dẫn món đồ..."
            inp_text_rect = inp.adjusted(14, 0, -12, 0)
            link_fit = p.fontMetrics().elidedText(
                link_lbl, Qt.TextElideMode.ElideRight, max(40, int(inp_text_rect.width()))
            )
            p.drawText(
                inp_text_rect,
                int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                link_fit,
            )

            btn = QRectF(act.left() + 12.0, act.top() + 188.0, act.width() - 24.0, 68.0)
            btn_p = QPainterPath()
            btn_p.addRoundedRect(btn, 18.0, 18.0)
            bg_btn = QLinearGradient(btn.topLeft(), btn.bottomRight())
            bg_btn.setColorAt(0.0, QColor("#FF7A18"))
            bg_btn.setColorAt(1.0, QColor("#EA580C"))
            p.fillPath(btn_p, QBrush(bg_btn))
            p.setFont(_make_font(19, QFont.Weight.Bold))
            p.setPen(QColor("#FFFFFF"))
            p.drawText(btn, int(Qt.AlignmentFlag.AlignCenter), "Dán Link Ngay • 3 Giây")

            # Tap ripple ring
            if 0.30 < phase < 0.85:
                twave = (phase - 0.30) / 0.55
                rr = 16.0 + twave * 54.0
                ra = int((1.0 - twave) * 185)
                p.setPen(QPen(QColor(255, 255, 255, ra), 3.5))
                p.setBrush(QColor(255, 237, 213, ra // 3))
                p.drawEllipse(QPointF(btn.center().x() + 40.0, btn.center().y()), rr, rr)

            p.restore()  # phone screen clip

            # Right-side 3 Clean Floating Benefit Cards (x=382..808, separated cleanly from phone)
            cards_x = 382.0
            cards_w = 426.0
            cards = [
                (82.0 + float_y, "Dán Link Siêu Tốc 3 Giây", "Giữ nguyên 100% mã ưu đãi sẵn có", "#FF6B00", True),
                (246.0 - float_y * 0.7, "Sàn Cam & Tóp Tóp", "Chốt đơn như cũ • Lúa tự về", "#3B82F6", True),
                (410.0 + float_y * 0.8, "+20.9K Lúa Vừa Ghi Nhận", "Gom vài đơn dư ngay chầu trà sữa!", "#10B981", False),
            ]
            for idx_c, (cy, c_title, c_sub, accent, is_dark) in enumerate(cards):
                c_prog = min(1.0, max(0.0, (phase - idx_c * 0.10) / 0.25))
                if c_prog <= 0.01:
                    continue
                crect = QRectF(cards_x, cy + (1.0 - c_prog) * 22.0, cards_w, 118.0)
                _draw_soft_shadow(p, crect, 24.0, blur_px=14, offset_y=7.0, color=(8, 15, 32, 95))
                cpath = QPainterPath()
                cpath.addRoundedRect(crect, 24.0, 24.0)
                if is_dark:
                    p.fillPath(cpath, QColor(15, 23, 42, 242))
                    fg1, fg2 = QColor("#FFFFFF"), QColor("#CBD5E1")
                else:
                    p.fillPath(cpath, QColor(255, 255, 255, 248))
                    fg1, fg2 = QColor("#0F172A"), QColor("#475569")
                p.setPen(QPen(QColor(accent), 2.4))
                p.drawPath(cpath)

                # Accent badge dot on left
                dot_box = QRectF(crect.left() + 18.0, crect.center().y() - 26.0, 52.0, 52.0)
                dp = QPainterPath()
                dp.addRoundedRect(dot_box, 16.0, 16.0)
                p.fillPath(dp, QColor(accent))
                _draw_four_point_star(p, dot_box.center().x(), dot_box.center().y(), 14.0, QColor("#FFFFFF"))

                text_x = dot_box.right() + 14.0
                text_w = max(80.0, crect.right() - text_x - 16.0)

                ct_font, ct_fit = _fit_single_line_text(
                    p, c_title, int(text_w), max_px=22, min_px=16, weight=QFont.Weight.Bold
                )
                p.setFont(ct_font)
                p.setPen(fg1)
                p.drawText(
                    QRectF(text_x, crect.top() + 22.0, text_w, 34.0),
                    int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                    ct_fit,
                )

                cs_font, cs_fit = _fit_single_line_text(
                    p, c_sub, int(text_w), max_px=17, min_px=13, weight=QFont.Weight.Medium
                )
                p.setFont(cs_font)
                p.setPen(fg2)
                p.drawText(
                    QRectF(text_x, crect.top() + 60.0, text_w, 30.0),
                    int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                    cs_fit,
                )

            p.restore()
        finally:
            p.end()

        return canvas


def render_mesale_cta_showcase_mp4(
    dur_sec: float,
    w: int,
    h: int,
    out_mp4: Path,
    fps: int = 24,
    *,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Render an animated Mê Sale iPhone paste-link showcase clip sized to the exact sub-video box."""
    _check_cancel(cancel_event)
    w = max(64, int(w) & ~1)
    h = max(64, int(h) & ~1)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    frames_dir = out_mp4.parent / "cta_showcase_frames"
    _purge_png_frames(frames_dir)
    n_frames = max(12, int(round(dur_sec * fps)))

    try:
        for i in range(n_frames):
            _check_cancel(cancel_event)
            phase = i / max(1, n_frames - 1)
            frame = _render_cta_phone_frame(phase, w, h)
            _save_qimage_png(frame, frames_dir / f"cs_{i:04d}.png", atomic=False)

        _check_cancel(cancel_event)
        res = _run_ffmpeg_frames(
            frames_dir=frames_dir,
            frame_pattern="cs_%04d.png",
            fps=fps,
            codec_args=["-c:v", "libx264", "-preset", "ultrafast", "-crf", "19", "-pix_fmt", "yuv420p"],
            out_file=out_mp4,
            timeout=120,
            cancel_event=cancel_event,
        )
        _check_cancel(cancel_event)
        if res.returncode != 0 or not out_mp4.is_file():
            raise RuntimeError(f"Mê Sale CTA showcase failed: {(res.stderr or '')[-350:]}")
        return out_mp4
    finally:
        shutil.rmtree(frames_dir, ignore_errors=True)
