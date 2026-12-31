"""Multi-source royalty-free media pack & B-roll downloader for Threads Studio Pro.

Supports:
1. Zero-key instant pack (Mixkit 9:16 backgrounds, satisfying/lifestyle B-roll, BGM, SFX + Tenor viral reaction memes)
2. Optional Pexels Video API (`--pexels-key` or `PEXELS_API_KEY`) for unlimited HD vertical clips
3. Optional Pixabay Video API (`--pixabay-key` or `PIXABAY_API_KEY`) for unlimited satisfying/ASMR clips

Usage:
    # Download expanded zero-key Mega Pack (20+ 9:16 backgrounds & 25+ B-rolls)
    python scripts/download_media_pack.py --pack mega

    # Search & download custom vertical videos from Pexels API
    PEXELS_API_KEY=xxx python scripts/download_media_pack.py --query "coffee aesthetic,night city drive,unboxing" --limit 8
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "assets" / "sample_media"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _validate_http_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Blocked non-HTTP(S) URL: {url!r}")
    return url


def _redact_secrets(text: str) -> str:
    return re.sub(r"(?i)([?&]key=)[^&\s\"']+", r"\1***", text)


def _resolve_ffmpeg() -> str:
    for candidate in (ROOT / "bin" / "ffmpeg.exe", ROOT / "bin" / "ffmpeg"):
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("ffmpeg")
    if found:
        return found
    raise FileNotFoundError(
        f"FFmpeg not found in {ROOT / 'bin'} or system PATH. "
        "Please install FFmpeg or run 1_Cai_Dat_Windows.bat."
    )


def _fetch_html(url: str, headers: dict[str, str] | None = None) -> str:
    _validate_http_url(url)
    hdrs = {"User-Agent": UA}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def _fetch_json(url: str, headers: dict[str, str] | None = None) -> dict:
    raw = _fetch_html(url, headers=headers)
    return json.loads(raw)


def _download_file(url: str, dest: Path, referer: str = "https://mixkit.co/") -> bool:
    if dest.exists() and dest.stat().st_size > 4096:
        return True
    try:
        _validate_http_url(url)
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": referer})
        with urllib.request.urlopen(req, timeout=35) as resp:
            data = resp.read()
        if len(data) < 4096:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return True
    except Exception as exc:
        print(
            f"[Download] Failed {_redact_secrets(url)}: {_redact_secrets(str(exc))}",
            file=sys.stderr,
        )
        return False


def _transcode_bg_9x16(raw_path: Path, dest: Path, max_sec: int = 12) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg_bin = _resolve_ffmpeg()
    res = subprocess.run(
        [
            ffmpeg_bin, "-y", "-i", str(raw_path),
            "-vf", "fps=24,scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1,format=yuv420p",
            "-an", "-t", str(max_sec), "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
            str(dest),
        ],
        capture_output=True,
        timeout=90,
    )
    return res.returncode == 0 and dest.exists() and dest.stat().st_size > 20_000


def _transcode_sub_clip(raw_path: Path, dest: Path, loop_small: bool = False, max_sec: float = 6.0) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg_bin = _resolve_ffmpeg()
    loop_args = ["-stream_loop", "3"] if loop_small else []
    res = subprocess.run(
        [
            ffmpeg_bin, "-y", *loop_args, "-i", str(raw_path),
            "-t", f"{max_sec:.1f}",
            "-vf", "fps=24,scale='min(720,trunc(iw/2)*2)':-2,setsar=1,format=yuv420p",
            "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
            str(dest),
        ],
        capture_output=True,
        timeout=90,
    )
    return res.returncode == 0 and dest.exists() and dest.stat().st_size > 10_000


STARTER_BG_MIXKIT = [
    ("tunnel", "bg_cyber_tunnel", 2),
    ("abstract", "bg_dark_abstract", 2),
    ("rain", "bg_night_rain", 1),
]

MEGA_BG_MIXKIT = [
    *STARTER_BG_MIXKIT,
    ("neon", "bg_neon_city", 3),
    ("lights", "bg_bokeh_lights", 3),
    ("galaxy", "bg_space_galaxy", 2),
    ("stars", "bg_night_stars", 2),
    ("ocean", "bg_calm_ocean", 2),
    ("party", "bg_colorful_glow", 2),
    ("car", "bg_night_drive", 2),
]

STARTER_MEMES = [
    ("huh-cat-meme", "meme_huh_cat"),
    ("cat-vibing-headbang", "meme_cat_vibing"),
    ("shocked-black-guy-meme", "meme_shocked_guy"),
    ("crying-cat-thumbs-up", "meme_crying_cat"),
    ("happy-happy-happy-cat", "meme_happy_cat"),
    ("side-eye-dog-meme", "meme_side_eye_dog"),
    ("anime-funny-reaction", "meme_anime_reaction"),
    ("minecraft-parkour-gameplay", "gameplay_parkour"),
]

MEGA_MEMES = [
    *STARTER_MEMES,
    ("typing-cat-fast", "meme_typing_cat"),
    ("pedro-raccoon-dancing", "meme_pedro_raccoon"),
    ("doge-bonk-funny", "meme_doge_reaction"),
    ("elmo-fire-meme", "meme_elmo_chaos"),
    ("calculating-math-lady", "meme_math_thinking"),
    ("take-my-money-funny", "meme_take_money"),
    ("subway-surfers-gameplay", "gameplay_subway_run"),
    ("satisfying-slime-cutting", "satisfying_slime"),
    ("kinetic-sand-cutting", "satisfying_sand"),
    ("soap-cutting-asmr", "satisfying_soap"),
]

MEGA_SUB_MIXKIT = [
    ("food", "broll_yummy_food", 3),
    ("cat", "broll_cute_cat", 3),
    ("dog", "broll_funny_dog", 3),
    ("cooking", "broll_cozy_cooking", 3),
    ("party", "broll_happy_vibe", 2),
]


def download_starter_media_pack(media_root: Path | None = None, *, mega: bool = False) -> dict[str, int]:
    """Download curated SFX, BGM, viral Meme/Satisfying B-rolls, and 9:16 vertical backgrounds."""
    target = media_root or BASE
    counts = {"sfx": 0, "bgm": 0, "sub_videos": 0, "bg_grid": 0}

    # 1. Mixkit Pop & Whoosh SFX
    for cat, prefix in (("pop", "sfx_pop"), ("whoosh", "sfx_whoosh"), ("click", "sfx_click")):
        try:
            html = _fetch_html(f"https://mixkit.co/free-sound-effects/{cat}/")
            urls = list(dict.fromkeys(re.findall(r"https://assets\.mixkit\.co/[^\"'\s>]*\.(?:mp3|wav)", html)))
            for idx, u in enumerate(urls[:2], start=1):
                ext = Path(u.split("?")[0]).suffix or ".mp3"
                if _download_file(u, target / "sfx" / f"{prefix}_{idx:02d}{ext}"):
                    counts["sfx"] += 1
        except Exception as exc:
            print(f"[Mixkit SFX] Skip '{cat}': {exc}", file=sys.stderr)

    # 2. Viral Meme SFX
    for q, name in (
        ("vine boom", "meme_vine_boom"),
        ("bruh", "meme_bruh"),
        ("anime wow", "meme_anime_wow"),
        ("rizz sound effect", "meme_rizz"),
        ("mouse click", "ui_click"),
    ):
        try:
            html = _fetch_html(f"https://www.myinstants.com/en/search/?name={urllib.parse.quote(q)}")
            m = re.search(r"play\('(/media/sounds/[^']+\.mp3)'", html)
            if m and _download_file("https://www.myinstants.com" + m.group(1), target / "sfx" / f"{name}.mp3"):
                counts["sfx"] += 1
        except Exception as exc:
            print(f"[MyInstants] Skip '{q}': {exc}", file=sys.stderr)

    # 3. Royalty-free BGM (Lofi / Night Storytelling / Upbeat / Acoustic)
    bgm_specs = [
        ("chill", "bgm_chill_lofi", 4 if mega else 3),
        ("ambient", "bgm_story_night", 3 if mega else 2),
        ("hip-hop", "bgm_upbeat_funny", 3 if mega else 2),
    ]
    for genre, prefix, lim in bgm_specs:
        try:
            html = _fetch_html(f"https://mixkit.co/free-stock-music/{genre}/")
            urls = list(dict.fromkeys(re.findall(r"https://assets\.mixkit\.co/[^\"'\s>]*\.mp3", html)))
            for idx, u in enumerate(urls[:lim], start=1):
                if _download_file(u, target / "bgm" / f"{prefix}_{idx:02d}.mp3"):
                    counts["bgm"] += 1
        except Exception as exc:
            print(f"[Mixkit BGM] Skip '{genre}': {exc}", file=sys.stderr)

    # 4. Parallel worker tasks for video assets (9:16 Backgrounds + Meme/Lifestyle Sub-Videos)
    bg_specs = MEGA_BG_MIXKIT if mega else STARTER_BG_MIXKIT
    meme_specs = MEGA_MEMES if mega else STARTER_MEMES
    sub_mixkit_specs = MEGA_SUB_MIXKIT if mega else []

    def _job_mixkit_bg(slug: str, prefix: str, lim: int) -> int:
        done = 0
        try:
            html = _fetch_html(f"https://mixkit.co/free-stock-video/{slug}/")
            urls = list(
                dict.fromkeys(re.findall(r"https://assets\.mixkit\.co/videos/\d+/\d+-(?:720|large)\.mp4", html))
            )
            for idx, u in enumerate(urls[:lim], start=1):
                dest = target / "bg_grid" / f"{prefix}_{idx:02d}.mp4"
                if dest.exists() and dest.stat().st_size > 50_000:
                    done += 1
                    continue
                raw_tmp = target / "bg_grid" / f"_{prefix}_{idx:02d}_raw.mp4"
                try:
                    if _download_file(u, raw_tmp) and _transcode_bg_9x16(raw_tmp, dest, max_sec=12):
                        done += 1
                finally:
                    raw_tmp.unlink(missing_ok=True)
        except Exception as exc:
            print(f"[Mixkit BG] Skip '{slug}': {exc}", file=sys.stderr)
        return done

    def _job_mixkit_sub(slug: str, prefix: str, lim: int) -> int:
        done = 0
        try:
            html = _fetch_html(f"https://mixkit.co/free-stock-video/{slug}/")
            urls = list(
                dict.fromkeys(re.findall(r"https://assets\.mixkit\.co/videos/\d+/\d+-(?:720|large)\.mp4", html))
            )
            for idx, u in enumerate(urls[:lim], start=1):
                dest = target / "sub_videos" / f"{prefix}_{idx:02d}.mp4"
                if dest.exists() and dest.stat().st_size > 25_000:
                    done += 1
                    continue
                raw_tmp = target / "sub_videos" / f"_{prefix}_{idx:02d}_raw.mp4"
                try:
                    if _download_file(u, raw_tmp) and _transcode_sub_clip(raw_tmp, dest, loop_small=False, max_sec=6.5):
                        done += 1
                finally:
                    raw_tmp.unlink(missing_ok=True)
        except Exception as exc:
            print(f"[Mixkit Sub] Skip '{slug}': {exc}", file=sys.stderr)
        return done

    def _job_tenor_meme(q: str, name: str) -> int:
        dest = target / "sub_videos" / f"{name}.mp4"
        if dest.exists() and dest.stat().st_size > 10_000:
            return 1
        try:
            html = _fetch_html(f"https://tenor.com/search/{q}-gifs")
            mp4s = list(dict.fromkeys(re.findall(r"https://(?:media\d*|c)\.tenor\.com/[^\"'\s>]+?\.mp4", html)))
            if mp4s:
                tmp_mp4 = target / "sub_videos" / f"_{name}_raw.mp4"
                try:
                    if _download_file(mp4s[0], tmp_mp4, referer="https://tenor.com/"):
                        if _transcode_sub_clip(tmp_mp4, dest, loop_small=True, max_sec=5.5):
                            return 1
                finally:
                    tmp_mp4.unlink(missing_ok=True)
        except Exception as exc:
            print(f"[Tenor] Skip '{q}': {exc}", file=sys.stderr)
        return 0

    with ThreadPoolExecutor(max_workers=6) as pool:
        bg_futs = [pool.submit(_job_mixkit_bg, s, p, l) for s, p, l in bg_specs]
        sub_futs = [pool.submit(_job_mixkit_sub, s, p, l) for s, p, l in sub_mixkit_specs]
        meme_futs = [pool.submit(_job_tenor_meme, q, n) for q, n in meme_specs]

        for f in as_completed(bg_futs):
            counts["bg_grid"] += f.result()
        for f in as_completed(sub_futs):
            counts["sub_videos"] += f.result()
        for f in as_completed(meme_futs):
            counts["sub_videos"] += f.result()

    return counts


def download_from_pexels(
    api_key: str,
    queries: list[str],
    *,
    target_dir: Path,
    as_background_9x16: bool = True,
    per_query: int = 5,
) -> int:
    """Download vertical HD royalty-free clips via Pexels Free API (https://www.pexels.com/api/)."""
    saved = 0
    for q in queries:
        slug = re.sub(r"[^a-z0-9]+", "_", q.lower()).strip("_") or "pexels"
        url = (
            "https://api.pexels.com/videos/search?"
            + urllib.parse.urlencode({"query": q, "orientation": "portrait", "per_page": per_query})
        )
        try:
            payload = _fetch_json(url, headers={"Authorization": api_key})
        except Exception as exc:
            print(f"[Pexels] Skip '{q}': {_redact_secrets(str(exc))}", file=sys.stderr)
            continue

        for idx, vid in enumerate(payload.get("videos", []), start=1):
            files = sorted(
                [f for f in vid.get("video_files", []) if f.get("file_type") == "video/mp4" and f.get("link")],
                key=lambda x: abs(int(x.get("height") or 0) - 1280),
            )
            if not files:
                continue
            dest = target_dir / f"pexels_{slug}_{vid.get('id', idx)}.mp4"
            if dest.exists() and dest.stat().st_size > 40_000:
                saved += 1
                continue
            raw_tmp = target_dir / f"_tmp_pexels_{vid.get('id', idx)}.mp4"
            try:
                if _download_file(files[0]["link"], raw_tmp, referer="https://www.pexels.com/"):
                    ok = (
                        _transcode_bg_9x16(raw_tmp, dest, max_sec=14)
                        if as_background_9x16
                        else _transcode_sub_clip(raw_tmp, dest, loop_small=False, max_sec=6.5)
                    )
                    if ok:
                        saved += 1
            finally:
                raw_tmp.unlink(missing_ok=True)
    return saved


def download_from_pixabay(
    api_key: str,
    queries: list[str],
    *,
    target_dir: Path,
    as_background_9x16: bool = False,
    per_query: int = 5,
) -> int:
    """Download royalty-free clips via Pixabay Free Video API (https://pixabay.com/api/docs/)."""
    saved = 0
    for q in queries:
        slug = re.sub(r"[^a-z0-9]+", "_", q.lower()).strip("_") or "pixabay"
        url = "https://pixabay.com/api/videos/?" + urllib.parse.urlencode(
            {"key": api_key, "q": q, "per_page": max(3, per_query), "safesearch": "true"}
        )
        try:
            payload = _fetch_json(url)
        except Exception as exc:
            print(f"[Pixabay] Skip '{q}': {_redact_secrets(str(exc))}", file=sys.stderr)
            continue

        for idx, hit in enumerate(payload.get("hits", [])[:per_query], start=1):
            vids = hit.get("videos") or {}
            medium = (vids.get("medium") or vids.get("small") or {}).get("url")
            if not medium:
                continue
            dest = target_dir / f"pixabay_{slug}_{hit.get('id', idx)}.mp4"
            if dest.exists() and dest.stat().st_size > 40_000:
                saved += 1
                continue
            raw_tmp = target_dir / f"_tmp_pixabay_{hit.get('id', idx)}.mp4"
            try:
                if _download_file(medium, raw_tmp, referer="https://pixabay.com/"):
                    ok = (
                        _transcode_bg_9x16(raw_tmp, dest, max_sec=14)
                        if as_background_9x16
                        else _transcode_sub_clip(raw_tmp, dest, loop_small=False, max_sec=6.5)
                    )
                    if ok:
                        saved += 1
            finally:
                raw_tmp.unlink(missing_ok=True)
    return saved


def main() -> None:
    parser = argparse.ArgumentParser(description="Threads Studio Pro — Multi-Source Video Pack Downloader")
    parser.add_argument("--pack", choices=["starter", "mega", "none"], default="mega", help="Built-in zero-key pack")
    parser.add_argument("--pexels-key", default=os.environ.get("PEXELS_API_KEY", ""), help="Free Pexels API key")
    parser.add_argument("--pixabay-key", default=os.environ.get("PIXABAY_API_KEY", ""), help="Free Pixabay API key")
    parser.add_argument(
        "--query",
        default="night city aesthetic,coffee shop rain,satisfying aesthetic,cozy desk",
        help="Comma-separated search keywords for Pexels/Pixabay",
    )
    parser.add_argument("--role", choices=["bg", "sub"], default="bg", help="Save API clips into bg_grid or sub_videos")
    parser.add_argument("--limit", type=int, default=5, help="Clips per query for Pexels/Pixabay")
    args = parser.parse_args()

    if args.pack != "none":
        print(f"Downloading built-in '{args.pack}' zero-key media pack into {BASE} ...")
        summary = download_starter_media_pack(BASE, mega=(args.pack == "mega"))
        print("Built-in pack summary:", summary)

    queries = [q.strip() for q in args.query.split(",") if q.strip()]
    out_folder = BASE / ("bg_grid" if args.role == "bg" else "sub_videos")

    if args.pexels_key:
        n = download_from_pexels(
            args.pexels_key,
            queries,
            target_dir=out_folder,
            as_background_9x16=(args.role == "bg"),
            per_query=args.limit,
        )
        print(f"[Pexels] Saved {n} clips -> {out_folder}")

    if args.pixabay_key:
        n = download_from_pixabay(
            args.pixabay_key,
            queries,
            target_dir=out_folder,
            as_background_9x16=(args.role == "bg"),
            per_query=args.limit,
        )
        print(f"[Pixabay] Saved {n} clips -> {out_folder}")


if __name__ == "__main__":
    main()
