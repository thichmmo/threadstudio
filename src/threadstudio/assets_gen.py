"""Procedural sample media generator (3D perspective grid tunnel, sample B-rolls, BGM, SFX).

Creates ready-to-render 1080x1920 sample assets matching Video 1's 3D black-and-white grid
background so the studio works out of the box before custom folders are configured.
"""
from __future__ import annotations

from collections.abc import Iterable
import logging
import math
import os
from pathlib import Path
import subprocess
import uuid
import wave

import numpy as np
from PIL import Image, ImageDraw

from .core.platform_utils import (
    app_root,
    asset_path,
    bundle_root,
    is_dir_writable,
    is_frozen_exe,
    resolve_binary,
    subprocess_no_window_kwargs,
    with_win_retry,
    writable_data_root,
)

logger = logging.getLogger("threadstudio")

_VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".avi")
_AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".ogg", ".flac")
_MIN_ASSET_BYTES = 1024


def _has_valid_media(folder: Path, exts: tuple[str, ...], min_bytes: int = _MIN_ASSET_BYTES) -> bool:
    if not folder.is_dir():
        return False
    try:
        for item in folder.iterdir():
            try:
                if item.is_file() and item.suffix.lower() in exts and item.stat().st_size > min_bytes:
                    return True
            except OSError:
                continue
    except OSError:
        return False
    return False


def _is_under_path(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _resolve_writable_sample_root(root: Path | None) -> Path:
    if root is not None:
        return Path(root)

    candidate = asset_path("sample_media")
    # If pre-bundled sample_media already has all 4 valid folders, return as-is (even if read-only/_MEIPASS)
    if (
        _has_valid_media(candidate / "bg_grid", _VIDEO_EXTS)
        and _has_valid_media(candidate / "sub_videos", _VIDEO_EXTS)
        and _has_valid_media(candidate / "bgm", _AUDIO_EXTS)
        and _has_valid_media(candidate / "sfx", _AUDIO_EXTS)
    ):
        return candidate

    # Never attempt to write into PyInstaller's _MEIPASS bundle or a read-only install directory
    in_meipass = is_frozen_exe() and bundle_root() != app_root() and _is_under_path(candidate, bundle_root())
    if not in_meipass and is_dir_writable(candidate):
        return candidate

    return writable_data_root() / "assets" / "sample_media"


def ensure_sample_assets(root: Path | None = None) -> Path:
    """Ensure sample background grid video, sub-videos, BGM, and SFX exist."""
    media_root = _resolve_writable_sample_root(root)
    bg_dir = media_root / "bg_grid"
    sub_dir = media_root / "sub_videos"
    bgm_dir = media_root / "bgm"
    sfx_dir = media_root / "sfx"

    # Skip writes entirely if all sample folders already contain valid non-empty media
    need_bg = not _has_valid_media(bg_dir, _VIDEO_EXTS)
    need_sub = not _has_valid_media(sub_dir, _VIDEO_EXTS)
    need_bgm = not _has_valid_media(bgm_dir, _AUDIO_EXTS)
    need_sfx = not _has_valid_media(sfx_dir, _AUDIO_EXTS)
    if not (need_bg or need_sub or need_bgm or need_sfx):
        return media_root

    if not is_dir_writable(media_root):
        logger.warning("Thư mục sample_media không có quyền ghi (%s), bỏ qua tạo tệp mẫu.", media_root)
        return media_root

    try:
        for d in (bg_dir, sub_dir, bgm_dir, sfx_dir):
            with_win_retry(lambda p=d: p.mkdir(parents=True, exist_ok=True))
    except OSError as exc:
        logger.warning("Không thể tạo thư mục sample_media (%s): %s", media_root, exc)
        return media_root

    if need_bgm:
        _generate_warm_bgm_wav(bgm_dir / "lofi_story_warm.wav", duration_sec=16.0)

    if need_sfx:
        _generate_pop_sfx_wav(sfx_dir / "card_pop.wav")

    if need_bg:
        _generate_3d_grid_tunnel_mp4(bg_dir / "grid_tunnel_3d.mp4", width=720, height=1280, fps=24, seconds=4)

    if need_sub:
        _generate_broll_wave_mp4(sub_dir / "broll_neon_wave.mp4", width=640, height=360, fps=24, seconds=4)
        _generate_broll_starfield_mp4(sub_dir / "broll_starfield.mp4", width=640, height=360, fps=24, seconds=4)

    return media_root


def _encode_rawvideo_mp4(
    out_path: Path,
    *,
    width: int,
    height: int,
    fps: int,
    crf: int,
    frames: Iterable[bytes],
    timeout: float = 30.0,
) -> None:
    """Stream raw RGB24 frames into FFmpeg via a sibling temp file and atomically replace `out_path`."""
    ffmpeg_bin = resolve_binary("ffmpeg")
    with_win_retry(lambda: out_path.parent.mkdir(parents=True, exist_ok=True))
    tmp_path = out_path.with_name(f".{out_path.stem}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp{out_path.suffix}")
    cmd = [
        ffmpeg_bin, "-y",
        "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{width}x{height}", "-r", str(fps),
        "-i", "-",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", str(crf),
        str(tmp_path),
    ]
    proc: subprocess.Popen[bytes] | None = None
    succeeded = False
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            **subprocess_no_window_kwargs(),
        )
        if proc.stdin is None:
            raise RuntimeError("FFmpeg stdin pipe unavailable")

        for frame_bytes in frames:
            proc.stdin.write(frame_bytes)
        proc.stdin.close()
        proc.stdin = None

        rc = proc.wait(timeout=timeout)
        stderr_bytes = b""
        if proc.stderr is not None:
            try:
                stderr_bytes = proc.stderr.read() or b""
            except Exception:
                pass
        if rc != 0:
            err_msg = stderr_bytes.decode("utf-8", errors="ignore").strip()[-300:]
            raise RuntimeError(f"FFmpeg sample encode failed (exit {rc}): {err_msg}")
        if not tmp_path.is_file() or tmp_path.stat().st_size <= _MIN_ASSET_BYTES:
            raise RuntimeError(f"FFmpeg produced an empty or invalid sample file: {out_path.name}")

        with_win_retry(lambda: os.replace(tmp_path, out_path))
        succeeded = True
    finally:
        if proc is not None:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=3)
                    except Exception:
                        pass
            if proc.stderr is not None:
                try:
                    proc.stderr.close()
                except Exception:
                    pass
        if not succeeded:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass


