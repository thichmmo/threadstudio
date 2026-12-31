"""High-speed FFmpeg compositor (1080x1920 9:16, NVENC GPU auto-detection, 3-channel audio mix)."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import errno
from functools import lru_cache
import json
import logging
import math
import os
from pathlib import Path
import random
import re
import shutil
import threading
import uuid
import wave

import numpy as np

from ..core.models import LayoutConfig, MediaConfig, SegmentItem, VideoJob
from ..core.platform_utils import QT_RENDER_LOCK, atomic_write_text, run_subprocess_safe, with_win_retry

logger = logging.getLogger("threadstudio")

CANVAS_W = 1080
CANVAS_H = 1920
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac"}

_WIN_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

_FINAL_MP4_LOCK = threading.Lock()
_RESERVED_MP4_KEYS: set[str] = set()


def _reserve_unique_mp4_path(dest_dir: Path, safe_slug: str) -> tuple[Path, str]:
    """Reserve a collision-free `<slug>.mp4` (or `<slug>_2.mp4`, ...) inside `dest_dir`."""
    with _FINAL_MP4_LOCK:
        with_win_retry(lambda: dest_dir.mkdir(parents=True, exist_ok=True))
        idx = 1
        while True:
            name = f"{safe_slug}.mp4" if idx == 1 else f"{safe_slug}_{idx}.mp4"
            cand = dest_dir / name
            key = os.path.normcase(str(cand.resolve()))
            if key not in _RESERVED_MP4_KEYS and not cand.exists():
                _RESERVED_MP4_KEYS.add(key)
                return cand, key
            idx += 1


def _release_mp4_reservation(key: str) -> None:
    with _FINAL_MP4_LOCK:
        _RESERVED_MP4_KEYS.discard(key)


def _atomic_move_mp4(src: Path, dst: Path) -> None:
    """Move rendered MP4 atomically onto `dst`, handling cross-drive targets cleanly."""
    try:
        with_win_retry(lambda: os.replace(str(src), str(dst)))
    except OSError as exc:
        if getattr(exc, "winerror", None) == 17 or getattr(exc, "errno", None) == errno.EXDEV:
            tmp_dst = dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:6]}.part")
            try:
                with_win_retry(lambda: shutil.copy2(str(src), str(tmp_dst)))
                with_win_retry(lambda: os.replace(str(tmp_dst), str(dst)))
                try:
                    src.unlink(missing_ok=True)
                except OSError:
                    pass
            except BaseException:
                try:
                    tmp_dst.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        else:
            with_win_retry(lambda: shutil.move(str(src), str(dst)))


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Task cancelled")


def _sanitize_slug(slug: str) -> str:
    """Sanitize output filename stem against path separators, invalid chars, and Windows device names."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", (slug or "").strip())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip(" .-")
    if (
        not cleaned
        or cleaned.upper() in _WIN_RESERVED_NAMES
        or cleaned.split(".")[0].upper() in _WIN_RESERVED_NAMES
    ):
        cleaned = f"threads-{cleaned}" if cleaned else "threads-video"
    return cleaned[:100].rstrip(" .-") or "threads-video"


@contextmanager
def _filter_script_file(directory: Path, filter_text: str) -> Iterator[Path]:
    """Write FFmpeg filter_complex to a temporary UTF-8 file to avoid Windows 32K CLI limit."""
    directory.mkdir(parents=True, exist_ok=True)
    script_path = directory / f"_fc_{uuid.uuid4().hex[:10]}.txt"
    try:
        atomic_write_text(script_path, filter_text)
        yield script_path
    finally:
        try:
            if script_path.exists():
                script_path.unlink()
        except OSError:
            pass


@lru_cache(maxsize=1)
def nvenc_available() -> bool:
    """Test whether h264_nvenc actually initializes with the exact production flags."""
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1",
        "-c:v", "h264_nvenc", "-preset", "p4", "-cq", "21", "-b:v", "0",
        "-f", "null", "-",
    ]
    try:
        res = run_subprocess_safe(cmd, capture_output=True, timeout=8)
        return res.returncode == 0
    except Exception:
        return False


def probe_duration(media_path: Path, *, cancel_event: threading.Event | None = None) -> float:
    cmd = [
        "ffprobe", "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        str(media_path),
    ]
    try:
        res = run_subprocess_safe(cmd, capture_output=True, text=True, timeout=10, cancel_event=cancel_event)
        info = json.loads(res.stdout)
        return float(info["format"]["duration"])
    except InterruptedError:
        raise
    except Exception:
        return 4.0


def list_media_files(folder: str, exts: set[str]) -> list[Path]:
    if not folder:
        return []
    p = Path(folder)
    if not p.exists() or not p.is_dir():
        return []
    return sorted([f for f in p.iterdir() if f.is_file() and f.suffix.lower() in exts])


