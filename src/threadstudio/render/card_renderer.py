"""Pixel-accurate Threads post/comment card renderer (1:1 match with Video 1 & Video 2).

Uses Qt's hardware-independent QImage + QPainter + QTextDocument so it runs thread-safely
inside background workers in ~5ms per card with full Vietnamese Unicode & color emoji support.
"""
from __future__ import annotations

import hashlib
import html
import math
import os
from pathlib import Path
import sys
import uuid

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
    QTextDocument,
    QTextOption,
)

_QtGui = getattr(_qt_compat, "QtGui", None)
QImageReader = getattr(_qt_compat, "QImageReader", None) or getattr(_QtGui, "QImageReader", None)
if QImageReader is None:
    from PyQt6.QtGui import QImageReader  # type: ignore[assignment]

from ..core.models import LayoutConfig, SegmentItem
from ..core.platform_utils import QT_RENDER_LOCK, with_win_retry

_CARD_FONT_FAMILY = "Helvetica Neue" if sys.platform == "darwin" else "Segoe UI"
_CARD_FONT_FAMILIES = (
    ["Helvetica Neue", "Apple Color Emoji", "Arial"]
    if sys.platform == "darwin"
    else ["Segoe UI", "Segoe UI Emoji", "Arial"]
)


def format_metric(n: int) -> str:
    if n >= 999_950:
        v = n / 1_000_000.0
        return f"{v:.1f}M".replace(".0M", "M")
    if n >= 1_000:
        v = n / 1_000.0
        return f"{v:.1f}K".replace(".0K", "K")
    return str(max(0, n))


def _load_image_upright(path_str: str) -> QImage:
    """Safely load a local image applying EXIF auto-orientation; guards empty/missing paths."""
    if not path_str:
        return QImage()
    p = Path(path_str)
    if not p.is_file():
        return QImage()
    reader = QImageReader(str(p))
    reader.setAutoTransform(True)
    loaded = reader.read()
    return loaded if not loaded.isNull() else QImage()


