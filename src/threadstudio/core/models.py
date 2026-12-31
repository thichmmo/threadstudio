"""Domain models for batch jobs, scraped Threads content, layout geometry, and presets."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import Enum
import math
from pathlib import Path
import threading
from typing import Any
import uuid

from .platform_utils import with_win_retry

_OUTPUT_DIR_LOCK = threading.Lock()


def _coerce_float(val: Any, default: float, lo: float | None = None, hi: float | None = None) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    if lo is not None:
        num = max(lo, num)
    if hi is not None:
        num = min(hi, num)
    return num


def _coerce_int(val: Any, default: int, lo: int | None = None, hi: int | None = None) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        num = int(val)
    except (TypeError, ValueError):
        try:
            fnum = float(val)
            if not math.isfinite(fnum):
                return default
            num = int(round(fnum))
        except (TypeError, ValueError):
            return default
    if lo is not None:
        num = max(lo, num)
    if hi is not None:
        num = min(hi, num)
    return num


def _coerce_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    return default


def _coerce_str(val: Any, default: str = "") -> str:
    if val is None:
        return default
    if isinstance(val, str):
        return val
    if isinstance(val, (int, float, bool)):
        return str(val)
    return default


def _coerce_choice(val: Any, choices: tuple[str, ...], default: str) -> str:
    if isinstance(val, str) and val in choices:
        return val
    return default


class CommentMode(str, Enum):
    AUTHOR_ONLY = "author_only"
    TOP_LIKES_NO_AUTHOR = "top_likes_no_author"
    TOP_LIKES_WITH_AUTHOR = "top_likes_with_author"


class VoiceAssignMode(str, Enum):
    RANDOM = "random"
    ROUND_ROBIN = "round_robin"
    SINGLE = "single"


class JobStage(str, Enum):
    QUEUED = "queued"
    SCRAPING = "scraping"
    NORMALIZING = "normalizing"
    AWAITING_REVIEW = "awaiting_review"
    SYNTHESIZING = "synthesizing"
    RENDERING = "rendering"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


STAGE_LABELS_VI: dict[str, str] = {
    JobStage.QUEUED.value: "Chờ xử lý",
    JobStage.SCRAPING.value: "Đang cào Threads",
    JobStage.NORMALIZING.value: "Chuẩn hóa từ viết tắt",
    JobStage.AWAITING_REVIEW.value: "Chờ duyệt nội dung",
    JobStage.SYNTHESIZING.value: "Đang tạo giọng & thẻ",
    JobStage.RENDERING.value: "Đang ghép MP4",
    JobStage.COMPLETED.value: "Hoàn tất",
    JobStage.FAILED.value: "Lỗi",
    JobStage.CANCELLED.value: "Đã dừng",
}

_COMMENT_MODES = tuple(m.value for m in CommentMode)
_VOICE_ASSIGN_MODES = tuple(m.value for m in VoiceAssignMode)


@dataclass
class LayoutConfig:
    """Normalized percentage coordinates on a 1080x1920 (9:16) canvas."""

    # Comment / Post Card (Safe-Zone tuned above middle B-roll)
    card_x_pct: float = 50.0
    card_y_pct: float = 21.0
    card_scale_pct: float = 100.0
    card_radius_px: int = 20
    card_theme: str = "light"  # "light" | "dark"
    hide_username: bool = False

    # Secondary B-Roll / Meme Video (77% = 832px wide, clears TikTok right-side icons)
    sub_enabled: bool = True
    sub_x_pct: float = 50.0
    sub_y_pct: float = 49.0
    sub_w_pct: float = 77.0
    sub_h_pct: float = 32.0
    sub_radius_px: int = 30
    sub_fit: str = "cover"  # "cover" | "contain"

    # Mê Sale Safe-Zone Bottom CTA Banner (Kiểu Fix 1: x=124..956, y=1276..1412)
    mesale_banner_enabled: bool = True
    mesale_banner_x_pct: float = 50.0
    mesale_banner_y_pct: float = 70.0
    mesale_banner_w_pct: float = 77.0
    mesale_banner_delay_sec: float = 2.5
    mesale_banner_theme: str = "dark"  # "dark" | "light"
    mesale_banner_title: str = "Mê Sale: Săn Deal & Hoàn Lúa"
    mesale_banner_subtitle: str = "Dán link 3 giây trước khi đặt"
    mesale_banner_shimmer: bool = True
    mesale_cta_outro_enabled: bool = True
    show_tiktok_safezone: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> LayoutConfig:
        if not isinstance(data, dict):
            return cls()
        d = cls()
        return cls(
            card_x_pct=_coerce_float(data.get("card_x_pct"), d.card_x_pct, 0.0, 100.0),
            card_y_pct=_coerce_float(data.get("card_y_pct"), d.card_y_pct, 0.0, 100.0),
            card_scale_pct=_coerce_float(data.get("card_scale_pct"), d.card_scale_pct, 30.0, 200.0),
            card_radius_px=_coerce_int(data.get("card_radius_px"), d.card_radius_px, 0, 120),
            card_theme=_coerce_choice(data.get("card_theme"), ("light", "dark"), d.card_theme),
            hide_username=_coerce_bool(data.get("hide_username"), d.hide_username),
            sub_enabled=_coerce_bool(data.get("sub_enabled"), d.sub_enabled),
            sub_x_pct=_coerce_float(data.get("sub_x_pct"), d.sub_x_pct, 0.0, 100.0),
            sub_y_pct=_coerce_float(data.get("sub_y_pct"), d.sub_y_pct, 0.0, 100.0),
            sub_w_pct=_coerce_float(data.get("sub_w_pct"), d.sub_w_pct, 10.0, 100.0),
            sub_h_pct=_coerce_float(data.get("sub_h_pct"), d.sub_h_pct, 10.0, 100.0),
            sub_radius_px=_coerce_int(data.get("sub_radius_px"), d.sub_radius_px, 0, 120),
            sub_fit=_coerce_choice(data.get("sub_fit"), ("cover", "contain"), d.sub_fit),
            mesale_banner_enabled=_coerce_bool(data.get("mesale_banner_enabled"), d.mesale_banner_enabled),
            mesale_banner_x_pct=_coerce_float(data.get("mesale_banner_x_pct"), d.mesale_banner_x_pct, 0.0, 100.0),
            mesale_banner_y_pct=_coerce_float(data.get("mesale_banner_y_pct"), d.mesale_banner_y_pct, 0.0, 100.0),
            mesale_banner_w_pct=_coerce_float(data.get("mesale_banner_w_pct"), d.mesale_banner_w_pct, 20.0, 100.0),
            mesale_banner_delay_sec=_coerce_float(
                data.get("mesale_banner_delay_sec"), d.mesale_banner_delay_sec, 0.0, 30.0
            ),
            mesale_banner_theme=_coerce_choice(
                data.get("mesale_banner_theme"), ("dark", "light"), d.mesale_banner_theme
            ),
            mesale_banner_title=_coerce_str(data.get("mesale_banner_title"), d.mesale_banner_title),
            mesale_banner_subtitle=_coerce_str(data.get("mesale_banner_subtitle"), d.mesale_banner_subtitle),
            mesale_banner_shimmer=_coerce_bool(data.get("mesale_banner_shimmer"), d.mesale_banner_shimmer),
            mesale_cta_outro_enabled=_coerce_bool(data.get("mesale_cta_outro_enabled"), d.mesale_cta_outro_enabled),
            show_tiktok_safezone=_coerce_bool(data.get("show_tiktok_safezone"), d.show_tiktok_safezone),
        )


@dataclass
class MediaConfig:
    """Folder paths, multi-scene switching, and audio mixing levels."""

    bg_video_dir: str = ""
    sub_video_dir: str = ""
    bgm_dir: str = ""
    sfx_dir: str = ""
    bgm_enabled: bool = True
    bgm_volume_pct: int = 18
    sfx_enabled: bool = True
    sfx_volume_pct: int = 28
    multi_bg_switch: bool = True
    bg_switch_sec: float = 4.6
    fast_sub_cut_sec: float = 3.2

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> MediaConfig:
        if not isinstance(data, dict):
            return cls()
        d = cls()
        return cls(
            bg_video_dir=_coerce_str(data.get("bg_video_dir"), d.bg_video_dir),
            sub_video_dir=_coerce_str(data.get("sub_video_dir"), d.sub_video_dir),
            bgm_dir=_coerce_str(data.get("bgm_dir"), d.bgm_dir),
            sfx_dir=_coerce_str(data.get("sfx_dir"), d.sfx_dir),
            bgm_enabled=_coerce_bool(data.get("bgm_enabled"), d.bgm_enabled),
            bgm_volume_pct=_coerce_int(data.get("bgm_volume_pct"), d.bgm_volume_pct, 0, 100),
            sfx_enabled=_coerce_bool(data.get("sfx_enabled"), d.sfx_enabled),
            sfx_volume_pct=_coerce_int(data.get("sfx_volume_pct"), d.sfx_volume_pct, 0, 100),
            multi_bg_switch=_coerce_bool(data.get("multi_bg_switch"), d.multi_bg_switch),
            bg_switch_sec=_coerce_float(data.get("bg_switch_sec"), d.bg_switch_sec, 1.0, 60.0),
            fast_sub_cut_sec=_coerce_float(data.get("fast_sub_cut_sec"), d.fast_sub_cut_sec, 0.5, 60.0),
        )


@dataclass
class PresetProfile:
    """One-click workflow preset (e.g., Storytelling vs. Meme Comments)."""

    name: str
    comment_mode: str = CommentMode.TOP_LIKES_WITH_AUTHOR.value
    max_comments: int = 14
    target_duration_sec: int = 62
    voice_speed: float = 1.12
    voice_assign_mode: str = VoiceAssignMode.RANDOM.value
    selected_voices: list[str] = field(default_factory=list)
    media: MediaConfig = field(default_factory=MediaConfig)
    layout: LayoutConfig = field(default_factory=LayoutConfig)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "comment_mode": self.comment_mode,
            "max_comments": self.max_comments,
            "target_duration_sec": self.target_duration_sec,
            "voice_speed": self.voice_speed,
            "voice_assign_mode": self.voice_assign_mode,
            "selected_voices": list(self.selected_voices),
            "media": self.media.to_dict(),
            "layout": self.layout.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Any) -> PresetProfile:
        if not isinstance(data, dict):
            return cls(name="Mặc định")
        raw_name = _coerce_str(data.get("name"), "Mặc định").strip() or "Mặc định"
        raw_voices = data.get("selected_voices")
        voices = (
            [v for v in raw_voices if isinstance(v, str) and v.strip()]
            if isinstance(raw_voices, list)
            else []
        )
        return cls(
            name=raw_name,
            comment_mode=_coerce_choice(data.get("comment_mode"), _COMMENT_MODES, CommentMode.TOP_LIKES_WITH_AUTHOR.value),
            max_comments=_coerce_int(data.get("max_comments"), 14, 1, 40),
            target_duration_sec=_coerce_int(data.get("target_duration_sec"), 62, 0, 180),
            voice_speed=_coerce_float(data.get("voice_speed"), 1.12, 0.75, 1.8),
            voice_assign_mode=_coerce_choice(
                data.get("voice_assign_mode"), _VOICE_ASSIGN_MODES, VoiceAssignMode.RANDOM.value
            ),
            selected_voices=list(voices),
            media=MediaConfig.from_dict(data.get("media")),
            layout=LayoutConfig.from_dict(data.get("layout")),
        )


@dataclass
class SegmentItem:
    """One spoken & rendered card segment (index 0 = root post, 1..N = comments)."""

    seg_id: str
    is_root_post: bool
    username: str
    avatar_url: str = ""
    avatar_local: str = ""
    raw_text: str = ""
    spoken_text: str = ""
    image_urls: list[str] = field(default_factory=list)
    image_locals: list[str] = field(default_factory=list)
    likes: int = 0
    replies: int = 0
    reposts: int = 0
    enabled: bool = True
    voice_id: str = ""
    card_png_path: str = ""
    audio_wav_path: str = ""
    duration_sec: float = 0.0
    start_sec: float = 0.0
    end_sec: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> SegmentItem:
        if not isinstance(data, dict):
            return cls(seg_id=uuid.uuid4().hex[:8], is_root_post=False, username="user")
        raw_urls = data.get("image_urls")
        raw_locals = data.get("image_locals")
        image_urls = [str(u) for u in raw_urls if u is not None] if isinstance(raw_urls, list) else []
        image_locals = [str(p) for p in raw_locals if p is not None] if isinstance(raw_locals, list) else []
        return cls(
            seg_id=_coerce_str(data.get("seg_id"), uuid.uuid4().hex[:8]) or uuid.uuid4().hex[:8],
            is_root_post=_coerce_bool(data.get("is_root_post"), False),
            username=_coerce_str(data.get("username"), "user"),
            avatar_url=_coerce_str(data.get("avatar_url"), ""),
            avatar_local=_coerce_str(data.get("avatar_local"), ""),
            raw_text=_coerce_str(data.get("raw_text"), ""),
            spoken_text=_coerce_str(data.get("spoken_text"), ""),
            image_urls=list(image_urls),
            image_locals=list(image_locals),
            likes=_coerce_int(data.get("likes"), 0, 0),
            replies=_coerce_int(data.get("replies"), 0, 0),
            reposts=_coerce_int(data.get("reposts"), 0, 0),
            enabled=_coerce_bool(data.get("enabled"), True),
            voice_id=_coerce_str(data.get("voice_id"), ""),
            card_png_path=_coerce_str(data.get("card_png_path"), ""),
            audio_wav_path=_coerce_str(data.get("audio_wav_path"), ""),
            duration_sec=_coerce_float(data.get("duration_sec"), 0.0, 0.0),
            start_sec=_coerce_float(data.get("start_sec"), 0.0, 0.0),
            end_sec=_coerce_float(data.get("end_sec"), 0.0, 0.0),
        )


@dataclass
class VideoJob:
    """Tracks one Threads-to-MP4 job across all pipeline stages."""

    job_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    source_url: str = ""
    manual_script: str = ""
    title_slug: str = "threads-video"
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    # Per-job snapshot of settings so batch jobs stay isolated
    require_review: bool = False
    comment_mode: str = CommentMode.TOP_LIKES_WITH_AUTHOR.value
    max_comments: int = 14
    target_duration_sec: int = 62
    voice_speed: float = 1.12
    voice_assign_mode: str = VoiceAssignMode.RANDOM.value
    selected_voices: list[str] = field(default_factory=list)
    layout: LayoutConfig = field(default_factory=LayoutConfig)
    media: MediaConfig = field(default_factory=MediaConfig)

    # Runtime state
    stage: str = JobStage.QUEUED.value
    progress_pct: float = 0.0
    status_detail: str = "Đang nằm trong hàng đợi"
    error_message: str = ""
    output_dir: str = ""
    output_mp4: str = ""
    total_duration_sec: float = 0.0
    segments: list[SegmentItem] = field(default_factory=list)

    def ensure_work_dir(self, work_root: Path) -> Path:
        """Create/return an internal per-job scratch directory outside `output/`."""
        with _OUTPUT_DIR_LOCK:
            if self.output_dir:
                out = Path(self.output_dir)
            else:
                out = work_root / f"job-{self.job_id}"
                self.output_dir = str(out)
        for sub in ("audio", "cards", "styled-cards", "video-phu", "media-cache"):
            sub_dir = out / sub
            with_win_retry(lambda d=sub_dir: d.mkdir(parents=True, exist_ok=True))
        return out

    def ensure_output_dir(self, base_output: Path) -> Path:
        with _OUTPUT_DIR_LOCK:
            if self.output_dir:
                out = Path(self.output_dir)
            else:
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                out = base_output / f"threads-{stamp}-{self.job_id}"
                self.output_dir = str(out)
        for sub in ("audio", "cards", "styled-cards", "video-phu", "media-cache"):
            sub_dir = out / sub
            with_win_retry(lambda d=sub_dir: d.mkdir(parents=True, exist_ok=True))
        return out

    @property
    def enabled_segments(self) -> list[SegmentItem]:
        return [
            s
            for s in self.segments
            if s.enabled and ((s.spoken_text or "").strip() or (s.raw_text or "").strip() or bool(s.image_locals))
        ]