def compose_final_video(
    job: VideoJob,
    out_dir: Path,
    *,
    prefer_nvenc: bool = True,
    cancel_event: threading.Event | None = None,
    final_mp4_dir: Path | None = None,
) -> Path:
    """Assemble narration, BGM, SFX, single/multi-scene backgrounds, B-roll, Mê Sale Banner, and timed cards."""
    from .mesale_renderer import render_mesale_banner_overlay_asset, render_mesale_cta_showcase_mp4

    _check_cancel(cancel_event)
    segments = job.enabled_segments
    if not segments:
        raise RuntimeError("Job không có đoạn nội dung hợp lệ để ghép video.")

    total_dur = max(1.0, max(s.end_sec for s in segments))
    job.total_duration_sec = total_dur

    temp_artifacts: list[Path] = []
    try:
        # 1. Build master audio track (narration + transition SFX + looped BGM)
        narration_wav = out_dir / "narration.wav"
        _build_narration_wav(segments, narration_wav, total_dur)
        _check_cancel(cancel_event)

        master_audio_wav = out_dir / "audio" / "master_mix.wav"
        temp_artifacts.append(master_audio_wav)
        selected_bgm, selected_sfx = _mix_master_audio(
            narration_wav=narration_wav,
            segments=segments,
            media=job.media,
            total_dur=total_dur,
            out_wav=master_audio_wav,
            clean_ui_sfx=job.layout.mesale_banner_enabled,
            cancel_event=cancel_event,
        )
        _check_cancel(cancel_event)

        # 2. Pick single background video OR build dynamic multi-background reel
        bg_candidates = list_media_files(job.media.bg_video_dir, VIDEO_EXTS)
        if not bg_candidates:
            raise RuntimeError(f"Không tìm thấy video nền (.mp4) trong thư mục: {job.media.bg_video_dir}")

        picked_bgs: list[str] = []
        if job.media.multi_bg_switch and len(bg_candidates) >= 2:
            multi_bg_path = out_dir / "video-phu" / "multi_bg_reel.mp4"
            temp_artifacts.append(multi_bg_path)
            bg_video, picked_bgs = _build_multi_bg_reel(
                bg_candidates,
                multi_bg_path,
                target_dur=total_dur + 0.5,
                switch_sec=max(2.5, job.media.bg_switch_sec),
                cancel_event=cancel_event,
            )
        else:
            bg_video = random.choice(bg_candidates)
            picked_bgs = [str(bg_video)]
        _check_cancel(cancel_event)

        # 3. Prepare concatenated muted B-roll stream (+ Mê Sale animated phone showcase during CTA segment!)
        sub_reel_mp4: Path | None = None
        sub_mask_png: Path | None = None
        cta_overlay_mp4: Path | None = None
        cta_overlay_start_sec: float | None = None
        picked_subs: list[str] = []

        if job.layout.sub_enabled:
            sub_candidates = list_media_files(job.media.sub_video_dir, VIDEO_EXTS)
            target_w = max(64, int(round(CANVAS_W * job.layout.sub_w_pct / 100.0)) & ~1)
            target_h = max(64, int(round(CANVAS_H * job.layout.sub_h_pct / 100.0)) & ~1)

            cta_showcase_mp4: Path | None = None
            cta_start_sec: float | None = None
            if segments and segments[-1].seg_id == "cta_mesale":
                cta_start_sec = max(0.0, segments[-1].start_sec)
                cta_dur = max(2.5, total_dur - cta_start_sec + 0.3)
                cta_path = out_dir / "video-phu" / "cta_mesale_showcase.mp4"
                temp_artifacts.append(cta_path)
                cta_showcase_mp4 = render_mesale_cta_showcase_mp4(
                    cta_dur,
                    target_w,
                    target_h,
                    cta_path,
                    cancel_event=cancel_event,
                )
            _check_cancel(cancel_event)

            if sub_candidates:
                sub_reel_path = out_dir / "video-phu" / "sub_reel.mp4"
                temp_artifacts.append(sub_reel_path)
                sub_reel_mp4, picked_subs = _build_sub_video_reel(
                    sub_candidates,
                    sub_reel_path,
                    target_dur=total_dur,
                    layout=job.layout,
                    max_slice_sec=max(1.5, job.media.fast_sub_cut_sec),
                    cta_showcase_mp4=cta_showcase_mp4,
                    cta_start_sec=cta_start_sec,
                    cancel_event=cancel_event,
                )
            elif cta_showcase_mp4 is not None:
                # No B-roll clips: overlay CTA showcase ONLY from cta_start_sec onward (never loop 60s!)
                cta_overlay_mp4 = cta_showcase_mp4
                cta_overlay_start_sec = cta_start_sec if cta_start_sec is not None else 0.0
                picked_subs = [str(cta_showcase_mp4)]

            if (sub_reel_mp4 is not None or cta_overlay_mp4 is not None) and job.layout.sub_radius_px > 0:
                sub_mask_png = out_dir / "video-phu" / "sub_rounded_mask.png"
                temp_artifacts.append(sub_mask_png)
                _render_rounded_mask_png(target_w, target_h, float(job.layout.sub_radius_px), sub_mask_png)
        _check_cancel(cancel_event)

        # 4. Prepare Safe-Zone Mê Sale Bottom CTA Banner overlay if enabled
        banner_asset: Path | None = None
        if job.layout.mesale_banner_enabled:
            banner_asset = render_mesale_banner_overlay_asset(
                job.layout,
                out_dir / "styled-cards",
                cancel_event=cancel_event,
            )
            if banner_asset is not None and banner_asset.suffix.lower() == ".mov":
                temp_artifacts.append(banner_asset)
        _check_cancel(cancel_event)

        # Save diagnostic JSON artifacts atomically matching original Threads Studio's output layout
        atomic_write_text(
            out_dir / "selected-media.json",
            json.dumps(
                {
                    "background": str(bg_video),
                    "backgrounds_used": picked_bgs,
                    "sub_videos": picked_subs,
                    "bgm": selected_bgm,
                    "sfx": selected_sfx,
                    "mesale_banner": str(banner_asset) if banner_asset else "",
                },
                ensure_ascii=False,
                indent=2,
            ),
        )
        atomic_write_text(
            out_dir / "v2-layout.json",
            json.dumps(job.layout.to_dict(), ensure_ascii=False, indent=2),
        )
        atomic_write_text(
            out_dir / "timeline.json",
            json.dumps([s.to_dict() for s in segments], ensure_ascii=False, indent=2),
        )

        # 5. Build single-pass FFmpeg filter_complex graph into a temp file inside `out_dir`,
        # then atomically move ONLY the finished MP4 to `dest_dir` with collision-free naming.
        safe_slug = _sanitize_slug(job.title_slug)
        dest_dir = final_mp4_dir if final_mp4_dir is not None else out_dir
        with_win_retry(lambda: dest_dir.mkdir(parents=True, exist_ok=True))

        temp_mp4 = out_dir / f".render_{safe_slug}_{uuid.uuid4().hex[:6]}.mp4"
        temp_artifacts.append(temp_mp4)
        _run_ffmpeg_compositor(
            bg_video=bg_video,
            sub_reel_mp4=sub_reel_mp4,
            cta_overlay_mp4=cta_overlay_mp4,
            cta_overlay_start_sec=cta_overlay_start_sec,
            sub_mask_png=sub_mask_png,
            banner_asset=banner_asset,
            master_audio_wav=master_audio_wav,
            segments=segments,
            layout=job.layout,
            total_dur=total_dur,
            final_mp4=temp_mp4,
            prefer_nvenc=prefer_nvenc,
            cancel_event=cancel_event,
        )
        _check_cancel(cancel_event)

        final_mp4, reserve_key = _reserve_unique_mp4_path(dest_dir, safe_slug)
        try:
            _atomic_move_mp4(temp_mp4, final_mp4)
        finally:
            _release_mp4_reservation(reserve_key)

        job.output_mp4 = str(final_mp4)
        return final_mp4
    finally:
        for tmp_path in temp_artifacts:
            try:
                if tmp_path.is_file():
                    tmp_path.unlink()
            except OSError:
                pass


