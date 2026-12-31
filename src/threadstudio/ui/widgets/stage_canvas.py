"""Interactive 9:16 Stage Canvas built with Fluent Blue tokens and ThemedMixin.

Supports direct mouse dragging and wheel-scaling of both the Threads Comment Card
and the Secondary B-roll Video region, with zero hardcoded stylesheets.
"""
from __future__ import annotations

from fluent_blue import ThemeManager
from fluent_blue.compatibility.qt import (
    QBrush,
    QColor,
    QImage,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPointF,
    QRectF,
    QSizePolicy,
    Qt,
    QtCore,
    QWheelEvent,
    QWidget,
)
from fluent_blue.components.base import ThemedMixin

from ...core.models import LayoutConfig, SegmentItem
from ...core.platform_utils import QT_RENDER_LOCK
from ...render.card_renderer import render_threads_card_qimage
from ...render.mesale_renderer import render_mesale_banner_qimage

Signal = getattr(QtCore, "pyqtSignal", None) or getattr(QtCore, "Signal")


class InteractiveStageCanvas(ThemedMixin, QWidget):
    """Live 9:16 WYSIWYG preview stage with mouse drag & wheel scale."""

    layout_edited = Signal()
    layer_selected = Signal(str)  # "card" | "sub" | "banner"

    def __init__(self, layout_cfg: LayoutConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._layout_cfg = layout_cfg
        self._segment = SegmentItem(
            seg_id="preview",
            is_root_post=True,
            username="yumemikawa",
            raw_text=(
                'Có ai thích từ “nức nở” trong tiếng Việt giống mình không. '
                "Đối với mình đây là từ mình thích nhất."
            ),
            likes=7800,
            replies=223,
            reposts=866,
        )
        self._card_cache: QImage | None = None
        self._banner_cache: QImage | None = None
        self._scaled_card_cache: dict[tuple[int, int, int], QImage] = {}
        self._scaled_banner_cache: dict[tuple[int, int, int], QImage] = {}
        self._selected_layer: str = "card"
        self._dragging_layer: str | None = None
        self._drag_offset = QPointF(0.0, 0.0)

        self.setMinimumSize(250, 410)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.bind_theme()
        self._rebuild_card_image()

    def is_dragging(self) -> bool:
        return self._dragging_layer is not None

    def refresh_theme(self) -> None:
        self.update()

    def _clear_scaled_cache(self) -> None:
        self._scaled_card_cache.clear()
        self._scaled_banner_cache.clear()

    @staticmethod
    def _get_scaled_image(
        cache: dict[tuple[int, int, int], QImage],
        img: QImage,
        target_w: int,
        target_h: int,
    ) -> QImage:
        key = (id(img), target_w, target_h)
        cached = cache.get(key)
        if cached is not None:
            return cached
        if len(cache) >= 4:
            cache.clear()
        scaled = img.scaled(
            target_w,
            target_h,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        cache[key] = scaled
        return scaled

    def set_layout_config(self, cfg: LayoutConfig) -> None:
        self._layout_cfg = cfg
        self._clear_scaled_cache()
        self._rebuild_card_image()
        self.update()

    def set_preview_segment(self, seg: SegmentItem, *, refresh: bool = True) -> None:
        self._segment = seg
        if refresh:
            self._rebuild_card_image()
            self.update()

    def refresh_card(self) -> None:
        self._rebuild_card_image()
        self.update()

    def export_snapshot(self, out_png: str | object) -> None:
        stage_img = QImage(540, 960, QImage.Format.Format_ARGB32_Premultiplied)
        stage_img.fill(Qt.GlobalColor.transparent)
        painter = QPainter(stage_img)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            self._paint_stage_contents(painter, QRectF(0, 0, 540, 960), draw_handles=False, dpr=1.0)
        finally:
            painter.end()
        if not stage_img.save(str(out_png), "PNG"):
            raise OSError(f"Failed to save stage snapshot: {out_png}")

    def _rebuild_card_image(self) -> None:
        self._clear_scaled_cache()
        with QT_RENDER_LOCK:
            self._card_cache = render_threads_card_qimage(self._segment, self._layout_cfg, base_width=920)
            if self._layout_cfg.mesale_banner_enabled:
                self._banner_cache = render_mesale_banner_qimage(
                    self._layout_cfg,
                    shimmer_phase=0.46 if self._layout_cfg.mesale_banner_shimmer else -1.0,
                    with_shadow=True,
                )
            else:
                self._banner_cache = None

    def _stage_rect(self) -> QRectF:
        pad = float(ThemeManager.spacing(2))
        avail_w = max(80.0, self.width() - pad * 2)
        avail_h = max(140.0, self.height() - pad * 2)
        if avail_w / avail_h > 9.0 / 16.0:
            sh = avail_h
            sw = sh * (9.0 / 16.0)
        else:
            sw = avail_w
            sh = sw * (16.0 / 9.0)
        sx = (self.width() - sw) * 0.5
        sy = (self.height() - sh) * 0.5
        return QRectF(sx, sy, sw, sh)

    def _card_rect_in_stage(self, stage: QRectF) -> QRectF:
        if self._card_cache is None or self._card_cache.width() == 0:
            return QRectF()
        # Match FFmpeg compositor card width clamp: max(240, min(1056, round(880 * scale/100)))
        clamped_px = max(240.0, min(1056.0, 880.0 * (self._layout_cfg.card_scale_pct / 100.0)))
        rel_w = clamped_px / 1080.0
        draw_w = stage.width() * rel_w
        aspect = self._card_cache.height() / float(self._card_cache.width())
        draw_h = draw_w * aspect
        cx = stage.left() + stage.width() * (self._layout_cfg.card_x_pct / 100.0)
        cy = stage.top() + stage.height() * (self._layout_cfg.card_y_pct / 100.0)
        return QRectF(cx - draw_w * 0.5, cy - draw_h * 0.5, draw_w, draw_h)

    def _sub_rect_in_stage(self, stage: QRectF) -> QRectF:
        draw_w = stage.width() * (self._layout_cfg.sub_w_pct / 100.0)
        draw_h = stage.height() * (self._layout_cfg.sub_h_pct / 100.0)
        cx = stage.left() + stage.width() * (self._layout_cfg.sub_x_pct / 100.0)
        cy = stage.top() + stage.height() * (self._layout_cfg.sub_y_pct / 100.0)
        return QRectF(cx - draw_w * 0.5, cy - draw_h * 0.5, draw_w, draw_h)

    def _banner_rect_in_stage(self, stage: QRectF) -> QRectF:
        if not self._layout_cfg.mesale_banner_enabled or self._banner_cache is None or self._banner_cache.width() == 0:
            return QRectF()
        draw_w = stage.width() * (self._banner_cache.width() / 1080.0)
        draw_h = stage.height() * (self._banner_cache.height() / 1920.0)
        cx = stage.left() + stage.width() * (self._layout_cfg.mesale_banner_x_pct / 100.0)
        cy = stage.top() + stage.height() * (self._layout_cfg.mesale_banner_y_pct / 100.0)
        return QRectF(cx - draw_w * 0.5, cy - draw_h * 0.5, draw_w, draw_h)

    # ---- Painting ----

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

            # Outer studio backdrop using semantic token
            well_rect = QRectF(0, 0, self.width(), self.height())
            well_path = QPainterPath()
            well_path.addRoundedRect(well_rect, float(ThemeManager.radius("lg")), float(ThemeManager.radius("lg")))
            painter.fillPath(well_path, ThemeManager.qcolor("surface-secondary"))

            stage = self._stage_rect()
            self._paint_stage_contents(
                painter,
                stage,
                draw_handles=True,
                dpr=max(1.0, float(self.devicePixelRatioF())),
            )
        finally:
            painter.end()

    def _paint_stage_contents(
        self,
        painter: QPainter,
        stage: QRectF,
        *,
        draw_handles: bool,
        dpr: float = 1.0,
    ) -> None:
        r = float(ThemeManager.radius("md"))
        clip = QPainterPath()
        clip.addRoundedRect(stage, r, r)

        painter.save()
        painter.setClipPath(clip)

        # 1. 3D perspective wireframe background matching Video 1
        painter.fillRect(stage, QColor("#050507"))
        self._draw_perspective_grid(painter, stage)

        # 2. Secondary B-roll video placeholder
        if self._layout_cfg.sub_enabled:
            sub_r = self._sub_rect_in_stage(stage)
            sub_rad = (self._layout_cfg.sub_radius_px / 1080.0) * stage.width()
            sub_path = QPainterPath()
            sub_path.addRoundedRect(sub_r, sub_rad, sub_rad)
            grad = QLinearGradient(sub_r.topLeft(), sub_r.bottomRight())
            grad.setColorAt(0.0, QColor("#172554"))
            grad.setColorAt(1.0, QColor("#1E1B4B"))
            painter.fillPath(sub_path, QBrush(grad))
            painter.setPen(QPen(QColor(148, 163, 184, 70), 1.0))
            painter.drawPath(sub_path)

            painter.setFont(ThemeManager.font("caption"))
            painter.setPen(QColor("#E2E8F0"))
            painter.drawText(
                sub_r.adjusted(8, 4, -8, -4),
                int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap),
                "VIDEO PHỤ BO GÓC (ĐỔI CẢNH LIÊN TỤC)\nKéo thả · Lăn chuột đổi cỡ",
            )

        eff_dpr = max(1.0, float(dpr))

        # 3. Rendered Threads Card (cached smooth-scaled to exact physical target pixels for crisp text)
        if self._card_cache is not None:
            card_r = self._card_rect_in_stage(stage)
            tw = max(1, int(round(card_r.width() * eff_dpr)))
            th = max(1, int(round(card_r.height() * eff_dpr)))
            sharp = self._get_scaled_image(self._scaled_card_cache, self._card_cache, tw, th)
            painter.drawImage(card_r, sharp)

        # 4. Safe-Zone Mê Sale Bottom CTA Banner (Kiểu Fix 1, 2-line clean)
        if self._layout_cfg.mesale_banner_enabled and self._banner_cache is not None:
            ban_r = self._banner_rect_in_stage(stage)
            bw = max(1, int(round(ban_r.width() * eff_dpr)))
            bh = max(1, int(round(ban_r.height() * eff_dpr)))
            sharp_ban = self._get_scaled_image(self._scaled_banner_cache, self._banner_cache, bw, bh)
            painter.drawImage(ban_r, sharp_ban)

        # 5. Optional TikTok UI Danger/Safe-Zone Guide Overlay
        if self._layout_cfg.show_tiktok_safezone:
            self._draw_tiktok_safezone(painter, stage)

        # 6. Interactive selection handles
        if draw_handles:
            accent = ThemeManager.qcolor("primary")
            pen = QPen(accent, 1.8, Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            if self._selected_layer == "card" and self._card_cache is not None:
                painter.drawRect(self._card_rect_in_stage(stage))
            elif self._selected_layer == "sub" and self._layout_cfg.sub_enabled:
                painter.drawRect(self._sub_rect_in_stage(stage))
            elif self._selected_layer == "banner" and self._layout_cfg.mesale_banner_enabled:
                painter.drawRect(self._banner_rect_in_stage(stage))

        painter.restore()

        # Crisp stage frame border
        painter.setPen(QPen(ThemeManager.qcolor("border"), 1.2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(clip)

    def _draw_tiktok_safezone(self, painter: QPainter, stage: QRectF) -> None:
        """Visualize TikTok UI danger regions (top feed tabs, right buttons, bottom @user/caption)."""
        sw, sh = stage.width(), stage.height()
        sx, sy = stage.left(), stage.top()
        danger_fill = QColor(239, 68, 68, 56)
        danger_pen = QPen(QColor(248, 113, 113, 190), 1.2, Qt.PenStyle.DashLine)

        top_r = QRectF(sx, sy, sw, sh * (190.0 / 1920.0))
        right_r = QRectF(
            sx + sw * (960.0 / 1080.0),
            sy + sh * (880.0 / 1920.0),
            sw * (120.0 / 1080.0),
            sh * ((1465.0 - 880.0) / 1920.0),
        )
        bot_r = QRectF(sx, sy + sh * (1465.0 / 1920.0), sw, sh * ((1920.0 - 1465.0) / 1920.0))

        painter.save()
        for r_zone in (top_r, right_r, bot_r):
            painter.fillRect(r_zone, danger_fill)
            painter.setPen(danger_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(r_zone)

        painter.setFont(ThemeManager.font("caption"))
        painter.setPen(QColor("#FECACA"))
        painter.drawText(top_r, int(Qt.AlignmentFlag.AlignCenter), "VÙNG CHE THANH ĐẦU TIKTOK")
        painter.drawText(
            bot_r.adjusted(6, 4, -6, -4),
            int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap),
            "VÙNG CHE CHỮ TIKTOK\n(@username · caption · thanh nhạc)",
        )
        painter.restore()

    def _draw_perspective_grid(self, painter: QPainter, stage: QRectF) -> None:
        """Fast vector rendition of Video 1's 3D black-and-white grid tunnel."""
        w, h = stage.width(), stage.height()
        ox, oy = stage.left(), stage.top()
        fov = w * 0.78
        cols = [-3.6, -2.4, -1.2, 0.0, 1.2, 2.4, 3.6]
        zs = [0.85 + i * 0.72 for i in range(12)]

        for sign in (-1.0, 1.0):
            pts: list[list[QPointF]] = []
            for z in zs:
                row: list[QPointF] = []
                for x in cols:
                    curve = 0.12 * (x * x) * (-sign)
                    y = sign * (1.85 + curve)
                    px = ox + w * 0.5 + (x / z) * fov
                    py = oy + h * 0.5 + (y / z) * fov
                    row.append(QPointF(px, py))
                pts.append(row)

            for zi, row in enumerate(pts):
                alpha = max(35, int(210 * (1.0 - zi / 12.5)))
                c = QColor(245, 245, 250, alpha)
                painter.setPen(QPen(c, 1.0))
                for xi in range(len(cols) - 1):
                    painter.drawLine(row[xi], row[xi + 1])
                if zi + 1 < len(pts):
                    for xi in range(len(cols)):
                        painter.drawLine(row[xi], pts[zi + 1][xi])
                painter.setBrush(QBrush(c))
                for p in row:
                    painter.drawEllipse(p, 1.7, 1.7)

    # ---- Mouse direct manipulation ----

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        pos = event.position()
        stage = self._stage_rect()
        ban_r = self._banner_rect_in_stage(stage)
        card_r = self._card_rect_in_stage(stage)
        sub_r = self._sub_rect_in_stage(stage) if self._layout_cfg.sub_enabled else QRectF()

        if self._layout_cfg.mesale_banner_enabled and ban_r.contains(pos):
            self._selected_layer = "banner"
            self._dragging_layer = "banner"
            self._drag_offset = pos - ban_r.center()
            self.layer_selected.emit("banner")
            self.update()
        elif card_r.contains(pos):
            self._selected_layer = "card"
            self._dragging_layer = "card"
            self._drag_offset = pos - card_r.center()
            self.layer_selected.emit("card")
            self.update()
        elif self._layout_cfg.sub_enabled and sub_r.contains(pos):
            self._selected_layer = "sub"
            self._dragging_layer = "sub"
            self._drag_offset = pos - sub_r.center()
            self.layer_selected.emit("sub")
            self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        pos = event.position()
        stage = self._stage_rect()
        if self._dragging_layer and stage.width() > 10 and stage.height() > 10:
            new_center = pos - self._drag_offset
            nx = max(5.0, min(95.0, ((new_center.x() - stage.left()) / stage.width()) * 100.0))
            ny = max(5.0, min(95.0, ((new_center.y() - stage.top()) / stage.height()) * 100.0))
            if self._dragging_layer == "card":
                self._layout_cfg.card_x_pct = round(nx, 1)
                self._layout_cfg.card_y_pct = round(ny, 1)
            elif self._dragging_layer == "sub":
                self._layout_cfg.sub_x_pct = round(nx, 1)
                self._layout_cfg.sub_y_pct = round(ny, 1)
            elif self._dragging_layer == "banner":
                self._layout_cfg.mesale_banner_x_pct = round(nx, 1)
                self._layout_cfg.mesale_banner_y_pct = round(ny, 1)
            self.layout_edited.emit()
            self.update()
            return

        ban_r = self._banner_rect_in_stage(stage)
        card_r = self._card_rect_in_stage(stage)
        sub_r = self._sub_rect_in_stage(stage) if self._layout_cfg.sub_enabled else QRectF()
        if (
            (self._layout_cfg.mesale_banner_enabled and ban_r.contains(pos))
            or card_r.contains(pos)
            or (self._layout_cfg.sub_enabled and sub_r.contains(pos))
        ):
            self.setCursor(Qt.CursorShape.SizeAllCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging_layer = None
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        delta = event.angleDelta().y()
        if delta == 0:
            return
        pos = event.position()
        stage = self._stage_rect()
        if not stage.contains(pos):
            return

        step = 3.0 if delta > 0 else -3.0
        ban_r = self._banner_rect_in_stage(stage)
        card_r = self._card_rect_in_stage(stage)
        sub_r = self._sub_rect_in_stage(stage) if self._layout_cfg.sub_enabled else QRectF()

        # Match paint & click Z-order: banner (top) -> card (middle) -> sub (bottom)
        if self._layout_cfg.mesale_banner_enabled and ban_r.contains(pos):
            target = "banner"
        elif card_r.contains(pos):
            target = "card"
        elif self._layout_cfg.sub_enabled and sub_r.contains(pos):
            target = "sub"
        elif self._selected_layer == "banner" and self._layout_cfg.mesale_banner_enabled:
            target = "banner"
        elif self._selected_layer == "sub" and self._layout_cfg.sub_enabled:
            target = "sub"
        else:
            target = "card"

        if target == "banner":
            self._selected_layer = "banner"
            self._layout_cfg.mesale_banner_w_pct = round(
                max(55.0, min(94.0, self._layout_cfg.mesale_banner_w_pct + step)), 1
            )
            self._rebuild_card_image()
            self.layer_selected.emit("banner")
        elif target == "card":
            self._selected_layer = "card"
            # Match FFmpeg 1056px max width clamp (1056 / 880 = 120.0%) and spinner min (50.0%)
            self._layout_cfg.card_scale_pct = round(
                max(50.0, min(120.0, self._layout_cfg.card_scale_pct + step)), 1
            )
            self.layer_selected.emit("card")
        else:
            self._selected_layer = "sub"
            cur_w = max(1.0, float(self._layout_cfg.sub_w_pct))
            cur_h = max(1.0, float(self._layout_cfg.sub_h_pct))
            min_scale = max(25.0 / cur_w, 12.0 / cur_h)
            max_scale = min(100.0 / cur_w, 65.0 / cur_h)
            if min_scale <= max_scale:
                desired_scale = (cur_w + step) / cur_w
                scale = max(min_scale, min(max_scale, desired_scale))
                self._layout_cfg.sub_w_pct = round(max(25.0, min(100.0, cur_w * scale)), 1)
                self._layout_cfg.sub_h_pct = round(max(12.0, min(65.0, cur_h * scale)), 1)
            else:
                self._layout_cfg.sub_w_pct = round(max(25.0, min(100.0, cur_w)), 1)
                self._layout_cfg.sub_h_pct = round(max(12.0, min(65.0, cur_h)), 1)
            self.layer_selected.emit("sub")

        event.accept()
        self.layout_edited.emit()
        self.update()
