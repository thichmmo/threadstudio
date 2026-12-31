"""Unified Multi-Engine TTS Router (K07VN/capcut-tts-api + Edge-TTS + pnnbao97/VieNeu-TTS)."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import inspect
import json
import logging
import os
from pathlib import Path
import random
import re
import threading
import time
from typing import Any, Callable
from urllib.parse import urlparse
import urllib.request
import uuid
import wave

from ..core.models import SegmentItem, VoiceAssignMode
from ..core.platform_utils import run_subprocess_safe, warmup_ffmpeg_once, with_win_retry

logger = logging.getLogger("threadstudio")

# Protect VieNeu on-device model creation + inference across concurrent jobs/worker threads
_VIENEU_LOCK = threading.Lock()
_VIENEU_SINGLETON: Any = None

_EMOTION_TAG_RE = re.compile(r"\[(?:cười|thở dài|ngạc nhiên|thì thầm)\]", re.IGNORECASE)
_VALID_VOICE_PREFIXES = ("capcut:", "edge:", "vieneu:")
_EXCLUDED_VOICE_IDS = frozenset({"multi_male_felipe_uranus_bigtts"})
_MALE_TOKEN_RE = re.compile(
    r"(?:^|[^a-zA-Zàáảãạăắằẳẵặâấầẩẫậèéẻẽẹêếềểễệìíỉĩịòóỏõọôốồổỗộơớờởỡợùúủũụưứừửữựỳýỷỹỵđ])"
    r"(?:nam|đăng|dang|minh|adam|male|felipe|alex)"
    r"(?:$|[^a-zA-Zàáảãạăắằẳẵặâấầẩẫậèéẻẽẹêếềểễệìíỉĩịòóỏõọôốồổỗộơớờởỡợùúủũụưứừửữựỳýỷỹỵđ])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class VoiceOption:
    full_id: str        # e.g. "capcut:BV421_vivn_streaming", "edge:vi-VN-HoaiMyNeural", "vieneu:Ngọc Huyền"
    provider: str       # "capcut" | "edge" | "vieneu"
    raw_voice: str
    display_name: str
    badge: str


# Static fallback catalog of live CapCut Vietnamese voices (from K07VN/capcut-tts-api Voice.json)
CAPCUT_LIVE_VI_VOICES: tuple[tuple[str, str], ...] = (
    ("BV421_vivn_streaming", "Nhỏ Ngọt Ngào"),
    ("vi_female_huong", "Giọng Nữ Phổ Thông"),
    ("BV074_streaming_dsp", "Giọng Bé"),
    ("BV074_streaming", "Cô Gái Hoạt Ngôn"),
    ("BV075_streaming_vibrato_dsp", "Việt Méo"),
    ("BV562_streaming", "Mai"),
    ("multi_female_yangguangnv_uranus_bigtts", "Ban Mai"),
    ("multi_female_richgirl_uranus_bigtts", "Review Phim new"),
    ("multi_female_quanweinv_uranus_bigtts", "Bản Tin 1"),
    ("multi_female_stokie_uranus_bigtts", "Review Phim 4"),
    ("multi_female_sisi_uranus_bigtts", "Bản Tin nữ"),
    ("multi_female_daqi_uranus_bigtts", "Review Phim 3"),
    ("multi_female_xyf04auto_uranus_bigtts", "Review Phim 2"),
    ("multi_female_kiwi_uranus_bigtts", "Sunny Idol"),
    ("BV075_streaming_demon_dsp", "Kenny Đại Đế"),
    ("BV075_streaming_robot_dsp", "Robot VN"),
    ("multi_female_peiqi_uranus_bigtts", "Giọng Gái Mới Lớn"),
    ("multi_female_xinwenjieshuo_uranus_bigtts", "Nam bản tin"),
    ("multi_female_tianmeijieshuo_uranus_bigtts", "Quên Tên Tự Test"),
    ("BV075_streaming", "Thanh Niên Tự Tin"),
    ("BV560_streaming", "Alex Đại Đế"),
)

_CAPCUT_FALLBACK_VOICES: list[VoiceOption] = [
    VoiceOption(
        full_id=f"capcut:{vtype}",
        provider="capcut",
        raw_voice=vtype,
        display_name=f"{dname} ({vtype})",
        badge="CapCut",
    )
    for vtype, dname in CAPCUT_LIVE_VI_VOICES
]

_EDGE_VOICES: list[VoiceOption] = [
    VoiceOption("edge:vi-VN-HoaiMyNeural", "edge", "vi-VN-HoaiMyNeural", "Hoài My — Nữ Miền Nam (Edge Free)", "Edge"),
    VoiceOption("edge:vi-VN-NamMinhNeural", "edge", "vi-VN-NamMinhNeural", "Nam Minh — Nam Miền Bắc (Edge Free)", "Edge"),
]

_VIENEU_PRESETS: list[VoiceOption] = [
    VoiceOption("vieneu:Ngọc Huyền", "vieneu", "Ngọc Huyền", "Ngọc Huyền — Nữ Kể Chuyện (VieNeu)", "VieNeu"),
    VoiceOption("vieneu:Hải Đăng", "vieneu", "Hải Đăng", "Hải Đăng — Nam Trầm Ấm (VieNeu)", "VieNeu"),
    VoiceOption("vieneu:Thiện Minh", "vieneu", "Thiện Minh", "Thiện Minh — Nam Trẻ Trung (VieNeu)", "VieNeu"),
    VoiceOption("vieneu:Adam bựa", "vieneu", "Adam bựa", "Adam Bựa — Đọc Comment Hài (VieNeu)", "VieNeu"),
    VoiceOption("vieneu:__clone__", "vieneu", "__clone__", "Giọng Nhân Bản Riêng (3–8s Clone)", "VieNeu Clone"),
]


def _is_male_voice(voice_id: str) -> bool:
    """Return True if voice_id represents a male voice, without false-matching 'female'."""
    low = (voice_id or "").lower()
    if "female" in low:
        return False
    if any(marker in low for marker in ("bv075", "bv560", "namminh", "_male", "male_")):
        return True
    return bool(_MALE_TOKEN_RE.search(low))


def _strip_emotion_cues(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", _EMOTION_TAG_RE.sub(" ", text)).strip()
    cleaned = re.sub(r"\s+([,.!?;:])", r"\1", cleaned)
    return cleaned or "..."


def _sleep_cancellable(seconds: float, cancel_event: threading.Event | None = None) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("TTS đã bị hủy theo yêu cầu.")
        rem = deadline - time.monotonic()
        if rem <= 0:
            return
        time.sleep(min(0.2, rem))


def _is_transient_capcut_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(
        k in msg
        for k in (
            "ret='3100'",
            'ret="3100"',
            "ret=3100",
            "ret='1014'",
            'ret="1014"',
            "ret=1014",
            "rate limit",
            "system busy",
            "too many requests",
            "http 429",
            "http 500",
            "http 502",
            "http 503",
            "http 504",
            "timed out",
            "connection",
            "remotely closed",
        )
    )


class TTSRouter:
    """Thread-safe multi-provider Vietnamese TTS engine with automatic WAV normalization."""

    def __init__(
        self,
        *,
        capcut_device_json: str = "",
        vieneu_endpoint: str = "",
        vieneu_clone_ref_audio: str = "",
        vieneu_clone_ref_text: str = "",
    ) -> None:
        self.capcut_device_json = capcut_device_json
        self.vieneu_endpoint = vieneu_endpoint.strip()
        self.vieneu_clone_ref_audio = vieneu_clone_ref_audio.strip()
        self.vieneu_clone_ref_text = vieneu_clone_ref_text.strip()
        self._vieneu_sdk: Any = None
        self._capcut_lock = threading.Lock()
        self._capcut_client: Any = None

    def _make_capcut_client(self, *, timeout: float = 30.0) -> Any:
        """Create a CapCutClient with an isolated random virtual device_id to avoid cross-thread ret=3100 throttling."""
        from capcut_tts_api import CapCutClient
        from capcut_tts_api.config import DEFAULT_DEVICE

        if self.capcut_device_json and Path(self.capcut_device_json).is_file():
            with self._capcut_lock:
                return CapCutClient(device=self.capcut_device_json, timeout=timeout)

        fresh_id = str(random.randint(10**18, 10**19 - 1))
        fresh_dev = dict(DEFAULT_DEVICE, device_id=fresh_id, iid=fresh_id, tdid=fresh_id)
        return CapCutClient(device=fresh_dev, timeout=timeout)

    def _get_capcut_client(self) -> Any:
        return self._make_capcut_client(timeout=30.0)

    @staticmethod
    def available_voices() -> list[VoiceOption]:
        voices: list[VoiceOption] = []
        # 1. Load live Vietnamese voices from K07VN/capcut-tts-api catalog (short timeout so UI never stalls)
        capcut_voices: list[VoiceOption] = []
        try:
            from capcut_tts_api import CapCutClient

            client = CapCutClient(timeout=6)
            for v in client.list_voices(lang="vi-VN"):
                if "Neural" in v.voice_type:
                    # Handled natively by Edge-TTS provider below
                    continue
                if v.voice_type in _EXCLUDED_VOICE_IDS:
                    continue
                capcut_voices.append(
                    VoiceOption(
                        full_id=f"capcut:{v.voice_type}",
                        provider="capcut",
                        raw_voice=v.voice_type,
                        display_name=f"{v.display_name.strip()} ({v.voice_type})",
                        badge="CapCut",
                    )
                )
        except Exception as exc:
            logger.warning("Failed to load live CapCut voice catalog, using built-in catalog: %s", exc)

        voices.extend(capcut_voices if capcut_voices else _CAPCUT_FALLBACK_VOICES)

        # 2. Edge-TTS neural voices
        voices.extend(_EDGE_VOICES)

        # 3. VieNeu-TTS v3 Turbo presets & instant voice clone
        voices.extend(_VIENEU_PRESETS)
        return voices

    @staticmethod
    def vieneu_installed() -> bool:
        try:
            import vieneu  # noqa: F401
            return True
        except Exception:
            return False

    def assign_voices(
        self,
        segments: list[SegmentItem],
        pool: list[str],
        mode: str = VoiceAssignMode.RANDOM.value,
    ) -> None:
        usable = [
            v for v in pool
            if v and v.partition(":")[2].strip() not in _EXCLUDED_VOICE_IDS and v.strip() not in _EXCLUDED_VOICE_IDS
        ] or ["capcut:BV421_vivn_streaming", "capcut:BV075_streaming"]
        prev = ""
        rr_idx = 0
        for seg in segments:
            if not seg.enabled:
                continue
            cur = (seg.voice_id or "").strip()
            cur_raw = cur.partition(":")[2].strip()
            if cur and cur.startswith(_VALID_VOICE_PREFIXES) and cur_raw and cur_raw not in _EXCLUDED_VOICE_IDS:
                prev = cur
                rr_idx += 1
                continue
            if mode == VoiceAssignMode.SINGLE.value or len(usable) == 1:
                picked = usable[0]
            elif mode == VoiceAssignMode.ROUND_ROBIN.value:
                picked = usable[rr_idx % len(usable)]
            else:
                choices = [v for v in usable if v != prev] or usable
                picked = random.choice(choices)
            seg.voice_id = picked
            prev = picked
            rr_idx += 1

    def synthesize_single(
        self,
        text: str,
        voice_full_id: str,
        out_wav: Path,
        *,
        speed: float = 1.20,
        cancel_event: threading.Event | None = None,
    ) -> float:
        """Synthesize one text snippet into a 44.1kHz stereo WAV and return duration in seconds."""
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("TTS đã bị hủy theo yêu cầu.")

        warmup_ffmpeg_once()
        out_wav.parent.mkdir(parents=True, exist_ok=True)
        uid = uuid.uuid4().hex[:6]

        provider, _, raw_voice = (voice_full_id or "").partition(":")
        provider = provider.strip().lower()
        raw_voice = raw_voice.strip()
        if not raw_voice or raw_voice in _EXCLUDED_VOICE_IDS:
            provider, raw_voice = "capcut", "BV421_vivn_streaming"

        clean_text = text.strip() or "..."
        is_male = _is_male_voice(f"{provider}:{raw_voice}")
        edge_fb = ("edge", "vi-VN-NamMinhNeural" if is_male else "vi-VN-HoaiMyNeural")
        capcut_fb = ("capcut", "BV075_streaming" if is_male else "BV421_vivn_streaming")

        # Build smart cross-provider fallback chain
        attempts: list[tuple[str, str]] = [(provider, raw_voice)]
        if provider == "capcut":
            if capcut_fb not in attempts:
                attempts.append(capcut_fb)
            attempts.append(edge_fb)
        else:
            attempts.append(capcut_fb)
            if edge_fb not in attempts:
                attempts.append(edge_fb)

        tmp_files: list[Path] = []
        last_exc: Exception | None = None

        try:
            for idx, (prov, voice) in enumerate(attempts, start=1):
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("TTS đã bị hủy theo yêu cầu.")

                raw_ext = ".wav" if prov == "vieneu" else ".mp3"
                raw_tmp = out_wav.with_name(f"{out_wav.stem}.{uid}.raw{idx}{raw_ext}")
                tmp_files.append(raw_tmp)

                try:
                    used_native_speed = False
                    if prov == "capcut":
                        self._synth_capcut(clean_text, voice, raw_tmp, cancel_event=cancel_event)
                    elif prov == "vieneu":
                        self._synth_vieneu(clean_text, voice, raw_tmp)
                    else:
                        self._synth_edge(clean_text, voice, raw_tmp, speed=speed, cancel_event=cancel_event)
                        used_native_speed = True

                    if not raw_tmp.exists() or raw_tmp.stat().st_size < 100:
                        raise RuntimeError(f"TTS provider '{prov}' returned empty audio for {voice}")

                    effective_speed = 1.0 if used_native_speed else speed
                    _normalize_to_wav(raw_tmp, out_wav, speed=effective_speed, cancel_event=cancel_event)

                    dur = wav_duration_sec(out_wav)
                    if dur <= 0.05:
                        raise RuntimeError(f"Synthesized WAV is empty/corrupt ({dur:.3f}s)")
                    return dur
                except Exception as exc:
                    if cancel_event is not None and cancel_event.is_set():
                        raise
                    last_exc = exc
                    if idx < len(attempts):
                        next_prov, next_voice = attempts[idx]
                        logger.warning(
                            "TTS %s:%s failed (%s) — falling back to %s:%s",
                            prov,
                            voice,
                            exc,
                            next_prov,
                            next_voice,
                        )
                        continue
                    raise
        finally:
            for tmp_p in tmp_files:
                try:
                    tmp_p.unlink(missing_ok=True)
                except Exception:
                    pass

        assert last_exc is not None
        raise last_exc

    def synthesize_segments_parallel(
        self,
        segments: list[SegmentItem],
        audio_dir: Path,
        *,
        speed: float = 1.20,
        max_workers: int = 4,
        cancel_event: threading.Event | None = None,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> float:
        """Synthesize all enabled segments concurrently and build contiguous timeline."""
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("TTS đã bị hủy theo yêu cầu.")

        audio_dir.mkdir(parents=True, exist_ok=True)
        enabled = [s for s in segments if s.enabled and (s.spoken_text.strip() or s.raw_text.strip())]
        if not enabled:
            raise RuntimeError("Không có đoạn nội dung nào được bật để tạo giọng đọc.")

        # Pre-warm FFmpeg once sequentially so Windows Defender completes binary scan before parallel threads
        warmup_ffmpeg_once()

        total_segs = len(enabled)
        completed_segs = 0

        def _synth_one_staggered(
            idx_i: int,
            txt_i: str,
            voice_i: str,
            wav_i: Path,
        ) -> float:
            # Gentle stagger on initial wave so parallel workers don't slam CapCut/Edge in the exact same ms
            if idx_i > 0 and idx_i < max(1, max_workers):
                _sleep_cancellable(0.25 * idx_i, cancel_event)
            return self.synthesize_single(
                txt_i,
                voice_i,
                wav_i,
                speed=speed,
                cancel_event=cancel_event,
            )

        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
            futs = {}
            for idx, seg in enumerate(enabled):
                if cancel_event is not None and cancel_event.is_set():
                    for pending in futs:
                        pending.cancel()
                    raise InterruptedError("TTS đã bị hủy theo yêu cầu.")
                txt = seg.spoken_text.strip() or seg.raw_text.strip()
                wav_path = audio_dir / f"{idx:02d}_{seg.seg_id}.wav"
                fut = pool.submit(
                    _synth_one_staggered,
                    idx,
                    txt,
                    seg.voice_id,
                    wav_path,
                )
                futs[fut] = (seg, wav_path)

            for fut in as_completed(futs):
                if cancel_event is not None and cancel_event.is_set():
                    for pending in futs:
                        pending.cancel()
                    raise InterruptedError("TTS đã bị hủy theo yêu cầu.")
                seg, wav_path = futs[fut]
                dur = fut.result()
                if dur <= 0.05:
                    raise RuntimeError(f"Synthesized WAV is empty/corrupt: {wav_path}")
                seg.audio_wav_path = str(wav_path)
                seg.duration_sec = round(dur, 3)
                completed_segs += 1
                if on_progress is not None:
                    try:
                        on_progress(completed_segs, total_segs)
                    except Exception:
                        pass

        # Build timeline timestamps with a natural 0.30s breather pause between comments
        pause_sec = 0.30
        cursor = 0.0
        for i, seg in enumerate(enabled):
            seg.start_sec = round(cursor, 3)
            extra = pause_sec if i < len(enabled) - 1 else 0.35
            seg.end_sec = round(cursor + seg.duration_sec + extra, 3)
            cursor = seg.end_sec

        return round(cursor, 3)

    # ---- Provider implementations ----

    def _synth_capcut(
        self,
        text: str,
        voice_type: str,
        dest: Path,
        *,
        cancel_event: threading.Event | None = None,
    ) -> None:
        spoken = _strip_emotion_cues(text)

        # 1. Create TTS task with fresh virtual device_id and retry on transient rate-limit/busy errors
        client: Any = None
        create_res: dict[str, Any] | None = None
        last_create_err: Exception | None = None
        for attempt in range(3):
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("TTS đã bị hủy theo yêu cầu.")
            client = self._make_capcut_client(timeout=30.0)
            try:
                create_res = client.create_tts_task(spoken, voice=voice_type)
                break
            except Exception as exc:
                last_create_err = exc
                if attempt < 2 and _is_transient_capcut_error(exc):
                    _sleep_cancellable(1.2 * (attempt + 1) + random.uniform(0.15, 0.55), cancel_event)
                    continue
                raise

        if create_res is None:
            raise last_create_err or RuntimeError(f"CapCut create_tts_task failed for {voice_type}")

        tasks = (create_res.get("data") or {}).get("tasks") or []
        if not tasks:
            raise RuntimeError(f"CapCut API returned no task for {voice_type}: {create_res}")

        task_id = tasks[0]["id"]
        token = tasks[0]["token"]
        bind_id = tasks[0].get("bind_id") or (create_res.get("data") or {}).get("bind_id") or ""

        # 2. Wait briefly before first poll, then tolerate transient ret='3100' (task rate limit) while polling
        _sleep_cancellable(1.5, cancel_event)
        deadline = time.monotonic() + 75.0
        query_res: dict[str, Any] | None = None
        consecutive_errors = 0

        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("TTS đã bị hủy theo yêu cầu.")
            try:
                res = client.query_tts_task(task_id, token, bind_id=bind_id)
                consecutive_errors = 0
                q_tasks = (res.get("data") or {}).get("tasks") or []
                if q_tasks:
                    st = str(q_tasks[0].get("status") or "").lower()
                    if st in {"success", "succeed", "succeeded", "completed", "done"}:
                        query_res = res
                        break
                    if st == "failed":
                        raise RuntimeError(f"CapCut TTS task failed for {voice_type}: {res}")
                _sleep_cancellable(1.4 + random.uniform(0.1, 0.35), cancel_event)
            except InterruptedError:
                raise
            except Exception as exc:
                if _is_transient_capcut_error(exc) and consecutive_errors < 10:
                    consecutive_errors += 1
                    wait_s = min(2.8, 1.45 + 0.25 * consecutive_errors) + random.uniform(0.1, 0.45)
                    logger.debug(
                        "CapCut query_tts_task transient throttle (%s) for %s — retrying poll #%d in %.1fs",
                        exc,
                        voice_type,
                        consecutive_errors,
                        wait_s,
                    )
                    _sleep_cancellable(wait_s, cancel_event)
                    continue
                raise

        if query_res is None:
            raise TimeoutError(f"CapCut TTS task timed out after 75s for {voice_type}")

        # 3. Download synthesized audio with retry
        last_dl_err: Exception | None = None
        for dl_try in range(2):
            try:
                with_win_retry(lambda: client.download_tts_audio(query_res, str(dest)))
                last_dl_err = None
                break
            except Exception as exc:
                last_dl_err = exc
                if dl_try == 0:
                    _sleep_cancellable(0.8, cancel_event)
                    continue
                raise
        if last_dl_err is not None:
            raise last_dl_err
        if not dest.exists() or dest.stat().st_size < 100:
            raise RuntimeError(f"CapCut TTS returned empty artifact for {voice_type}")

    def _synth_edge(
        self,
        text: str,
        voice_name: str,
        dest: Path,
        *,
        speed: float = 1.20,
        cancel_event: threading.Event | None = None,
    ) -> None:
        import edge_tts

        spoken = _strip_emotion_cues(text)
        clamped = max(0.5, min(2.0, float(speed)))
        pct = int(round((clamped - 1.0) * 100))
        rate_str = f"{pct:+d}%"

        alt_voice = (
            "vi-VN-HoaiMyNeural"
            if voice_name == "vi-VN-NamMinhNeural"
            else "vi-VN-NamMinhNeural"
        )
        attempt_voices = [voice_name, voice_name, alt_voice]
        last_exc: Exception | None = None

        for attempt_idx, target_voice in enumerate(attempt_voices):
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("TTS đã bị hủy theo yêu cầu.")
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass

            async def _run(v_name: str = target_voice) -> None:
                comm = edge_tts.Communicate(text=spoken, voice=v_name, rate=rate_str)
                await comm.save(str(dest))

            try:
                asyncio.run(asyncio.wait_for(_run(), timeout=25))
                if dest.exists() and dest.stat().st_size >= 100:
                    return
                last_exc = RuntimeError(f"Edge-TTS returned empty artifact for {target_voice}")
            except Exception as exc:
                last_exc = exc

            if attempt_idx < len(attempt_voices) - 1:
                backoff = (0.85 * (attempt_idx + 1)) + random.uniform(0.15, 0.55)
                logger.debug(
                    "Edge-TTS attempt %d/%d failed (%s) — retrying in %.1fs",
                    attempt_idx + 1,
                    len(attempt_voices),
                    last_exc,
                    backoff,
                )
                _sleep_cancellable(backoff, cancel_event)

        raise last_exc or RuntimeError(f"Edge-TTS failed for {voice_name}")

    def _synth_vieneu(self, text: str, preset_name: str, dest: Path) -> None:
        global _VIENEU_SINGLETON

        if preset_name == "__clone__":
            ref_path = Path(self.vieneu_clone_ref_audio) if self.vieneu_clone_ref_audio else None
            if ref_path is None or not ref_path.is_file():
                raise RuntimeError("Chưa chọn file âm thanh mẫu hợp lệ cho chế độ VieNeu Clone (__clone__).")

        # Option A: Local HTTP endpoint (e.g. vieneu webui / FastAPI)
        if self.vieneu_endpoint:
            parsed_ep = urlparse(self.vieneu_endpoint)
            if parsed_ep.scheme.lower() not in {"http", "https"} or not parsed_ep.hostname:
                raise ValueError(f"VieNeu endpoint không hợp lệ (chỉ hỗ trợ http/https): {self.vieneu_endpoint!r}")

            payload = {"text": text, "voice": preset_name}
            if preset_name == "__clone__":
                payload["ref_audio"] = self.vieneu_clone_ref_audio
                payload["ref_text"] = self.vieneu_clone_ref_text
            req = urllib.request.Request(
                self.vieneu_endpoint.rstrip("/") + "/tts",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                raw_bytes = resp.read()
            if ctype.startswith("application/json") or ctype.startswith("text/"):
                raise RuntimeError(f"VieNeu endpoint returned non-audio ({ctype}): {raw_bytes[:200]!r}")
            if len(raw_bytes) < 100:
                raise RuntimeError(f"VieNeu endpoint returned empty audio ({len(raw_bytes)} bytes)")
            with_win_retry(lambda: dest.write_bytes(raw_bytes))
            return

        # Option B: On-device Python SDK (pnnbao97/VieNeu-TTS), strictly serialized via _VIENEU_LOCK
        from vieneu import Vieneu

        with _VIENEU_LOCK:
            if _VIENEU_SINGLETON is None:
                _VIENEU_SINGLETON = Vieneu()
            sdk = _VIENEU_SINGLETON
            self._vieneu_sdk = sdk

            if preset_name == "__clone__":
                audio = sdk.infer(
                    text=text,
                    ref_audio=self.vieneu_clone_ref_audio,
                    ref_text=self.vieneu_clone_ref_text or None,
                )
            else:
                voice_arg: Any = preset_name
                if hasattr(sdk, "get_preset_voice"):
                    try:
                        resolved = sdk.get_preset_voice(preset_name)
                        if resolved is not None:
                            voice_arg = resolved
                    except Exception as exc:
                        logger.warning("VieNeu get_preset_voice(%r) failed: %s", preset_name, exc)
                audio = sdk.infer(text=text, voice=voice_arg)
            with_win_retry(lambda: sdk.save(audio, str(dest)))

        if not dest.exists() or dest.stat().st_size < 100:
            raise RuntimeError(f"VieNeu SDK returned empty artifact for {preset_name}")


def _normalize_to_wav(
    src: Path,
    dst_wav: Path,
    *,
    speed: float = 1.0,
    cancel_event: threading.Event | None = None,
) -> None:
    """Convert MP3/WAV to 44.1kHz 16-bit stereo WAV, apply speed & loudness normalization."""
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("FFmpeg normalize đã bị hủy theo yêu cầu.")

    filters: list[str] = []
    clamped = max(0.5, min(2.0, float(speed)))
    if abs(clamped - 1.0) > 0.02:
        filters.append(f"atempo={clamped:.3f}")
    filters.append("dynaudnorm=f=150:g=15")
    af = ",".join(filters)

    tmp_wav = Path(f"{dst_wav}.tmp.wav")
    cmd = [
        "ffmpeg", "-y",
        "-i", str(src),
        "-af", af,
        "-ar", "44100",
        "-ac", "2",
        "-c:a", "pcm_s16le",
        str(tmp_wav),
    ]
    run_kw: dict[str, Any] = {"capture_output": True, "text": True, "timeout": 60}
    if cancel_event is not None and "cancel_event" in inspect.signature(run_subprocess_safe).parameters:
        run_kw["cancel_event"] = cancel_event

    try:
        res = run_subprocess_safe(cmd, **run_kw)
        if res.returncode != 0 or not tmp_wav.exists() or tmp_wav.stat().st_size < 100:
            raise RuntimeError(f"FFmpeg audio normalize failed: {(res.stderr or '')[-300:]}")
        with_win_retry(lambda: os.replace(tmp_wav, dst_wav))
    except Exception:
        try:
            tmp_wav.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def wav_duration_sec(wav_path: Path) -> float:
    def _read() -> float:
        with wave.open(str(wav_path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            return frames / float(rate) if rate else 0.0

    return with_win_retry(_read)