def _render_rounded_mask_png(w: int, h: int, radius: float, out_png: Path) -> None:
    """Render an anti-aliased grayscale mask (white inside rounded rect, black outside) for FFmpeg alphamerge."""
    from fluent_blue.compatibility.qt import QColor, QImage, QPainter, QPainterPath, QRectF

    out_png.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_png.with_name(f".{out_png.stem}.{uuid.uuid4().hex[:8]}.tmp.png")
    try:
        with QT_RENDER_LOCK:
            img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(QColor(0, 0, 0, 255))
            p = QPainter(img)
            try:
                p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                path = QPainterPath()
                path.addRoundedRect(QRectF(0.0, 0.0, float(w), float(h)), radius, radius)
                p.fillPath(path, QColor(255, 255, 255, 255))
            finally:
                p.end()

        def _save_mask() -> None:
            with QT_RENDER_LOCK:
                ok = img.save(str(tmp), "PNG")
            if not ok or not tmp.is_file() or tmp.stat().st_size <= 0:
                raise PermissionError(f"Permission denied: failed to save rounded mask PNG to {tmp}")

        with_win_retry(_save_mask, attempts=4)
        with_win_retry(lambda: os.replace(str(tmp), str(out_png)))
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _build_multi_bg_reel(
    candidates: list[Path],
    out_mp4: Path,
    *,
    target_dur: float,
    switch_sec: float = 4.6,
    cancel_event: threading.Event | None = None,
) -> tuple[Path, list[str]]:
    """Stitch multiple 9:16 background videos switching every `switch_sec` so scenery constantly changes."""
    _check_cancel(cancel_event)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    pool = list(candidates)
    random.shuffle(pool)

    n_chunks = max(1, int(math.ceil(target_dur / switch_sec)))
    inputs: list[str] = []
    chains: list[str] = []
    concat_ins: list[str] = []
    used: list[str] = []

    rem = target_dur
    for i in range(n_chunks):
        dur = min(switch_sec, rem) if i < n_chunks - 1 else max(0.6, rem)
        rem -= dur
        clip = pool[i % len(pool)]
        used.append(str(clip))
        inputs += ["-stream_loop", "-1", "-t", f"{dur:.3f}", "-i", str(clip)]
        chains.append(
            f"[{i}:v]fps=24,scale=trunc(iw*sar/2)*2:ih,setsar=1,"
            f"scale={CANVAS_W}:{CANVAS_H}:force_original_aspect_ratio=increase,"
            f"crop={CANVAS_W}:{CANVAS_H},setsar=1,format=yuv420p[bg{i}]"
        )
        concat_ins.append(f"[bg{i}]")

    flt = ";".join(chains) + f";{''.join(concat_ins)}concat=n={n_chunks}:v=1:a=0[vbg]"
    with _filter_script_file(out_mp4.parent, flt) as fc_path:
        cmd = [
            "ffmpeg", "-y", *inputs,
            "-filter_complex_script", str(fc_path),
            "-map", "[vbg]",
            "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "19",
            str(out_mp4),
        ]
        res = run_subprocess_safe(cmd, capture_output=True, text=True, timeout=360, cancel_event=cancel_event)
    _check_cancel(cancel_event)
    if res.returncode != 0 or not out_mp4.is_file():
        raise RuntimeError(f"FFmpeg multi-bg stitch failed: {(res.stderr or '')[-350:]}")
    return out_mp4, used