def _project_point(x: float, y: float, z: float, w: int, h: int, fov: float) -> tuple[float, float] | None:
    if z <= 0.15:
        return None
    px = w * 0.5 + (x / z) * fov
    py = h * 0.5 + (y / z) * fov
    return (px, py)


def _generate_3d_grid_tunnel_mp4(out_path: Path, width: int = 720, height: int = 1280, fps: int = 24, seconds: int = 4) -> None:
    """Render the exact curved 3D white-node wireframe floor & ceiling tunnel from Video 1."""
    total_frames = fps * seconds
    fov = width * 0.78
    x_cols = np.linspace(-4.2, 4.2, 13)
    z_steps = 22
    z_spacing = 0.55

    def _frame_iter() -> Iterable[bytes]:
        for frame_idx in range(total_frames):
            phase = (frame_idx / total_frames) * z_spacing
            sway = math.sin(2.0 * math.pi * frame_idx / total_frames) * 0.12
            img = Image.new("RGB", (width, height), (0, 0, 0))
            draw = ImageDraw.Draw(img)

            for plane_sign in (-1.0, 1.0):  # Ceiling (-1) and Floor (+1)
                grid_pts: list[list[tuple[float, float] | None]] = []
                for zi in range(z_steps):
                    z = 0.7 + zi * z_spacing - phase
                    row_pts: list[tuple[float, float] | None] = []
                    for x in x_cols:
                        # Subtle saddle curvature like Video 1's spider-grid
                        curve = 0.14 * (x * x) * (-plane_sign)
                        y = plane_sign * (1.85 + curve)
                        pt = _project_point(x + sway, y, z, width, height, fov)
                        row_pts.append(pt)
                    grid_pts.append(row_pts)

                # Draw depth and transverse lines with distance-based brightness
                for zi in range(z_steps):
                    z_val = 0.7 + zi * z_spacing - phase
                    shade = int(max(35, min(235, 255 * (1.0 - z_val / 13.5))))
                    color = (shade, shade, shade)
                    row = grid_pts[zi]
                    for xi in range(len(x_cols) - 1):
                        p1, p2 = row[xi], row[xi + 1]
                        if p1 and p2:
                            draw.line([p1, p2], fill=color, width=2)
                    if zi + 1 < z_steps:
                        next_row = grid_pts[zi + 1]
                        for xi in range(len(x_cols)):
                            p1, p2 = row[xi], next_row[xi]
                            if p1 and p2:
                                draw.line([p1, p2], fill=color, width=2)

                    # Crisp white intersection dots (signature look of Video 1)
                    dot_r = max(1.5, 4.2 - z_val * 0.25)
                    if shade > 65:
                        for p in row:
                            if p and -20 <= p[0] <= width + 20 and -20 <= p[1] <= height + 20:
                                draw.ellipse(
                                    (p[0] - dot_r, p[1] - dot_r, p[0] + dot_r, p[1] + dot_r),
                                    fill=(min(255, shade + 30),) * 3,
                                )

            yield img.tobytes()

    _encode_rawvideo_mp4(
        out_path,
        width=width,
        height=height,
        fps=fps,
        crf=21,
        frames=_frame_iter(),
        timeout=30.0,
    )


