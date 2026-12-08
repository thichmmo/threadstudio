"""Playwright-powered Threads post & comment scraper with GraphQL/SSR extraction and spam filtering."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any
import urllib.request

from ..core.models import CommentMode, SegmentItem

_SPAM_PATTERNS = re.compile(
    r"(shopee\.vn|shope\.ee|s\.shopee|lazada\.vn|tiktok\.com/@|bio\s+link|link\s+mua|giỏ\s+hàng|aff|pass\s+đồ)",
    re.IGNORECASE,
)


def is_spam_comment(text: str) -> bool:
    t = text.strip()
    if not t:
        return True
    if _SPAM_PATTERNS.search(t):
        return True
    # Pure punctuation, single dot, or "chấm / hóng" noise
    alnum = re.sub(r"[^\wà-ỹÀ-Ỹ]", "", t)
    if len(alnum) < 3 or alnum.lower() in {"cham", "chấm", "hong", "hóng", "up"}:
        return True
    return False


def open_threads_login_session(profile_dir: Path) -> None:
    """Launch a visible Chromium window with persistent profile so user can log into Threads."""
    from playwright.sync_api import sync_playwright

    profile_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=False,
            viewport={"width": 1100, "height": 820},
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.threads.com/login", wait_until="domcontentloaded")
        # Wait until the user closes the browser window after signing in
        try:
            page.wait_for_event("close", timeout=600_000)
        except Exception:
            pass
        finally:
            try:
                ctx.close()
            except Exception:
                pass


def estimate_segment_seconds(text: str, voice_speed: float = 1.12, pause_sec: float = 0.30) -> float:
    """Estimate spoken duration in seconds for a Vietnamese comment (calibrated to CapCut/Edge TTS)."""
    words = re.findall(r"[a-zA-Z0-9à-ỹÀ-ỸđĐ]+", text)
    if not words:
        return 1.2
    # Calibrated empirical rate: ~4.75 Vietnamese words/sec at 1.0x speed
    rate = 4.75 * max(0.75, min(1.8, voice_speed))
    return max(1.5, (len(words) / rate) + pause_sec)


def scrape_threads_url(
    url: str,
    *,
    profile_dir: Path,
    media_cache_dir: Path,
    comment_mode: str = CommentMode.TOP_LIKES_WITH_AUTHOR.value,
    max_comments: int = 14,
    target_duration_sec: int = 62,
    voice_speed: float = 1.12,
    cta_reserve_sec: float = 8.2,
) -> tuple[str, list[SegmentItem]]:
    """Scrape a Threads post URL and return (title_slug, ordered SegmentItems)."""
    from playwright.sync_api import sync_playwright

    media_cache_dir.mkdir(parents=True, exist_ok=True)
    captured_payloads: list[Any] = []

    with sync_playwright() as p:
        use_persistent = (profile_dir / "Default").exists() or any(profile_dir.glob("*Cookie*"))
        if use_persistent:
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                headless=True,
                viewport={"width": 1280, "height": 1600},
                args=["--disable-blink-features=AutomationControlled"],
            )
        else:
            browser = p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
            ctx = browser.new_context(
                viewport={"width": 1280, "height": 1600},
                locale="vi-VN",
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
            )

        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        def _on_response(resp) -> None:
            if "graphql" in resp.url or "api/v1" in resp.url:
                try:
                    data = resp.json()
                    captured_payloads.append(data)
                except Exception:
                    pass

        page.on("response", _on_response)
        page.goto(url.strip(), wait_until="domcontentloaded", timeout=45_000)
        page.wait_for_timeout(2500)

        # Scroll deeper (7 rounds for 60s+ videos) so short-reply posts still have plenty of comments
        scroll_rounds = 7 if (target_duration_sec >= 50 or max_comments >= 10) else 4
        for _ in range(scroll_rounds):
            page.mouse.wheel(0, 2000)
            page.wait_for_timeout(850)

        # Extract embedded Relay/SJS JSON scripts from HTML
        scripts_json = page.evaluate(
            """() => Array.from(document.querySelectorAll('script[type="application/json"]'))
                        .map(s => s.textContent).filter(Boolean)"""
        )
        for raw_s in scripts_json:
            if "thread_items" in raw_s or "text_post_app_info" in raw_s:
                try:
                    captured_payloads.append(json.loads(raw_s))
                except Exception:
                    pass

        dom_fallback = _extract_dom_fallback(page)
        ctx.close()

    posts = _collect_post_objects(captured_payloads)
    if not posts and dom_fallback:
        posts = dom_fallback

    if not posts:
        raise RuntimeError("Không đọc được nội dung bài viết Threads. Hãy kiểm tra link hoặc bấm Đăng nhập Threads.")

    root = posts[0]
    replies = posts[1:]
    filtered = _select_comments(
        root,
        replies,
        comment_mode=comment_mode,
        max_comments=max_comments,
        target_duration_sec=target_duration_sec,
        voice_speed=voice_speed,
        cta_reserve_sec=cta_reserve_sec,
    )

    all_items = [root, *filtered]
    segments: list[SegmentItem] = []
    for idx, item in enumerate(all_items):
        seg_id = "root" if idx == 0 else f"cmt_{idx:02d}"
        avatar_local = _download_asset(item.get("avatar_url", ""), media_cache_dir, f"{seg_id}_avatar")
        img_locals: list[str] = []
        for img_i, img_url in enumerate(item.get("image_urls", [])[:2]):
            local_p = _download_asset(img_url, media_cache_dir, f"{seg_id}_img_{img_i}")
            if local_p:
                img_locals.append(local_p)

        segments.append(
            SegmentItem(
                seg_id=seg_id,
                is_root_post=(idx == 0),
                username=item.get("username", "threads_user"),
                avatar_url=item.get("avatar_url", ""),
                avatar_local=avatar_local,
                raw_text=item.get("text", "").strip(),
                spoken_text=item.get("text", "").strip(),
                image_urls=item.get("image_urls", []),
                image_locals=img_locals,
                likes=int(item.get("likes", 0)),
                replies=int(item.get("replies", 0)),
                reposts=int(item.get("reposts", 0)),
            )
        )

    slug = _make_slug(root.get("text", "") or root.get("username", "threads"))
    return slug, segments


def parse_manual_script(raw_script: str) -> tuple[str, list[SegmentItem]]:
    """Turn user-entered blocks (separated by blank lines or `---`) into SegmentItems."""
    blocks = [b.strip() for b in re.split(r"\n\s*---+\s*\n|\n\s*\n", raw_script.strip()) if b.strip()]
    if not blocks:
        raise ValueError("Nội dung kịch bản trống.")

    segments: list[SegmentItem] = []
    for idx, blk in enumerate(blocks):
        username = "tac_gia_threads" if idx == 0 else f"nguoi_dung_{idx:02d}"
        likes = max(50, 2400 // (idx + 1))
        text = blk
        # Support optional `@username | likes: content` or `@username | likes\ncontent` prefix
        m = re.match(r"^@?([a-zA-Z0-9._]{2,30})\s*\|\s*(\d+)(?:\s*:\s*|\s*\n\s*)(.+)$", blk, re.DOTALL)
        if m:
            username, likes_s, text = m.group(1), m.group(2), m.group(3).strip()
            likes = int(likes_s)
        else:
            m2 = re.match(r"^@([a-zA-Z0-9._]{2,30})(?:\s*:\s*|\s*\n\s*)(.+)$", blk, re.DOTALL)
            if m2:
                username, text = m2.group(1), m2.group(2).strip()

        segments.append(
            SegmentItem(
                seg_id="root" if idx == 0 else f"cmt_{idx:02d}",
                is_root_post=(idx == 0),
                username=username,
                raw_text=text,
                spoken_text=text,
                likes=likes,
                replies=max(2, likes // 35),
                reposts=max(1, likes // 18),
            )
        )
    return _make_slug(segments[0].raw_text), segments


def sample_video1_script() -> str:
    """Viral Vietnamese words thread (~1-minute edition, 11 segments) for instant 1-click benchmarking."""
    return (
        '@yumemikawa | 7800: Có ai thích từ “nức nở” trong tiếng Việt giống mình không. Đối với mình đây là từ mình thích nhất. '
        "Nó rất đặc biệt và mình ko tìm đc bất cứ từ nước ngoài nào cho mình cảm giác giống nó hết\n\n"
        '@threednatam_ | 1100: Từ tiếng Việt mình thích nhất là chữ “thương”. Trong tiếng Anh dù từ nào đi nữa nó cũng không trọn gói được cái tình và cái ý của chữ “thương”.\n\n'
        '@griffin.jinbe.67 | 1000: với t thì là từ “thổn thức”, nó diễn tả cảm xúc dâng trào, gần như nức nở nhưng lại lặng im trong lòng.\n\n'
        '@putimain | 565: tui thích từ dỗi nữa =)))) kiểu chẳng tìm được cái từ nào ở nc bạn mang cái nghĩa nũng nịu đáng yêu nnay\n\n'
        '@motchaucay | 410: tôi lại ấn tượng với từ “lả lơi”, nói chung khả năng biểu đạt của tiếng Việt quá đỉnh, chỉ một từ ngữ nhỏ bé khi đọc lên đã gợi bao nhiêu hình dung\n\n'
        '@mem_tra_can | 350: của tui là chữ “bâng khuâng”, nghe vừa nhẹ tênh vừa man mác buồn mà bảo dịch sang tiếng nước ngoài là chịu chết luôn á\n\n'
        '@linh.chotdon | 290: còn từ “chênh vênh” của tuổi hai mươi nữa mấy bà ơi, nghe hai chữ thôi đã thấy lơ lửng giữa trời không biết rẽ hướng nào\n\n'
        '@khoi.langthang | 245: mình mê chữ “bình yên”, phát âm ra thôi đã thấy nhịp thở chậm lại, mọi xô bồ ngoài kia tự dưng dịu hẳn xuống\n\n'
        '@be_sua_ngot | 210: tui vote chữ “thủ thỉ” nha, nghe nhỏ nhẹ ấm áp kiểu hai người ngồi sát bên nhau kể chuyện đêm khuya vậy đó\n\n'
        '@anh.nang.chieu | 180: chữ “vấn vương” nữa nè, âm vang cứ ngân dài mãi giống hệt cái cảm giác nhớ nhung chưa dứt được\n\n'
        '@hoa_cuc_dai | 155: của tui là “thanh”, tui có cảm giác đọc lên nó vừa trong trẻo vừa mát rượi cả tâm hồn luôn'
    )


def _collect_post_objects(payloads: list[Any]) -> list[dict[str, Any]]:
    seen_pks: set[str] = set()
    extracted: list[dict[str, Any]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            if "post" in node and isinstance(node["post"], dict):
                _try_parse_post(node["post"])
            elif "user" in node and ("caption" in node or "text_post_app_info" in node):
                _try_parse_post(node)
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for elem in node:
                _walk(elem)

    def _try_parse_post(p: dict[str, Any]) -> None:
        pk = str(p.get("pk") or p.get("id") or "")
        user = p.get("user") or {}
        username = user.get("username") or ""
        caption = p.get("caption") or {}
        text = caption.get("text") if isinstance(caption, dict) else ""
        if not text:
            # Try text_fragments
            frags = (((p.get("text_post_app_info") or {}).get("text_fragments") or {}).get("fragments") or [])
            text = "".join(f.get("plaintext", "") for f in frags if isinstance(f, dict))
        text = (text or "").strip()
        images = _extract_post_images(p)
        if not username or (not text and not images):
            return
        dedup_key = pk or f"{username}:{text[:50]}"
        if dedup_key in seen_pks:
            return
        seen_pks.add(dedup_key)

        info = p.get("text_post_app_info") or {}
        extracted.append(
            {
                "username": username,
                "avatar_url": user.get("profile_pic_url") or "",
                "text": text,
                "image_urls": images,
                "likes": int(p.get("like_count") or 0),
                "replies": int(info.get("direct_reply_count") or 0),
                "reposts": int((info.get("repost_count") or 0) + (info.get("quote_count") or 0)),
            }
        )

    for payload in payloads:
        _walk(payload)
    return extracted


def _extract_post_images(p: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    carousel = p.get("carousel_media") or []
    candidates_containers = carousel if carousel else [p]
    for item in candidates_containers:
        if not isinstance(item, dict):
            continue
        # Skip video thumbnails if video_versions exist? Still useful if post is image meme
        img_v2 = (item.get("image_versions2") or {}).get("candidates") or []
        if img_v2 and isinstance(img_v2[0], dict) and img_v2[0].get("url"):
            if not item.get("video_versions"):
                urls.append(img_v2[0]["url"])
    return urls


def _extract_dom_fallback(page) -> list[dict[str, Any]]:
    try:
        return page.evaluate(
            """() => {
                const results = [];
                const articles = document.querySelectorAll('[data-pressable-container="true"]');
                articles.forEach((el) => {
                    const userLink = el.querySelector('a[href^="/@"]');
                    if (!userLink) return;
                    const username = userLink.getAttribute('href').replace('/@', '').split('/')[0];
                    const avatarImg = el.querySelector('img[alt*="profile"], img');
                    const spans = Array.from(el.querySelectorAll('span[dir="auto"]'))
                        .map(s => s.innerText.trim())
                        .filter(t => t && t !== username && !/^[0-9.,KMB]+$/.test(t) && t.length > 2);
                    const text = spans.join('\\n').trim();
                    if (username && text) {
                        results.push({
                            username,
                            avatar_url: avatarImg ? avatarImg.src : '',
                            text,
                            image_urls: [],
                            likes: 0,
                            replies: 0,
                            reposts: 0
                        });
                    }
                });
                return results;
            }"""
        )
    except Exception:
        return []


def _select_comments(
    root: dict[str, Any],
    replies: list[dict[str, Any]],
    *,
    comment_mode: str,
    max_comments: int,
    target_duration_sec: int = 62,
    voice_speed: float = 1.12,
    cta_reserve_sec: float = 8.2,
) -> list[dict[str, Any]]:
    author = root.get("username", "")
    clean: list[dict[str, Any]] = []
    for r in replies:
        txt = r.get("text", "")
        if r.get("username") != author and is_spam_comment(txt):
            continue
        if not txt and not r.get("image_urls"):
            continue
        clean.append(r)

    if comment_mode == CommentMode.AUTHOR_ONLY.value:
        # Keep chronological order for multi-part author storytelling!
        candidates = [r for r in clean if r.get("username") == author]
    elif comment_mode == CommentMode.TOP_LIKES_NO_AUTHOR.value:
        candidates = [r for r in clean if r.get("username") != author]
        candidates.sort(key=lambda x: int(x.get("likes", 0)), reverse=True)
    else:
        # TOP_LIKES_WITH_AUTHOR
        candidates = list(clean)
        candidates.sort(key=lambda x: int(x.get("likes", 0)), reverse=True)

    if target_duration_sec <= 0 or not candidates:
        return candidates[:max_comments]

    # Smart duration-budget selection: pull enough comments to hit target_duration_sec (~62s = 1 min)
    # without overshooting into a 2-3 minute video when comments are long essays.
    est_sec = estimate_segment_seconds(root.get("text", ""), voice_speed=voice_speed) + max(0.0, cta_reserve_sec) + 0.35
    hard_cap = max(max_comments, min(30, int(target_duration_sec // 2.8)))
    min_keep = min(3, max_comments, len(candidates))
    chosen: list[dict[str, Any]] = []

    for c in candidates[:hard_cap]:
        c_dur = estimate_segment_seconds(c.get("text", ""), voice_speed=voice_speed)
        # If we're already close to target (>=88%) and adding a long comment would overshoot >18%, skip/stop
        if (
            len(chosen) >= min_keep
            and est_sec >= target_duration_sec * 0.88
            and (est_sec + c_dur) > target_duration_sec * 1.18
        ):
            if comment_mode == CommentMode.AUTHOR_ONLY.value:
                break
            continue
        chosen.append(c)
        est_sec += c_dur
        if len(chosen) >= min_keep and est_sec >= target_duration_sec:
            break

    return chosen


def _download_asset(url: str, cache_dir: Path, prefix: str) -> str:
    if not url or not url.startswith("http"):
        return ""
    ext = ".png" if ".png" in url.lower() else ".jpg"
    digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:10]
    dest = cache_dir / f"{prefix}_{digest}{ext}"
    if dest.exists() and dest.stat().st_size > 100:
        return str(dest)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            dest.write_bytes(resp.read())
        return str(dest)
    except Exception:
        return ""


def _make_slug(text: str) -> str:
    words = re.findall(r"[a-zA-Z0-9à-ỹÀ-ỸđĐ]+", text.lower())[:4]
    if not words:
        return "threads_video"
    raw = "_".join(words)
    # Transliterate Vietnamese accents for clean MP4 filenames (like giamsuc.mp4 in Video 2)
    vi_map = str.maketrans(
        "àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ",
        "aaaaaaaaaaaaaaaaaeeeeeeeeeeeiiiiiooooooooooooooooouuuuuuuuuuuyyyyyd",
    )
    slug = re.sub(r"[^a-z0-9_]", "", raw.translate(vi_map))
    return slug[:32] or "threads_video"