def _build_narration_wav(segments: list[SegmentItem], out_wav: Path, total_dur: float, sr: int = 44100) -> None:
    """Place each segment's 44.1kHz stereo WAV onto an exact sample-accurate timeline buffer."""
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    total_samples = int(math.ceil(total_dur * sr)) + sr // 4
    timeline_buf = np.zeros((total_samples, 2), dtype=np.int32)

    for seg in segments:
        if not seg.audio_wav_path:
            continue
        p = Path(seg.audio_wav_path)
        if not p.is_file():
            continue

        def _read_wav(wav_p: Path = p) -> tuple[bytes, int, int, int]:
            with wave.open(str(wav_p), "rb") as wf:
                return (
                    wf.readframes(wf.getnframes()),
                    wf.getnchannels(),
                    wf.getframerate(),
                    wf.getsampwidth(),
                )

        try:
            raw, ch, wav_sr, sampwidth = with_win_retry(_read_wav)
        except Exception as exc:
            logger.warning("Skipping unreadable WAV for segment %s (%s): %s", seg.seg_id, p, exc)
            continue

        if not raw or ch <= 0 or wav_sr <= 0:
            continue

        if sampwidth == 2:
            arr_1d = np.frombuffer(raw, dtype=np.int16).astype(np.int32)
        elif sampwidth == 1:
            logger.warning("Segment %s WAV is 8-bit PCM; converting to 16-bit.", seg.seg_id)
            arr_1d = (np.frombuffer(raw, dtype=np.uint8).astype(np.int32) - 128) * 256
        elif sampwidth == 4:
            logger.warning("Segment %s WAV is 32-bit PCM; converting to 16-bit.", seg.seg_id)
            arr_1d = np.frombuffer(raw, dtype=np.int32) >> 16
        else:
            logger.warning(
                "Skipping segment %s WAV with unsupported sample width %d bytes: %s",
                seg.seg_id,
                sampwidth,
                p,
            )
            continue

        n_frames = len(arr_1d) // ch
        if n_frames <= 0:
            continue
        arr = arr_1d[: n_frames * ch].reshape(n_frames, ch)
        if ch == 1:
            arr = np.column_stack([arr[:, 0], arr[:, 0]])
        elif ch > 2:
            arr = arr[:, :2]

        if wav_sr != sr and arr.shape[0] > 1:
            logger.warning(
                "Segment %s WAV framerate %dHz != target %dHz; resampling.",
                seg.seg_id,
                wav_sr,
                sr,
            )
            new_len = max(1, int(round(arr.shape[0] * sr / float(wav_sr))))
            old_x = np.linspace(0.0, 1.0, arr.shape[0], endpoint=False)
            new_x = np.linspace(0.0, 1.0, new_len, endpoint=False)
            left = np.interp(new_x, old_x, arr[:, 0].astype(np.float64))
            right = np.interp(new_x, old_x, arr[:, 1].astype(np.float64))
            arr = np.column_stack([np.round(left), np.round(right)]).astype(np.int32)

        start_idx = max(0, int(round(seg.start_sec * sr)))
        end_idx = min(total_samples, start_idx + arr.shape[0])
        copy_len = max(0, end_idx - start_idx)
        if copy_len > 0:
            timeline_buf[start_idx:end_idx] += arr[:copy_len]

    clipped = np.clip(timeline_buf[: int(round(total_dur * sr))], -32768, 32767).astype(np.int16)
    pcm_bytes = clipped.tobytes()

    tmp_wav = out_wav.with_name(f".{out_wav.stem}.{uuid.uuid4().hex[:8]}.tmp.wav")
    try:
        def _write_wav() -> None:
            with wave.open(str(tmp_wav), "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(pcm_bytes)

        with_win_retry(_write_wav)
        with_win_retry(lambda: os.replace(str(tmp_wav), str(out_wav)))
    finally:
        try:
            if tmp_wav.exists():
                tmp_wav.unlink()
        except OSError:
            pass


def _mix_master_audio(
    *,
    narration_wav: Path,
    segments: list[SegmentItem],
    media: MediaConfig,
    total_dur: float,
    out_wav: Path,
    clean_ui_sfx: bool = False,
    cancel_event: threading.Event | None = None,
) -> tuple[str, list[str]]:
    """Mix narration (100%) + looped BGM (bgm_volume_pct) + transition SFX (sfx_volume_pct)."""
    _check_cancel(cancel_event)
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    bgm_files = list_media_files(media.bgm_dir, AUDIO_EXTS) if media.bgm_enabled else []
    sfx_files = list_media_files(media.sfx_dir, AUDIO_EXTS) if media.sfx_enabled else []

    if clean_ui_sfx and sfx_files:
        subtle = [f for f in sfx_files if any(k in f.stem.lower() for k in ("pop", "whoosh", "click"))]
        if subtle:
            sfx_files = subtle

    chosen_bgm = str(random.choice(bgm_files)) if bgm_files else ""
    chosen_sfx: list[str] = []

    inputs: list[str] = ["-i", str(narration_wav)]
    filter_parts: list[str] = ["[0:a]volume=1.0[narr]"]
    mix_labels: list[str] = ["[narr]"]
    input_idx = 1

    if chosen_bgm and media.bgm_volume_pct > 0:
        inputs += ["-stream_loop", "-1", "-i", chosen_bgm]
        vol = media.bgm_volume_pct / 100.0
        fade_out = f",afade=t=out:st={max(0.0, total_dur - 1.2):.3f}:d=1.2" if total_dur > 2.0 else ""
        filter_parts.append(
            f"[{input_idx}:a]atrim=0:{total_dur:.3f},asetpts=PTS-STARTPTS,volume={vol:.3f}{fade_out}[bgm]"
        )
        mix_labels.append("[bgm]")
        input_idx += 1

    if sfx_files and media.sfx_volume_pct > 0 and len(segments) > 1:
        vol_sfx = media.sfx_volume_pct / 100.0
        whoosh_pool = [f for f in sfx_files if "whoosh" in f.stem.lower()]
        pop_pool = [f for f in sfx_files if "pop" in f.stem.lower() or "click" in f.stem.lower()] or sfx_files
        for t_idx, seg in enumerate(segments[1:], start=1):
            if seg.seg_id == "cta_mesale" and whoosh_pool:
                sfx_p = random.choice(whoosh_pool)
            else:
                sfx_p = random.choice(pop_pool if clean_ui_sfx else sfx_files)
            chosen_sfx.append(str(sfx_p))
            delay_ms = max(0, int(round(seg.start_sec * 1000)) - 60)
            inputs += ["-i", str(sfx_p)]
            lbl = f"sfx{t_idx}"
            filter_parts.append(f"[{input_idx}:a]volume={vol_sfx:.3f},adelay={delay_ms}:all=1[{lbl}]")
            mix_labels.append(f"[{lbl}]")
            input_idx += 1

    if len(mix_labels) == 1:
        cmd = ["ffmpeg", "-y", *inputs, "-c:a", "pcm_s16le", "-t", f"{total_dur:.3f}", str(out_wav)]
        res = run_subprocess_safe(cmd, capture_output=True, text=True, timeout=180, cancel_event=cancel_event)
    else:
        n_in = len(mix_labels)
        filter_parts.append(
            f"{''.join(mix_labels)}amix=inputs={n_in}:duration=first:dropout_transition=0:normalize=0,"
            "alimiter=limit=0.95:attack=5:release=50[aout]"
        )
        with _filter_script_file(out_wav.parent, ";".join(filter_parts)) as fc_path:
            cmd = [
                "ffmpeg", "-y",
                *inputs,
                "-filter_complex_script", str(fc_path),
                "-map", "[aout]",
                "-ar", "44100", "-ac", "2",
                "-c:a", "pcm_s16le",
                "-t", f"{total_dur:.3f}",
                str(out_wav),
            ]
            res = run_subprocess_safe(cmd, capture_output=True, text=True, timeout=180, cancel_event=cancel_event)

    _check_cancel(cancel_event)
    if res.returncode != 0 or not out_wav.is_file():
        raise RuntimeError(f"FFmpeg audio mix failed: {(res.stderr or '')[-350:]}")
    return chosen_bgm, chosen_sfx


def _build_sub_video_reel(
    candidates: list[Path],
    out_mp4: Path,
    *,
    target_dur: float,
    layout: LayoutConfig,
    max_slice_sec: float = 3.2,
    cta_showcase_mp4: Path | None = None,
    cta_start_sec: float | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[Path, list[str]]:
    """Stitch fast-paced muted B-roll clips (+ optional Mê Sale CTA showcase at the end)."""
    _check_cancel(cancel_event)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    target_w = max(64, int(round(CANVAS_W * layout.sub_w_pct / 100.0)) & ~1)
    target_h = max(64, int(round(CANVAS_H * layout.sub_h_pct / 100.0)) & ~1)
    eff_max_slice = max(1.5, float(max_slice_sec))

    broll_target = cta_start_sec if (cta_showcase_mp4 is not None and cta_start_sec is not None) else target_dur
    slices: list[tuple[Path, float]] = []

    if candidates and broll_target > 0.25:
        clip_durs = {clip: max(0.5, probe_duration(clip, cancel_event=cancel_event)) for clip in candidates}
        _check_cancel(cancel_event)
        acc = 0.0
        pool = list(candidates)
        while acc < broll_target - 0.05:
            random.shuffle(pool)
            for clip in pool:
                rem = broll_target - acc
                if rem <= 0.05:
                    break
                dur = min(rem, max(1.2, min(eff_max_slice, clip_durs[clip])))
                # Avoid tiny trailing sliver < 1.0s
                if 0.05 < (rem - dur) < 1.0:
                    dur = rem
                dur = max(0.1, dur)
                slices.append((clip, dur))
                acc += dur

    if cta_showcase_mp4 is not None and cta_showcase_mp4.is_file():
        cta_dur = max(1.0, target_dur - (broll_target if slices else 0.0) + 0.3)
        slices.append((cta_showcase_mp4, cta_dur))

    if not slices:
        raise RuntimeError("Không có đoạn video phụ hợp lệ để ghép B-roll.")

    inputs: list[str] = []
    norm_chains: list[str] = []
    concat_ins: list[str] = []

    for i, (clip, dur) in enumerate(slices):
        inputs += ["-stream_loop", "-1", "-t", f"{dur:.3f}", "-i", str(clip)]
        sar_norm = "scale=trunc(iw*sar/2)*2:ih,setsar=1"
        if layout.sub_fit == "contain" or clip == cta_showcase_mp4:
            scale_expr = (
                f"{sar_norm},"
                f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
                f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:black"
            )
        else:
            scale_expr = (
                f"{sar_norm},"
                f"scale={target_w}:{target_h}:force_original_aspect_ratio=increase,"
                f"crop={target_w}:{target_h}"
            )
        norm_chains.append(f"[{i}:v]fps=24,{scale_expr},setsar=1,format=yuv420p[sv{i}]")
        concat_ins.append(f"[sv{i}]")

    filter_str = ";".join(norm_chains) + f";{''.join(concat_ins)}concat=n={len(slices)}:v=1:a=0[vsub]"
    with _filter_script_file(out_mp4.parent, filter_str) as fc_path:
        cmd = [
            "ffmpeg", "-y",
            *inputs,
            "-filter_complex_script", str(fc_path),
            "-map", "[vsub]",
            "-t", f"{target_dur:.3f}",
            "-an",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
            str(out_mp4),
        ]
        res = run_subprocess_safe(cmd, capture_output=True, text=True, timeout=360, cancel_event=cancel_event)
    _check_cancel(cancel_event)
    if res.returncode != 0 or not out_mp4.is_file():
        raise RuntimeError(f"FFmpeg sub-video stitch failed: {(res.stderr or '')[-350:]}")
    return out_mp4, [str(p) for p, _ in slices]


def _run_ffmpeg_compositor(
    *,
    bg_video: Path,
    sub_reel_mp4: Path | None,
    cta_overlay_mp4: Path | None = None,
    cta_overlay_start_sec: float | None = None,
    sub_mask_png: Path | None,
    banner_asset: Path | None,
    master_audio_wav: Path,
    segments: list[SegmentItem],
    layout: LayoutConfig,
    total_dur: float,
    final_mp4: Path,
    prefer_nvenc: bool,
    cancel_event: threading.Event | None = None,
) -> None:
    _check_cancel(cancel_event)
    inputs: list[str] = [
        "-stream_loop", "-1", "-t", f"{total_dur:.3f}", "-i", str(bg_video),
        "-i", str(master_audio_wav),
    ]
    next_idx = 2
    sub_idx: int | None = None
    cta_idx: int | None = None
    mask_idx: int | None = None
    banner_idx: int | None = None

    if sub_reel_mp4 is not None and sub_reel_mp4.is_file():
        inputs += ["-i", str(sub_reel_mp4)]
        sub_idx = next_idx
        next_idx += 1
        if sub_mask_png is not None and sub_mask_png.is_file():
            inputs += ["-framerate", "24", "-loop", "1", "-t", f"{total_dur:.3f}", "-i", str(sub_mask_png)]
            mask_idx = next_idx
            next_idx += 1
    elif cta_overlay_mp4 is not None and cta_overlay_mp4.is_file():
        inputs += ["-i", str(cta_overlay_mp4)]
        cta_idx = next_idx
        next_idx += 1
        if sub_mask_png is not None and sub_mask_png.is_file():
            inputs += ["-framerate", "24", "-loop", "1", "-t", f"{total_dur:.3f}", "-i", str(sub_mask_png)]
            mask_idx = next_idx
            next_idx += 1

    if banner_asset is not None and banner_asset.is_file():
        if banner_asset.suffix.lower() == ".png":
            inputs += ["-framerate", "24", "-loop", "1", "-t", f"{total_dur:.3f}", "-i", str(banner_asset)]
        else:
            inputs += ["-stream_loop", "-1", "-t", f"{total_dur:.3f}", "-i", str(banner_asset)]
        banner_idx = next_idx
        next_idx += 1

    card_indices: list[tuple[int, SegmentItem]] = []
    for seg in segments:
        if not seg.card_png_path or not Path(seg.card_png_path).is_file():
            logger.warning("Skipping missing card PNG for segment %s: %s", seg.seg_id, seg.card_png_path)
            continue
        inputs += ["-i", str(seg.card_png_path)]
        card_indices.append((next_idx, seg))
        next_idx += 1

    chains: list[str] = [
        f"[0:v]fps=24,scale=trunc(iw*sar/2)*2:ih,setsar=1,"
        f"scale={CANVAS_W}:{CANVAS_H}:force_original_aspect_ratio=increase,"
        f"crop={CANVAS_W}:{CANVAS_H},setsar=1,format=yuv420p[bg]"
    ]
    curr_v = "bg"

    # Overlay secondary B-roll video OR delayed CTA-only showcase (with optional rounded-corner mask)
    sub_cx = CANVAS_W * (layout.sub_x_pct / 100.0)
    sub_cy = CANVAS_H * (layout.sub_y_pct / 100.0)
    if sub_idx is not None:
        if mask_idx is not None:
            chains.append(f"[{sub_idx}:v]format=rgba[sub_rgb]")
            chains.append(f"[{mask_idx}:v]format=gray[sub_msk]")
            chains.append("[sub_rgb][sub_msk]alphamerge=eof_action=repeat[sub_round]")
            chains.append(
                f"[{curr_v}][sub_round]overlay=x={sub_cx:.1f}-w/2:y={sub_cy:.1f}-h/2:eof_action=repeat[v_with_sub]"
            )
        else:
            chains.append(
                f"[{curr_v}][{sub_idx}:v]overlay=x={sub_cx:.1f}-w/2:y={sub_cy:.1f}-h/2:eof_action=repeat[v_with_sub]"
            )
        curr_v = "v_with_sub"
    elif cta_idx is not None:
        cta_s = max(0.0, float(cta_overlay_start_sec or 0.0))
        if mask_idx is not None:
            chains.append(f"[{cta_idx}:v]fps=24,format=rgba,setpts=PTS-STARTPTS[cta_rgb]")
            chains.append(f"[{mask_idx}:v]format=gray[sub_msk]")
            chains.append(f"[cta_rgb][sub_msk]alphamerge=shortest=1,setpts=PTS-STARTPTS+{cta_s:.3f}/TB[cta_round]")
            chains.append(
                f"[{curr_v}][cta_round]overlay=x={sub_cx:.1f}-w/2:y={sub_cy:.1f}-h/2:"
                f"eof_action=repeat:enable='gte(t,{cta_s:.3f})'[v_with_sub]"
            )
        else:
            chains.append(f"[{cta_idx}:v]fps=24,setpts=PTS-STARTPTS+{cta_s:.3f}/TB[cta_v]")
            chains.append(
                f"[{curr_v}][cta_v]overlay=x={sub_cx:.1f}-w/2:y={sub_cy:.1f}-h/2:"
                f"eof_action=repeat:enable='gte(t,{cta_s:.3f})'[v_with_sub]"
            )
        curr_v = "v_with_sub"

    # Overlay each Threads comment card on its exact half-open [start_sec, end_sec) window (inclusive on last)
    target_card_w = max(240, min(CANVAS_W - 24, int(round(880 * (layout.card_scale_pct / 100.0))) & ~1))
    card_cx = CANVAS_W * (layout.card_x_pct / 100.0)
    card_cy = CANVAS_H * (layout.card_y_pct / 100.0)
    has_sub_layer = sub_idx is not None or cta_idx is not None
    if has_sub_layer and card_cy < sub_cy:
        sub_box_h = max(64, int(round(CANVAS_H * layout.sub_h_pct / 100.0)) & ~1)
        sub_top = sub_cy - (sub_box_h / 2.0)
        max_card_bottom = max(240.0, sub_top - 16.0)
        card_y_expr = f"max(24,min({max_card_bottom:.1f}-overlay_h,{card_cy:.1f}-overlay_h/2))"
    else:
        card_y_expr = f"max(24,min(H-overlay_h-24,{card_cy:.1f}-overlay_h/2))"

    for c_i, (inp_i, seg) in enumerate(card_indices):
        scaled_lbl = f"card_s_{c_i}"
        out_lbl = f"v_step_{c_i}"
        chains.append(f"[{inp_i}:v]scale={target_card_w}:-2:flags=lanczos[{scaled_lbl}]")
        is_last = c_i == len(card_indices) - 1
        if is_last:
            enable_expr = f"gte(t,{seg.start_sec:.3f})*lte(t,{seg.end_sec:.3f})"
        else:
            enable_expr = f"gte(t,{seg.start_sec:.3f})*lt(t,{seg.end_sec:.3f})"
        chains.append(
            f"[{curr_v}][{scaled_lbl}]overlay="
            f"x={card_cx:.1f}-w/2:y='{card_y_expr}':"
            f"eof_action=repeat:enable='{enable_expr}'[{out_lbl}]"
        )
        curr_v = out_lbl

    # Overlay Safe-Zone Mê Sale Bottom CTA Banner (auto-hidden during first delay_s to dodge first-frame OCR)
    if banner_idx is not None:
        b_cx = CANVAS_W * (layout.mesale_banner_x_pct / 100.0)
        b_cy = CANVAS_H * (layout.mesale_banner_y_pct / 100.0)
        delay_s = max(0.0, min(float(layout.mesale_banner_delay_sec), max(0.0, total_dur - 1.5)))
        if delay_s > 0.05:
            slide_end = delay_s + 0.35
            y_expr = f"{b_cy:.1f}-h/2+if(lt(t,{slide_end:.3f}),26*pow(({slide_end:.3f}-t)/0.35,2),0)"
            chains.append(
                f"[{curr_v}][{banner_idx}:v]overlay="
                f"x={b_cx:.1f}-w/2:y='{y_expr}':"
                f"eof_action=repeat:enable='gte(t,{delay_s:.3f})'[v_with_banner]"
            )
        else:
            chains.append(
                f"[{curr_v}][{banner_idx}:v]overlay=x={b_cx:.1f}-w/2:y={b_cy:.1f}-h/2:eof_action=repeat[v_with_banner]"
            )
        curr_v = "v_with_banner"

    chains.append(f"[{curr_v}]format=yuv420p[vfinal]")

    use_gpu = prefer_nvenc and nvenc_available()
    gpu_codec = ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "21", "-b:v", "0"]
    cpu_codec = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21"]

    with _filter_script_file(final_mp4.parent, ";".join(chains)) as fc_path:
        def _build_cmd(vcodec_args: list[str]) -> list[str]:
            return [
                "ffmpeg", "-y",
                *inputs,
                "-filter_complex_script", str(fc_path),
                "-map", "[vfinal]",
                "-map", "1:a",
                *vcodec_args,
                "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart",
                "-t", f"{total_dur:.3f}",
                str(final_mp4),
            ]

        res = run_subprocess_safe(
            _build_cmd(gpu_codec if use_gpu else cpu_codec),
            capture_output=True,
            text=True,
            timeout=600,
            cancel_event=cancel_event,
        )
        _check_cancel(cancel_event)

        if use_gpu and (res.returncode != 0 or not final_mp4.is_file()):
            logger.warning(
                "h264_nvenc render failed (rc=%s), retrying once with libx264 CPU fallback: %s",
                res.returncode,
                (res.stderr or "")[-250:],
            )
            res = run_subprocess_safe(
                _build_cmd(cpu_codec),
                capture_output=True,
                text=True,
                timeout=600,
                cancel_event=cancel_event,
            )
            _check_cancel(cancel_event)

    if res.returncode != 0 or not final_mp4.is_file():
        raise RuntimeError(f"FFmpeg final render failed: {(res.stderr or '')[-450:]}")