def _save_qimage_png(img: QImage, path: Path) -> None:
    """Atomically write a QImage as PNG via sibling temp file with Windows-lock retries."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.stem}.{uuid.uuid4().hex[:8]}.tmp.png")
    try:
        def _do_save() -> None:
            with QT_RENDER_LOCK:
                ok = img.save(str(tmp), "PNG")
            if not ok or not tmp.is_file() or tmp.stat().st_size <= 0:
                raise PermissionError(f"Permission denied: QImage.save() failed for {tmp}")

        with_win_retry(_do_save, attempts=4)
        with_win_retry(lambda: os.replace(str(tmp), str(path)))
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def render_threads_card_qimage(seg: SegmentItem, layout: LayoutConfig, *, base_width: int = 920) -> QImage:
    """Render one clean Threads card into an RGBA QImage ready for preview or PNG export."""
    with QT_RENDER_LOCK:
        is_dark = layout.card_theme == "dark"
        bg_col = QColor("#18181B") if is_dark else QColor("#FFFFFF")
        fg_col = QColor("#F4F4F5") if is_dark else QColor("#141414")
        muted_col = QColor("#A1A1AA") if is_dark else QColor("#262626")
        border_col = QColor("#2E2E34") if is_dark else QColor("#E4E4E7")

        pad_x = 40
        pad_top = 32
        pad_bottom = 30
        avatar_size = 58
        header_gap = 22
        content_w = base_width - pad_x * 2

        # Tiny 1x1 QImage locks measurement DPI to 96 DPI regardless of Windows display scaling
        measure_img = QImage(1, 1, QImage.Format.Format_ARGB32_Premultiplied)

        # Measure rich wrapped body text with smart height budget (auto-shrink tall cards above B-roll)
        has_body = bool(seg.raw_text.strip())
        doc: QTextDocument | None = None
        text_h = 0
        if has_body:
            text_budget_h = 260 if layout.sub_enabled else 420
            for font_px in (31, 27, 24, 21):
                doc = _build_body_doc(
                    seg.raw_text,
                    content_w,
                    fg_col,
                    font_px=font_px,
                    paint_device=measure_img,
                )
                text_h = math.ceil(doc.size().height())
                if text_h <= text_budget_h:
                    break

        # Optional attached image (chat meme / photo), loaded EXIF-upright with vertical height budget
        attached_qimg: QImage | None = None
        attached_draw_h = 0
        attached_draw_w = 0
        first_img_path = seg.image_locals[0] if seg.image_locals else ""
        if first_img_path:
            loaded = _load_image_upright(first_img_path)
            if not loaded.isNull() and loaded.width() > 0 and loaded.height() > 0:
                max_img_h = 340 if layout.sub_enabled else 460
                scale = min(content_w / loaded.width(), max_img_h / loaded.height())
                attached_draw_w = max(1, int(loaded.width() * scale))
                attached_draw_h = max(1, int(loaded.height() * scale))
                attached_qimg = loaded.scaled(
                    attached_draw_w,
                    attached_draw_h,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )

        footer_h = 44
        total_h = pad_top + avatar_size + header_gap + text_h
        if attached_qimg is not None:
            total_h += 18 + attached_draw_h
        total_h += 22 + footer_h + pad_bottom

        img = QImage(base_width, total_h, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)

        painter = QPainter(img)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

            radius = float(max(0, min(64, layout.card_radius_px)))
            card_rect = QRectF(0.5, 0.5, base_width - 1.0, total_h - 1.0)
            card_path = QPainterPath()
            if radius > 0.5:
                card_path.addRoundedRect(card_rect, radius, radius)
            else:
                card_path.addRect(card_rect)

            painter.fillPath(card_path, QBrush(bg_col))
            painter.setPen(QPen(border_col, 1.5))
            painter.drawPath(card_path)

            # 1. Avatar circle
            av_x = float(pad_x)
            av_y = float(pad_top)
            _draw_avatar(painter, seg, av_x, av_y, float(avatar_size))

            # 2. Top-right `@ threads` emblem + wordmark (drawn first so username gets exact available width)
            brand_left_x = _draw_threads_brand(painter, float(base_width - pad_x), av_y + avatar_size * 0.5, fg_col)

            # 3. Username (or privacy pill if `Che tên` enabled)
            uname_x = av_x + avatar_size + 18
            max_name_w = max(80, int(math.floor(brand_left_x - uname_x - 16)))
            if layout.hide_username:
                pill_col = QColor("#3F3F46") if is_dark else QColor("#D4D4D8")
                pill_path = QPainterPath()
                pill_w = min(float(max_name_w), min(240.0, max(120.0, len(seg.username) * 14.0)))
                pill_path.addRoundedRect(QRectF(uname_x, av_y + 17, pill_w, 24), 12, 12)
                painter.fillPath(pill_path, pill_col)
            else:
                u_font = QFont(_CARD_FONT_FAMILY, 1)
                u_font.setFamilies(_CARD_FONT_FAMILIES)
                u_font.setPixelSize(26)
                u_font.setWeight(QFont.Weight.DemiBold)
                painter.setFont(u_font)
                painter.setPen(fg_col)
                elided_name = painter.fontMetrics().elidedText(
                    seg.username, Qt.TextElideMode.ElideRight, max_name_w
                )
                painter.drawText(
                    QRectF(uname_x, av_y, float(max_name_w), float(avatar_size)),
                    int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                    elided_name,
                )

            # 4. Body text
            cursor_y = av_y + avatar_size + header_gap
            if doc is not None and text_h > 0:
                doc.documentLayout().setPaintDevice(img)
                painter.save()
                painter.translate(float(pad_x), cursor_y)
                doc.drawContents(painter)
                painter.restore()
                cursor_y += text_h

            # 5. Attached photo / chat screenshot
            if attached_qimg is not None:
                cursor_y += 18
                img_x = float(pad_x) + (content_w - attached_draw_w) * 0.5
                clip = QPainterPath()
                clip.addRoundedRect(QRectF(img_x, cursor_y, attached_draw_w, attached_draw_h), 16, 16)
                painter.save()
                painter.setClipPath(clip)
                painter.drawImage(QPointF(img_x, cursor_y), attached_qimg)
                painter.restore()
                painter.setPen(QPen(border_col, 1.2))
                painter.drawPath(clip)
                cursor_y += attached_draw_h

            # 6. Action icons row (Heart, Comment, Repost, Share)
            footer_y = float(total_h - pad_bottom - footer_h * 0.5)
            _draw_action_bar(painter, float(pad_x), footer_y, seg, muted_col)
        finally:
            painter.end()

        return img


def render_cards_for_job(segments: list[SegmentItem], layout: LayoutConfig, cards_dir: Path) -> None:
    cards_dir.mkdir(parents=True, exist_ok=True)
    for idx, seg in enumerate(segments):
        if not seg.enabled:
            continue
        qimg = render_threads_card_qimage(seg, layout, base_width=920)
        out_png = cards_dir / f"{idx:02d}_{seg.seg_id}.png"
        _save_qimage_png(qimg, out_png)
        seg.card_png_path = str(out_png)


def _build_body_doc(
    text: str,
    width: int,
    fg_col: QColor,
    *,
    font_px: int = 31,
    paint_device: QImage | None = None,
) -> QTextDocument:
    doc = QTextDocument()
    if paint_device is not None:
        doc.documentLayout().setPaintDevice(paint_device)
    doc.setDocumentMargin(0)
    font = QFont(_CARD_FONT_FAMILY)
    font.setFamilies(_CARD_FONT_FAMILIES)
    font.setPixelSize(font_px)
    font.setWeight(QFont.Weight.Normal)
    doc.setDefaultFont(font)
    opt = QTextOption()
    opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    doc.setDefaultTextOption(opt)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    escaped = html.escape(normalized).replace("\n", "<br/>")
    hex_col = fg_col.name()
    doc.setHtml(f'<div style="color:{hex_col}; line-height:142%;">{escaped}</div>')
    doc.setTextWidth(float(width))
    return doc


def _draw_avatar(painter: QPainter, seg: SegmentItem, x: float, y: float, size: float) -> None:
    circle = QPainterPath()
    circle.addEllipse(QRectF(x, y, size, size))
    loaded = _load_image_upright(seg.avatar_local)

    painter.save()
    painter.setClipPath(circle)
    if not loaded.isNull():
        size_i = max(1, int(round(size)))
        scaled = loaded.scaled(
            size_i,
            size_i,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        dx = x - (scaled.width() - size_i) // 2
        dy = y - (scaled.height() - size_i) // 2
        painter.drawImage(QPointF(dx, dy), scaled)
    else:
        # Deterministic pleasant avatar gradient when scraped offline/manual
        h_bytes = hashlib.md5(seg.username.encode("utf-8")).digest()
        c1 = QColor.fromHsv(h_bytes[0] % 360, 155, 215)
        c2 = QColor.fromHsv((h_bytes[0] + 48) % 360, 175, 165)
        grad = QLinearGradient(x, y, x + size, y + size)
        grad.setColorAt(0.0, c1)
        grad.setColorAt(1.0, c2)
        painter.fillRect(QRectF(x, y, size, size), QBrush(grad))

        f = QFont(_CARD_FONT_FAMILY)
        f.setPixelSize(int(size * 0.44))
        f.setWeight(QFont.Weight.Bold)
        painter.setFont(f)
        painter.setPen(QColor("#FFFFFF"))
        initial = (seg.username[:1] or "T").upper()
        painter.drawText(QRectF(x, y, size, size), int(Qt.AlignmentFlag.AlignCenter), initial)
    painter.restore()


def _draw_threads_brand(painter: QPainter, right_x: float, center_y: float, color: QColor) -> float:
    """Draw the crisp `@ threads` wordmark + spiral glyph in the top-right corner.

    Returns the leftmost x coordinate occupied by the emblem so usernames never collide with it.
    """
    w_font = QFont(_CARD_FONT_FAMILY)
    w_font.setPixelSize(33)
    w_font.setWeight(QFont.Weight.Bold)
    w_font.setItalic(True)
    painter.setFont(w_font)
    painter.setPen(color)

    word = "threads"
    fm = painter.fontMetrics()
    word_w = fm.horizontalAdvance(word)
    word_x = right_x - word_w
    painter.drawText(
        QRectF(word_x, center_y - 24, word_w + 6, 48),
        int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
        word,
    )

    # Spiral `@` icon to the left of `threads`
    gx = word_x - 36
    gy = center_y
    pen = QPen(color, 2.7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawArc(QRectF(gx - 14, gy - 15, 28, 30), 35 * 16, 295 * 16)
    painter.drawEllipse(QPointF(gx, gy + 1), 6.2, 7.2)
    painter.drawArc(QRectF(gx - 2, gy - 6, 15, 15), -85 * 16, 180 * 16)
    return gx - 16.0


def _draw_action_bar(painter: QPainter, start_x: float, cy: float, seg: SegmentItem, color: QColor) -> None:
    pen = QPen(color, 2.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    num_font = QFont(_CARD_FONT_FAMILY)
    num_font.setPixelSize(23)
    num_font.setWeight(QFont.Weight.Normal)

    x = start_x

    # 1. Heart
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    heart = QPainterPath()
    heart.moveTo(x + 14, cy + 11)
    heart.cubicTo(x + 2, cy + 3, x - 2, cy - 8, x + 7, cy - 11)
    heart.cubicTo(x + 11, cy - 12, x + 14, cy - 8, x + 14, cy - 6)
    heart.cubicTo(x + 14, cy - 8, x + 17, cy - 12, x + 21, cy - 11)
    heart.cubicTo(x + 30, cy - 8, x + 26, cy + 3, x + 14, cy + 11)
    painter.drawPath(heart)
    x += 38
    if seg.likes > 0:
        x = _draw_metric_text(painter, num_font, color, x, cy, format_metric(seg.likes)) + 34
    else:
        x += 26

    # 2. Reply bubble
    painter.setPen(pen)
    bubble = QPainterPath()
    bubble.addEllipse(QPointF(x + 13, cy - 1), 12.0, 11.0)
    painter.drawPath(bubble)
    painter.drawLine(QPointF(x + 4, cy + 7), QPointF(x + 1, cy + 12))
    x += 36
    if seg.replies > 0:
        x = _draw_metric_text(painter, num_font, color, x, cy, format_metric(seg.replies)) + 34
    else:
        x += 26

    # 3. Repost loop
    painter.setPen(pen)
    painter.drawRoundedRect(QRectF(x + 2, cy - 9, 24, 18), 5, 5)
    painter.drawLine(QPointF(x + 18, cy - 13), QPointF(x + 22, cy - 9))
    painter.drawLine(QPointF(x + 18, cy - 5), QPointF(x + 22, cy - 9))
    x += 38
    if seg.reposts > 0:
        x = _draw_metric_text(painter, num_font, color, x, cy, format_metric(seg.reposts)) + 34
    else:
        x += 26

    # 4. Share paper plane
    painter.setPen(pen)
    plane = QPainterPath()
    plane.moveTo(x + 2, cy - 9)
    plane.lineTo(x + 25, cy - 9)
    plane.lineTo(x + 12, cy + 11)
    plane.lineTo(x + 9, cy + 1)
    plane.closeSubpath()
    painter.drawPath(plane)


def _draw_metric_text(painter: QPainter, font: QFont, color: QColor, x: float, cy: float, label: str) -> float:
    painter.setFont(font)
    painter.setPen(color)
    w = painter.fontMetrics().horizontalAdvance(label)
    painter.drawText(
        QRectF(x, cy - 16, w + 8, 32),
        int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
        label,
    )
    return x + w
