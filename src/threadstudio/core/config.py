"""Persistent configuration, API keys, concurrency limits, and presets."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import math
from pathlib import Path
import sys
from typing import Any

from .models import CommentMode, LayoutConfig, MediaConfig, PresetProfile, VoiceAssignMode
from .ota_updater import DEFAULT_OTA_MANIFEST_URL
from .platform_utils import app_root, asset_path, atomic_write_text, writable_data_root

logger = logging.getLogger("threadstudio")

_EXCLUDED_VOICE_FULL_IDS = frozenset({
    "capcut:multi_male_felipe_uranus_bigtts",
    "multi_male_felipe_uranus_bigtts",
})
_FALLBACK_VOICE_ID = "capcut:BV421_vivn_streaming"

_DEFAULT_VOICES: list[str] = [
    "capcut:BV421_vivn_streaming",
    "capcut:BV074_streaming",
    "capcut:vi_female_huong",
    "capcut:BV075_streaming",
]

_VALID_THEMES = ("dark", "light", "high-contrast")
_VALID_COMMENT_MODES = tuple(m.value for m in CommentMode)
_VALID_VOICE_ASSIGN_MODES = tuple(m.value for m in VoiceAssignMode)


def project_root() -> Path:
    return app_root()


def _is_posix_only_path_on_win(raw_path: str) -> bool:
    """Return True for POSIX paths like '/Users/...' on Windows, while preserving UNC '//server/share'."""
    return sys.platform == "win32" and raw_path.startswith("/") and not raw_path.startswith("//")


def _heal_dir(raw_dir: Any, fallback: str) -> str:
    if not isinstance(raw_dir, str) or not raw_dir.strip():
        return fallback
    cleaned = raw_dir.strip()
    if _is_posix_only_path_on_win(cleaned):
        return fallback
    try:
        p = Path(cleaned)
        if not p.is_dir():
            return fallback
    except Exception:
        return fallback
    return cleaned


def _heal_output_dir(raw_dir: Any) -> str:
    """Validate custom output_root without erasing valid paths whose parent exists or drive is unmounted."""
    if not isinstance(raw_dir, str) or not raw_dir.strip():
        return ""
    cleaned = raw_dir.strip()
    if _is_posix_only_path_on_win(cleaned):
        return ""
    try:
        p = Path(cleaned)
        if p.exists():
            return cleaned if p.is_dir() else ""
        if p.parent.is_dir():
            return cleaned
        # Preserve Windows drive-letter or UNC paths (e.g. external drive / NAS temporarily unmounted)
        if sys.platform == "win32":
            is_drive = len(cleaned) >= 2 and cleaned[0].isalpha() and cleaned[1] == ":"
            is_unc = cleaned.startswith(("\\\\", "//")) and len(cleaned) > 2
            if is_drive or is_unc:
                return cleaned
        elif p.is_absolute():
            return cleaned
    except Exception:
        return ""
    return ""


def _safe_int(raw: dict[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    if key not in raw:
        return default
    val = raw.get(key)
    if isinstance(val, bool) or val is None:
        logger.warning("Cài đặt '%s' không hợp lệ (%r), dùng mặc định %d.", key, val, default)
        return default
    try:
        num = int(val)
    except (TypeError, ValueError):
        try:
            fnum = float(val)
            if not math.isfinite(fnum):
                raise ValueError("non-finite")
            num = int(round(fnum))
        except (TypeError, ValueError):
            logger.warning("Cài đặt '%s' không hợp lệ (%r), dùng mặc định %d.", key, val, default)
            return default
    clamped = max(lo, min(hi, num))
    if clamped != num:
        logger.warning("Cài đặt '%s'=%d vượt ngưỡng [%d..%d], tự điều chỉnh thành %d.", key, num, lo, hi, clamped)
    return clamped


def _safe_float(raw: dict[str, Any], key: str, default: float, lo: float, hi: float) -> float:
    if key not in raw:
        return default
    val = raw.get(key)
    if isinstance(val, bool) or val is None:
        logger.warning("Cài đặt '%s' không hợp lệ (%r), dùng mặc định %.2f.", key, val, default)
        return default
    try:
        num = float(val)
        if not math.isfinite(num):
            raise ValueError("non-finite")
    except (TypeError, ValueError):
        logger.warning("Cài đặt '%s' không hợp lệ (%r), dùng mặc định %.2f.", key, val, default)
        return default
    clamped = max(lo, min(hi, num))
    if clamped != num:
        logger.warning("Cài đặt '%s'=%.2f vượt ngưỡng [%.2f..%.2f], tự điều chỉnh thành %.2f.", key, num, lo, hi, clamped)
    return clamped


def _safe_bool(raw: dict[str, Any], key: str, default: bool) -> bool:
    if key not in raw:
        return default
    val = raw.get(key)
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    logger.warning("Cài đặt '%s' không hợp lệ (%r), dùng mặc định %r.", key, val, default)
    return default


def _safe_str(raw: dict[str, Any], key: str, default: str = "") -> str:
    if key not in raw:
        return default
    val = raw.get(key)
    if isinstance(val, str):
        return val
    if val is None:
        logger.warning("Cài đặt '%s' là null, dùng mặc định %r.", key, default)
        return default
    logger.warning("Cài đặt '%s' sai kiểu (%r), dùng mặc định %r.", key, type(val).__name__, default)
    return default


def _safe_choice(raw: dict[str, Any], key: str, choices: tuple[str, ...], default: str) -> str:
    if key not in raw:
        return default
    val = raw.get(key)
    if isinstance(val, str) and val in choices:
        return val
    logger.warning("Cài đặt '%s' không hợp lệ (%r), dùng mặc định %r.", key, val, default)
    return default


def _safe_voices(raw: dict[str, Any], key: str, default: list[str]) -> list[str]:
    if key not in raw:
        return list(default)
    val = raw.get(key)
    if not isinstance(val, list):
        logger.warning("Cài đặt '%s' không hợp lệ (%r), dùng danh sách giọng mặc định.", key, val)
        return list(default)
    cleaned = [v.strip() for v in val if isinstance(v, str) and v.strip()]
    if not cleaned:
        logger.warning("Cài đặt '%s' trống, dùng danh sách giọng mặc định.", key)
        return list(default)
    return cleaned


@dataclass
class AppSettings:
    theme: str = "dark"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    vieneu_endpoint: str = ""  # Optional local VieNeu HTTP server or empty for local SDK
    vieneu_clone_ref_audio: str = ""
    vieneu_clone_ref_text: str = ""
    capcut_device_json: str = ""

    # Concurrency limits for Stage-Pipelined Batch Orchestrator
    max_scrape_workers: int = 2
    max_ai_workers: int = 4
    max_tts_workers: int = 4
    max_render_workers: int = 2
    prefer_nvenc: bool = True

    # Active workspace defaults (~1-minute TikTok retention sweet spot, 1-click end-to-end render)
    require_review_default: bool = False
    auto_hunt_upgraded: bool = True
    comment_mode: str = CommentMode.TOP_LIKES_WITH_AUTHOR.value
    max_comments: int = 14
    target_duration_sec: int = 62
    voice_speed: float = 1.12
    preview_voice_id: str = "capcut:BV421_vivn_streaming"
    voice_assign_mode: str = VoiceAssignMode.RANDOM.value
    selected_voices: list[str] = field(default_factory=lambda: list(_DEFAULT_VOICES))
    layout: LayoutConfig = field(default_factory=LayoutConfig)
    media: MediaConfig = field(default_factory=MediaConfig)
    presets: list[PresetProfile] = field(default_factory=list)
    output_root: str = ""
    auto_check_updates: bool = True
    ota_manifest_url: str = DEFAULT_OTA_MANIFEST_URL

    def resolved_output_root(self) -> Path:
        p = Path(self.output_root) if self.output_root else (writable_data_root() / "output")
        p.mkdir(parents=True, exist_ok=True)
        return p

    def user_data_dir(self) -> Path:
        p = writable_data_root() / "user_data"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def to_dict(self) -> dict[str, Any]:
        return {
            "theme": self.theme,
            "gemini_api_key": self.gemini_api_key,
            "gemini_model": self.gemini_model,
            "vieneu_endpoint": self.vieneu_endpoint,
            "vieneu_clone_ref_audio": self.vieneu_clone_ref_audio,
            "vieneu_clone_ref_text": self.vieneu_clone_ref_text,
            "capcut_device_json": self.capcut_device_json,
            "max_scrape_workers": self.max_scrape_workers,
            "max_ai_workers": self.max_ai_workers,
            "max_tts_workers": self.max_tts_workers,
            "max_render_workers": self.max_render_workers,
            "prefer_nvenc": self.prefer_nvenc,
            "require_review_default": self.require_review_default,
            "auto_hunt_upgraded": self.auto_hunt_upgraded,
            "comment_mode": self.comment_mode,
            "max_comments": self.max_comments,
            "target_duration_sec": self.target_duration_sec,
            "voice_speed": self.voice_speed,
            "preview_voice_id": self.preview_voice_id,
            "voice_assign_mode": self.voice_assign_mode,
            "selected_voices": list(self.selected_voices),
            "layout": self.layout.to_dict(),
            "media": self.media.to_dict(),
            "presets": [p.to_dict() for p in self.presets],
            "output_root": self.output_root,
            "auto_check_updates": self.auto_check_updates,
            "ota_manifest_url": self.ota_manifest_url,
        }

    @classmethod
    def load(cls, path: Path | None = None) -> AppSettings:
        cfg_path = path or (writable_data_root() / "user_data" / "settings.json")
        sample_root = asset_path("sample_media")
        default_media = MediaConfig(
            bg_video_dir=str(sample_root / "bg_grid"),
            sub_video_dir=str(sample_root / "sub_videos"),
            bgm_dir=str(sample_root / "bgm"),
            sfx_dir=str(sample_root / "sfx"),
            bgm_enabled=True,
            bgm_volume_pct=18,
            sfx_enabled=True,
            sfx_volume_pct=28,
            multi_bg_switch=True,
            bg_switch_sec=4.6,
            fast_sub_cut_sec=3.2,
        )

        def _default_inst() -> AppSettings:
            return cls(media=default_media, presets=_default_presets(sample_root))

        if not cfg_path.exists():
            inst = _default_inst()
            try:
                inst.save(cfg_path)
            except Exception as exc:
                logger.warning("Không thể lưu settings.json khởi tạo (%s): %s", cfg_path, exc)
            return inst

        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("settings.json bị lỗi cú pháp (%s), khôi phục cấu hình mặc định.", exc)
            return _default_inst()

        if not isinstance(raw, dict):
            logger.warning("settings.json phải là JSON object (nhận %s), khôi phục mặc định.", type(raw).__name__)
            return _default_inst()

        try:
            raw_layout_val = raw.get("layout")
            if raw_layout_val is not None and not isinstance(raw_layout_val, dict):
                logger.warning("Cài đặt 'layout' sai kiểu (%r), dùng mặc định.", type(raw_layout_val).__name__)
            raw_layout: dict[str, Any] = raw_layout_val if isinstance(raw_layout_val, dict) else {}

            raw_media_val = raw.get("media")
            if raw_media_val is not None and not isinstance(raw_media_val, dict):
                logger.warning("Cài đặt 'media' sai kiểu (%r), dùng mặc định.", type(raw_media_val).__name__)
            raw_media: dict[str, Any] = raw_media_val if isinstance(raw_media_val, dict) else {}

            is_legacy_cfg = "mesale_banner_enabled" not in raw_layout
            needs_1min_upgrade = "target_duration_sec" not in raw
            needs_ocr_upgrade = (
                not is_legacy_cfg
                and (
                    "mesale_banner_delay_sec" not in raw_layout
                    or raw_layout.get("mesale_banner_title") == "Mê Sale: Mua sắm & Hoàn tiền"
                )
            )

            # Non-destructive migration: preserve existing user layout & media fields, only fill missing keys
            layout = LayoutConfig.from_dict(raw_layout)
            if needs_ocr_upgrade:
                if layout.mesale_banner_title == "Mê Sale: Mua sắm & Hoàn tiền":
                    layout.mesale_banner_title = "Mê Sale: Săn Deal & Hoàn Lúa"
                if layout.mesale_banner_subtitle == "Dán link 3 giây trước khi mua":
                    layout.mesale_banner_subtitle = "Dán link 3 giây trước khi đặt"
                if "mesale_banner_delay_sec" not in raw_layout:
                    layout.mesale_banner_delay_sec = 2.5

            media = MediaConfig.from_dict(raw_media)
            healed_paths = False
            for attr in ("bg_video_dir", "sub_video_dir", "bgm_dir", "sfx_dir"):
                old_v = getattr(media, attr)
                new_v = _heal_dir(old_v, getattr(default_media, attr))
                if new_v != old_v:
                    setattr(media, attr, new_v)
                    healed_paths = True

            presets_raw = raw.get("presets")
            presets: list[PresetProfile] = []
            if isinstance(presets_raw, list):
                for idx_raw, item in enumerate(presets_raw):
                    if isinstance(item, dict):
                        presets.append(PresetProfile.from_dict(item))
                    else:
                        logger.warning("Bỏ qua preset[%d] sai kiểu (%r).", idx_raw, type(item).__name__)
            elif presets_raw is not None:
                logger.warning("Cài đặt 'presets' sai kiểu (%r), dùng danh sách preset mặc định.", type(presets_raw).__name__)
            if not presets:
                presets = _default_presets(sample_root)

            for p in presets:
                for attr in ("bg_video_dir", "sub_video_dir", "bgm_dir", "sfx_dir"):
                    old_pv = getattr(p.media, attr)
                    new_pv = _heal_dir(old_pv, getattr(default_media, attr))
                    if new_pv != old_pv:
                        setattr(p.media, attr, new_pv)
                        healed_paths = True
                if p.selected_voices:
                    filtered_pv = [v for v in p.selected_voices if v.strip() not in _EXCLUDED_VOICE_FULL_IDS]
                    if len(filtered_pv) != len(p.selected_voices):
                        p.selected_voices = filtered_pv or [_FALLBACK_VOICE_ID]
                        healed_paths = True

            default_mesale_preset = _default_presets(sample_root)[0]
            if not any("Mê Sale" in p.name for p in presets):
                presets.insert(0, default_mesale_preset)
            else:
                for p in presets:
                    if "Mê Sale" in p.name:
                        if p.layout.mesale_banner_title == "Mê Sale: Mua sắm & Hoàn tiền":
                            p.layout.mesale_banner_title = "Mê Sale: Săn Deal & Hoàn Lúa"
                        if p.layout.mesale_banner_subtitle == "Dán link 3 giây trước khi mua":
                            p.layout.mesale_banner_subtitle = "Dán link 3 giây trước khi đặt"

            raw_out = raw.get("output_root", "")
            if raw_out is not None and not isinstance(raw_out, str):
                logger.warning("Cài đặt 'output_root' sai kiểu (%r), đặt lại mặc định.", type(raw_out).__name__)
                raw_out = ""
            clean_out = _heal_output_dir(raw_out) if raw_out else ""
            if clean_out != (raw_out or ""):
                healed_paths = True

            needs_autohunt_upgrade = not _safe_bool(raw, "auto_hunt_upgraded", False)

            loaded_preview_voice = (
                _safe_str(raw, "preview_voice_id", _FALLBACK_VOICE_ID).strip() or _FALLBACK_VOICE_ID
            )
            if loaded_preview_voice in _EXCLUDED_VOICE_FULL_IDS:
                loaded_preview_voice = _FALLBACK_VOICE_ID
                healed_paths = True

            loaded_selected_voices = _safe_voices(raw, "selected_voices", _DEFAULT_VOICES)
            filtered_selected_voices = [
                v for v in loaded_selected_voices if v.strip() not in _EXCLUDED_VOICE_FULL_IDS
            ]
            if len(filtered_selected_voices) != len(loaded_selected_voices):
                loaded_selected_voices = filtered_selected_voices or [_FALLBACK_VOICE_ID]
                healed_paths = True

            inst = cls(
                theme=_safe_choice(raw, "theme", _VALID_THEMES, "dark"),
                gemini_api_key=_safe_str(raw, "gemini_api_key", ""),
                gemini_model=_safe_str(raw, "gemini_model", "gemini-2.5-flash") or "gemini-2.5-flash",
                vieneu_endpoint=_safe_str(raw, "vieneu_endpoint", ""),
                vieneu_clone_ref_audio=_safe_str(raw, "vieneu_clone_ref_audio", ""),
                vieneu_clone_ref_text=_safe_str(raw, "vieneu_clone_ref_text", ""),
                capcut_device_json=_safe_str(raw, "capcut_device_json", ""),
                max_scrape_workers=_safe_int(raw, "max_scrape_workers", 2, 1, 6),
                max_ai_workers=_safe_int(raw, "max_ai_workers", 4, 1, 12),
                max_tts_workers=_safe_int(raw, "max_tts_workers", 4, 1, 12),
                max_render_workers=_safe_int(raw, "max_render_workers", 2, 1, 6),
                prefer_nvenc=_safe_bool(raw, "prefer_nvenc", True),
                require_review_default=(
                    False if needs_autohunt_upgrade else _safe_bool(raw, "require_review_default", False)
                ),
                auto_hunt_upgraded=True,
                comment_mode=_safe_choice(
                    raw, "comment_mode", _VALID_COMMENT_MODES, CommentMode.TOP_LIKES_WITH_AUTHOR.value
                ),
                max_comments=14 if needs_1min_upgrade else _safe_int(raw, "max_comments", 14, 1, 40),
                target_duration_sec=_safe_int(raw, "target_duration_sec", 62, 0, 180),
                voice_speed=1.12 if needs_1min_upgrade else _safe_float(raw, "voice_speed", 1.12, 0.75, 1.8),
                preview_voice_id=loaded_preview_voice,
                voice_assign_mode=_safe_choice(
                    raw, "voice_assign_mode", _VALID_VOICE_ASSIGN_MODES, VoiceAssignMode.RANDOM.value
                ),
                selected_voices=loaded_selected_voices,
                layout=layout,
                media=media,
                presets=presets,
                output_root=clean_out,
                auto_check_updates=_safe_bool(raw, "auto_check_updates", True),
                ota_manifest_url=(
                    _safe_str(raw, "ota_manifest_url", DEFAULT_OTA_MANIFEST_URL).strip()
                    or DEFAULT_OTA_MANIFEST_URL
                ),
            )
            if is_legacy_cfg or needs_ocr_upgrade or needs_1min_upgrade or healed_paths or needs_autohunt_upgrade:
                try:
                    inst.save(cfg_path)
                except Exception as exc:
                    logger.warning("Không thể lưu settings.json sau nâng cấp: %s", exc)
            return inst
        except Exception as exc:
            logger.warning("Lỗi không mong đợi khi nạp settings.json (%s), khôi phục mặc định.", exc)
            return _default_inst()

    def save(self, path: Path | None = None) -> None:
        cfg_path = path or (writable_data_root() / "user_data" / "settings.json")
        payload = json.dumps(self.to_dict(), ensure_ascii=False, indent=2)
        atomic_write_text(cfg_path, payload, encoding="utf-8")


def _default_presets(sample_root: Path) -> list[PresetProfile]:
    return [
        PresetProfile(
            name="Đọc Threads + PR Mê Sale (Chuẩn 1 Phút Safe-Zone)",
            comment_mode=CommentMode.TOP_LIKES_WITH_AUTHOR.value,
            max_comments=14,
            target_duration_sec=62,
            voice_speed=1.12,
            voice_assign_mode=VoiceAssignMode.RANDOM.value,
            selected_voices=[
                "capcut:BV421_vivn_streaming",
                "capcut:BV075_streaming",
                "capcut:BV074_streaming",
                "capcut:vi_female_huong",
            ],
            media=MediaConfig(
                bg_video_dir=str(sample_root / "bg_grid"),
                sub_video_dir=str(sample_root / "sub_videos"),
                bgm_dir=str(sample_root / "bgm"),
                sfx_dir=str(sample_root / "sfx"),
                bgm_enabled=True,
                bgm_volume_pct=18,
                sfx_enabled=True,
                sfx_volume_pct=28,
                multi_bg_switch=True,
                bg_switch_sec=4.6,
                fast_sub_cut_sec=3.2,
            ),
            layout=LayoutConfig(
                card_x_pct=50.0,
                card_y_pct=21.0,
                card_scale_pct=100.0,
                card_radius_px=20,
                card_theme="light",
                sub_enabled=True,
                sub_x_pct=50.0,
                sub_y_pct=49.0,
                sub_w_pct=77.0,
                sub_h_pct=32.0,
                sub_radius_px=30,
                mesale_banner_enabled=True,
                mesale_banner_x_pct=50.0,
                mesale_banner_y_pct=70.0,
                mesale_banner_w_pct=77.0,
                mesale_banner_delay_sec=2.5,
                mesale_banner_theme="dark",
                mesale_banner_title="Mê Sale: Săn Deal & Hoàn Lúa",
                mesale_banner_subtitle="Dán link 3 giây trước khi đặt",
                mesale_banner_shimmer=True,
                mesale_cta_outro_enabled=True,
            ),
        ),
        PresetProfile(
            name="Bình Luận Cộng Đồng (Giống Video Mẫu 1)",
            comment_mode=CommentMode.TOP_LIKES_WITH_AUTHOR.value,
            max_comments=6,
            voice_speed=1.20,
            voice_assign_mode=VoiceAssignMode.RANDOM.value,
            selected_voices=[
                "capcut:BV421_vivn_streaming",
                "capcut:BV075_streaming",
                "capcut:BV074_streaming",
                "capcut:vi_female_huong",
            ],
            media=MediaConfig(
                bg_video_dir=str(sample_root / "bg_grid"),
                sub_video_dir=str(sample_root / "sub_videos"),
                bgm_dir=str(sample_root / "bgm"),
                sfx_dir=str(sample_root / "sfx"),
                bgm_enabled=True,
                bgm_volume_pct=20,
                sfx_enabled=False,
                sfx_volume_pct=40,
                multi_bg_switch=False,
            ),
            layout=LayoutConfig(
                card_x_pct=50.0,
                card_y_pct=28.0,
                card_scale_pct=108.0,
                card_radius_px=0,
                card_theme="light",
                sub_enabled=True,
                sub_x_pct=50.0,
                sub_y_pct=64.0,
                sub_w_pct=86.0,
                sub_h_pct=26.0,
                sub_radius_px=0,
                mesale_banner_enabled=False,
                mesale_cta_outro_enabled=False,
            ),
        ),
        PresetProfile(
            name="Kể Chuyện Dài Tác Giả (Storytelling)",
            comment_mode=CommentMode.AUTHOR_ONLY.value,
            max_comments=10,
            voice_speed=1.15,
            voice_assign_mode=VoiceAssignMode.SINGLE.value,
            selected_voices=["capcut:BV421_vivn_streaming"],
            media=MediaConfig(
                bg_video_dir=str(sample_root / "bg_grid"),
                sub_video_dir=str(sample_root / "sub_videos"),
                bgm_dir=str(sample_root / "bgm"),
                sfx_dir=str(sample_root / "sfx"),
                bgm_enabled=True,
                bgm_volume_pct=18,
                sfx_enabled=False,
                sfx_volume_pct=0,
            ),
            layout=LayoutConfig(
                card_x_pct=50.0,
                card_y_pct=34.0,
                card_scale_pct=110.0,
                card_radius_px=12,
                card_theme="dark",
                sub_enabled=True,
                sub_x_pct=50.0,
                sub_y_pct=68.0,
                sub_w_pct=88.0,
                sub_h_pct=24.0,
                sub_radius_px=12,
                mesale_banner_enabled=False,
                mesale_cta_outro_enabled=False,
            ),
        ),
        PresetProfile(
            name="Bình Luận Hài Meme (Có SFX Chuyển Cảnh)",
            comment_mode=CommentMode.TOP_LIKES_NO_AUTHOR.value,
            max_comments=8,
            voice_speed=1.25,
            voice_assign_mode=VoiceAssignMode.RANDOM.value,
            selected_voices=[
                "capcut:BV421_vivn_streaming",
                "capcut:BV074_streaming",
                "capcut:BV075_streaming_vibrato_dsp",
                "capcut:BV560_streaming",
            ],
            media=MediaConfig(
                bg_video_dir=str(sample_root / "bg_grid"),
                sub_video_dir=str(sample_root / "sub_videos"),
                bgm_dir=str(sample_root / "bgm"),
                sfx_dir=str(sample_root / "sfx"),
                bgm_enabled=True,
                bgm_volume_pct=20,
                sfx_enabled=True,
                sfx_volume_pct=40,
            ),
            layout=LayoutConfig(
                mesale_banner_enabled=False,
                mesale_cta_outro_enabled=False,
            ),
        ),
    ]