def _generate_broll_wave_mp4(out_path: Path, width: int = 640, height: int = 360, fps: int = 24, seconds: int = 4) -> None:
    total_frames = fps * seconds
    xs = np.linspace(0, 4 * math.pi, 160)

    def _frame_iter() -> Iterable[bytes]:
        for f in range(total_frames):
            t = 2 * math.pi * f / total_frames
            img = Image.new("RGB", (width, height), (14, 20, 34))
            draw = ImageDraw.Draw(img)
            for layer, col in enumerate([(56, 189, 248), (99, 102, 241), (244, 114, 182)]):
                pts = []
                for x_val in xs:
                    px = (x_val / (4 * math.pi)) * width
                    py = height * (0.38 + layer * 0.14) + math.sin(x_val + t + layer) * 32
                    pts.append((px, py))
                draw.line(pts, fill=col, width=4)
            yield img.tobytes()

    _encode_rawvideo_mp4(
        out_path,
        width=width,
        height=height,
        fps=fps,
        crf=22,
        frames=_frame_iter(),
        timeout=20.0,
    )


def _generate_broll_starfield_mp4(out_path: Path, width: int = 640, height: int = 360, fps: int = 24, seconds: int = 4) -> None:
    rng = np.random.default_rng(42)
    stars = rng.uniform(-1.0, 1.0, size=(140, 3))
    stars[:, 2] = rng.uniform(0.1, 1.0, size=140)
    total_frames = fps * seconds

    def _frame_iter() -> Iterable[bytes]:
        for f in range(total_frames):
            img = Image.new("RGB", (width, height), (10, 12, 22))
            draw = ImageDraw.Draw(img)
            dz = f / total_frames
            for sx, sy, sz in stars:
                z = (sz - dz) % 1.0
                if z < 0.06:
                    continue
                px = width * 0.5 + (sx / z) * (width * 0.28)
                py = height * 0.5 + (sy / z) * (height * 0.28)
                if 0 <= px < width and 0 <= py < height:
                    r = max(1.2, (1.0 - z) * 3.8)
                    b = int(120 + (1.0 - z) * 135)
                    draw.ellipse((px - r, py - r, px + r, py + r), fill=(b, b, 255))
            yield img.tobytes()

    _encode_rawvideo_mp4(
        out_path,
        width=width,
        height=height,
        fps=fps,
        crf=22,
        frames=_frame_iter(),
        timeout=20.0,
    )


def _write_wav_atomic(out_path: Path, pcm_bytes: bytes, sr: int) -> None:
    with_win_retry(lambda: out_path.parent.mkdir(parents=True, exist_ok=True))
    tmp_path = out_path.with_name(f".{out_path.stem}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp{out_path.suffix}")
    try:
        with wave.open(str(tmp_path), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm_bytes)
        with_win_retry(lambda: os.replace(tmp_path, out_path))
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _generate_warm_bgm_wav(out_path: Path, duration_sec: float = 16.0, sr: int = 44100) -> None:
    """Synthesize a gentle, copyright-free warm electric-piano chord progression loop."""
    n = int(duration_sec * sr)
    chords = [
        (261.63, 329.63, 392.00, 493.88),  # Cmaj7
        (220.00, 261.63, 329.63, 392.00),  # Am7
        (174.61, 220.00, 261.63, 349.23),  # Fmaj7
        (196.00, 246.94, 293.66, 392.00),  # G6
    ]
    audio = np.zeros(n, dtype=np.float64)
    seg_len = n // len(chords)
    for idx, freqs in enumerate(chords):
        s0, s1 = idx * seg_len, (idx + 1) * seg_len
        local_t = np.linspace(0, duration_sec / len(chords), s1 - s0, endpoint=False)
        env = np.minimum(1.0, local_t / 0.12) * np.exp(-local_t * 0.55)
        chord_sig = sum(np.sin(2 * np.pi * f * local_t) + 0.25 * np.sin(4 * np.pi * f * local_t) for f in freqs)
        audio[s0:s1] = chord_sig * env * 0.12

    pcm = np.clip(audio * 32767, -32768, 32767).astype(np.int16)
    stereo = np.column_stack([pcm, pcm]).ravel()
    _write_wav_atomic(out_path, stereo.tobytes(), sr)


def _generate_pop_sfx_wav(out_path: Path, sr: int = 44100) -> None:
    """Crisp soft UI pop transition sound."""
    dur = 0.16
    t = np.linspace(0, dur, int(sr * dur), endpoint=False)
    freq = np.linspace(520.0, 220.0, t.size)
    phase = 2 * np.pi * np.cumsum(freq) / sr
    sig = np.sin(phase) * np.exp(-t * 26.0) * 0.45
    pcm = np.clip(sig * 32767, -32768, 32767).astype(np.int16)
    stereo = np.column_stack([pcm, pcm]).ravel()
    _write_wav_atomic(out_path, stereo.tobytes(), sr)
