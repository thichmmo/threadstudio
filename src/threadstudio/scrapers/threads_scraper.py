"""Login-free HTTP + Playwright Threads post discovery & comment scraper with spam filtering."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
from pathlib import Path
import random
import re
from typing import Any
import urllib.request

import requests

from ..core.models import CommentMode, SegmentItem

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_NAV_HEADERS = {
    "User-Agent": _BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8;q=0.7",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
}

_SPAM_PATTERNS = re.compile(
    r"(shopee\.vn|shope\.ee|s\.shopee|lazada\.vn|tiktok\.com/@|bio\s+link|link\s+mua|giỏ\s+hàng|aff|pass\s+đồ|@meta\.ai)",
    re.IGNORECASE,
)

_VN_ACCENT_RE = re.compile(
    r"[àáảãạăắằẳẵặâấầẩẫậèéẻẽẹêếềểễệìíỉĩịòóỏõọôốồổỗộơớờởỡợùúủũụưứừửữựỳýỷỹỵđ]",
    re.IGNORECASE,
)
_VN_UNACCENTED_TOKENS = {
    "ko", "khong", "dc", "duoc", "tui", "minh", "nguoi", "nhung", "thiet",
    "luon", "nhieu", "khum", "trời", "troi", "vay", "chua", "thay", "cung",
}

# Verified public Vietnamese Threads topic feeds & community hubs (100% login-free)
AUTO_DISCOVERY_TOPICS: dict[str, list[str]] = {
    "hot_mix": [
        "tag/tietkiem",
        "tag/sinhvien",
        "tag/chuyencongso",
        "tag/tuoi20",
        "tag/chualanh",
        "tag/vanphong",
        "tag/hocsinh",
        "tag/tiengviet",
        "tag/tamly",
        "tag/congso",
        "tag/anuong",
        "@vietcetera",
        "@kenh14official",
    ],
    "money_shopping": [
        "tag/tietkiem",
        "tag/chotdon",
        "tag/vanphong",
        "tag/sinhvien",
        "tag/tuoi20",
        "tag/chuyencongso",
    ],
    "office_work": [
        "tag/chuyencongso",
        "tag/congso",
        "tag/vanphong",
        "tag/tuoi20",
        "@vietcetera",
    ],
    "life_healing": [
        "tag/chualanh",
        "tag/tamly",
        "tag/tinhyeu",
        "tag/henho",
        "tag/docthan",
        "tag/tuoi20",
    ],
    "student_genz": [
        "tag/sinhvien",
        "tag/hocsinh",
        "tag/tuoi20",
        "tag/tiengviet",
        "tag/anuong",
    ],
    "news_viral": [
        "@vietcetera",
        "@kenh14official",
        "@theanh28entertainment",
        "tag/tiengviet",
        "tag/vanphong",
    ],
}


def is_vietnamese_text(text: str, *, min_accents: int = 2) -> bool:
    """Return True if text clearly contains Vietnamese diacritics or common Vietnamese colloquial tokens."""
    t = text.strip()
    if not t:
        return False
    if len(_VN_ACCENT_RE.findall(t)) >= min_accents:
        return True
    tokens = {w.lower() for w in re.findall(r"[a-zA-Zà-ỹÀ-ỸđĐ]+", t)}
    return len(tokens & _VN_UNACCENTED_TOKENS) >= 2


def to_threads_tag_slug(keyword: str) -> str:
    """Convert any Vietnamese keyword (e.g. 'Chuyện công sở') into an ASCII Threads hashtag slug ('chuyencongso')."""
    vi_map = str.maketrans(
        "àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ",
        "aaaaaaaaaaaaaaaaaeeeeeeeeeeeiiiiiooooooooooooooooouuuuuuuuuuuyyyyyd",
    )
    cleaned = keyword.strip().lower().lstrip("#@").translate(vi_map)
    return re.sub(r"[^a-z0-9._]", "", cleaned)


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


def _launch_playwright_context(p, *, profile_dir: Path | None, headless: bool, viewport: dict[str, int]):
    """Launch Playwright Chromium, automatically falling back to system Microsoft Edge / Chrome on Windows."""
    args = ["--disable-blink-features=AutomationControlled"]
    channels_to_try = [None, "msedge", "chrome"]
    last_err: Exception | None = None

    for ch in channels_to_try:
        ch_kw = {"channel": ch} if ch else {}
        try:
            if profile_dir is not None:
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir),
                    headless=headless,
                    viewport=viewport,
                    args=args,
                    **ch_kw,
                )
                return None, ctx
            browser = p.chromium.launch(headless=headless, args=args, **ch_kw)
            ctx = browser.new_context(
                viewport=viewport,
                locale="vi-VN",
                user_agent=_BROWSER_UA,
            )
            return browser, ctx
        except Exception as exc:
            last_err = exc
            continue

    raise RuntimeError(f"Không mở được trình duyệt hỗ trợ (Chromium/Edge/Chrome): {last_err}")


def open_threads_login_session(profile_dir: Path) -> None:
    """Launch a visible browser window (Chromium/Edge/Chrome) so user can optionally log into Threads."""
    from playwright.sync_api import sync_playwright

    profile_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        _, ctx = _launch_playwright_context(
            p,
            profile_dir=profile_dir,
            headless=False,
            viewport={"width": 1100, "height": 820},
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.threads.com/login", wait_until="domcontentloaded")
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
    rate = 4.75 * max(0.75, min(1.8, voice_speed))
    return max(1.5, (len(words) / rate) + pause_sec)


def _normalize_threads_url(url: str) -> str:
    clean = url.strip()
    clean = re.sub(r"^https?://(?:www\.)?threads\.net/", "https://www.threads.com/", clean, flags=re.IGNORECASE)
    return clean


def _extract_sjs_payloads_from_html(html: str) -> list[Any]:
    payloads: list[Any] = []
    for raw_s in re.findall(r"<script[^>]*type=[\"']application/json[\"'][^>]*>(.*?)</script>", html, re.DOTALL):
        if "thread_items" in raw_s or "text_post_app_info" in raw_s:
            try:
                payloads.append(json.loads(raw_s))
            except Exception:
                pass
    return payloads


def _fetch_threads_posts_http(url: str, *, timeout: int = 18) -> list[dict[str, Any]]:
    """Fetch a public Threads URL directly via pure HTTP SSR (zero login, zero browser required)."""
    resp = requests.get(_normalize_threads_url(url), headers=_NAV_HEADERS, timeout=timeout, allow_redirects=True)
    resp.raise_for_status()
    payloads = _extract_sjs_payloads_from_html(resp.text)
    posts = _collect_post_objects(payloads)

    # If URL specifies a target post code `/post/<CODE>`, ensure that exact post is placed at root index 0
    m_code = re.search(r"/post/([A-Za-z0-9_-]+)", resp.url) or re.search(r"/post/([A-Za-z0-9_-]+)", url)
    if m_code and posts:
        target_code = m_code.group(1)
        for idx, p in enumerate(posts):
            if p.get("code") == target_code:
                if idx > 0:
                    posts = [posts[idx], *posts[:idx], *posts[idx + 1 :]]
                break
    return posts


def discover_viral_vietnamese_threads(
    *,
    topic_key: str = "hot_mix",
    custom_keyword: str = "",
    count: int = 3,
    history_dir: Path | None = None,
) -> list[str]:
    """Automatically hunt fresh, high-engagement Vietnamese Threads post URLs without any login!"""
    count = max(1, min(20, int(count)))
    feeds: list[str] = []

    if custom_keyword.strip():
        raw_kw = custom_keyword.strip()
        if raw_kw.startswith("@"):
            feeds.append(raw_kw)
        else:
            slug = to_threads_tag_slug(raw_kw)
            if slug:
                feeds.append(f"tag/{slug}")

    pool = list(AUTO_DISCOVERY_TOPICS.get(topic_key) or AUTO_DISCOVERY_TOPICS["hot_mix"])
    random.shuffle(pool)
    for f in pool:
        if f not in feeds:
            feeds.append(f)

    # Pick up to 6 diverse feeds to scan in parallel (~1.5s total)
    scan_feeds = feeds[: max(5, min(8, count + 3))]

    seen_codes: set[str] = set()
    seen_path: Path | None = None
    if history_dir is not None:
        history_dir.mkdir(parents=True, exist_ok=True)
        seen_path = history_dir / "seen_threads_codes.json"
        if seen_path.exists():
            try:
                seen_codes = set(json.loads(seen_path.read_text(encoding="utf-8")))
            except Exception:
                seen_codes = set()

    def _scan_one_feed(feed_path: str) -> list[dict[str, Any]]:
        try:
            url = f"https://www.threads.com/{feed_path.lstrip('/')}"
            resp = requests.get(url, headers=_NAV_HEADERS, timeout=12)
            if resp.status_code != 200:
                return []
            return _collect_post_objects(_extract_sjs_payloads_from_html(resp.text))
        except Exception:
            return []

    candidates_by_code: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=min(6, len(scan_feeds))) as ex:
        futs = [ex.submit(_scan_one_feed, fp) for fp in scan_feeds]
        for fut in as_completed(futs):
            for p in fut.result():
                code = p.get("code") or ""
                uname = p.get("username") or ""
                txt = (p.get("text") or "").strip()
                replies = int(p.get("replies") or 0)
                likes = int(p.get("likes") or 0)
                if not code or not uname or code in candidates_by_code:
                    continue
                if len(txt) < 26 or len(txt) > 750:
                    continue
                if not is_vietnamese_text(txt, min_accents=4):
                    continue
                if is_spam_comment(txt):
                    continue
                if replies < 5:
                    continue
                candidates_by_code[code] = p

    all_candidates = list(candidates_by_code.values())
    if not all_candidates:
        raise RuntimeError("Không tìm thấy bài Threads phù hợp lúc này. Hãy thử lại sau vài giây hoặc đổi chủ đề.")

    # Prefer unseen posts with lively reply discussions + slight random jitter so every click feels fresh
    def _score(item: dict[str, Any]) -> tuple[int, float]:
        is_fresh = 1 if item["code"] not in seen_codes else 0
        engagement = min(item["replies"], 250) * 4.0 + min(item["likes"], 3000) * 0.25
        jitter = random.uniform(0.82, 1.18)
        return (is_fresh, engagement * jitter)

    all_candidates.sort(key=_score, reverse=True)

    # Verify top candidates actually expose >= 3 clean Vietnamese replies via guest HTTP
    verified_urls: list[str] = []
    newly_used_codes: list[str] = []

    for cand in all_candidates[: max(count * 3, 8)]:
        if len(verified_urls) >= count:
            break
        purl = f"https://www.threads.com/@{cand['username']}/post/{cand['code']}"
        try:
            thread_posts = _fetch_threads_posts_http(purl, timeout=10)
            if len(thread_posts) >= 4:
                vn_replies = [
                    r for r in thread_posts[1:]
                    if r.get("text") and not is_spam_comment(r["text"]) and is_vietnamese_text(r["text"], min_accents=1)
                ]
                if len(vn_replies) >= 3:
                    verified_urls.append(purl)
                    newly_used_codes.append(cand["code"])
        except Exception:
            continue

    # Fallback if strict reply check got fewer than requested
    if len(verified_urls) < count:
        for cand in all_candidates:
            purl = f"https://www.threads.com/@{cand['username']}/post/{cand['code']}"
            if purl not in verified_urls:
                verified_urls.append(purl)
                newly_used_codes.append(cand["code"])
            if len(verified_urls) >= count:
                break

    if seen_path is not None and newly_used_codes:
        merged_seen = list(seen_codes | set(newly_used_codes))[-400:]
        try:
            seen_path.write_text(json.dumps(merged_seen, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    return verified_urls[:count]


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
    """Scrape a Threads post URL and return (title_slug, ordered SegmentItems).

    Uses fast login-free pure-HTTP SSR extraction first (works on 100% of Windows/Mac machines
    with zero browser or login), and uses Playwright (Chromium/Edge/Chrome) when a persistent
    login session exists or when deep scrolling is needed.
    """
    clean_url = _normalize_threads_url(url)
    media_cache_dir.mkdir(parents=True, exist_ok=True)
    has_login_session = (profile_dir / "Default").exists() or any(profile_dir.glob("*Cookie*"))

    posts: list[dict[str, Any]] = []

    # 1. Fast login-free Pure-HTTP SSR path (no login, no Chromium install required!)
    if not has_login_session:
        try:
            posts = _fetch_threads_posts_http(clean_url, timeout=18)
        except Exception:
            posts = []

    # 2. Playwright browser path (if user logged in, OR if pure HTTP returned too few replies)
    if has_login_session or len(posts) < 3:
        pw_posts = _scrape_threads_playwright(
            clean_url,
            profile_dir=profile_dir if has_login_session else None,
            target_duration_sec=target_duration_sec,
            max_comments=max_comments,
        )
        if len(pw_posts) > len(posts):
            posts = pw_posts

    # 3. Last-resort HTTP fallback if logged-in Playwright failed on a machine without browsers
    if not posts and has_login_session:
        try:
            posts = _fetch_threads_posts_http(clean_url, timeout=18)
        except Exception:
            posts = []

    if not posts:
        raise RuntimeError(
            "Không đọc được nội dung bài viết Threads này (bài có thể đã bị xoá hoặc khóa riêng tư)."
        )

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


def _scrape_threads_playwright(
    url: str,
    *,
    profile_dir: Path | None,
    target_duration_sec: int,
    max_comments: int,
) -> list[dict[str, Any]]:
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return []

    captured_payloads: list[Any] = []
    dom_fallback: list[dict[str, Any]] = []
    try:
        with sync_playwright() as p:
            browser, ctx = _launch_playwright_context(
                p,
                profile_dir=profile_dir,
                headless=True,
                viewport={"width": 1280, "height": 1600},
            )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()

            def _on_response(resp) -> None:
                if "graphql" in resp.url or "api/v1" in resp.url:
                    try:
                        captured_payloads.append(resp.json())
                    except Exception:
                        pass

            page.on("response", _on_response)
            page.goto(url, wait_until="domcontentloaded", timeout=35_000)
            page.wait_for_timeout(2200)

            scroll_rounds = 7 if (target_duration_sec >= 50 or max_comments >= 10) else 4
            for _ in range(scroll_rounds):
                page.mouse.wheel(0, 2000)
                page.wait_for_timeout(800)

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
            if browser is not None:
                browser.close()
    except Exception:
        return []

    posts = _collect_post_objects(captured_payloads)
    return posts if posts else dom_fallback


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
        code = str(p.get("code") or "")
        user = p.get("user") or {}
        username = user.get("username") or ""
        caption = p.get("caption") or {}
        text = caption.get("text") if isinstance(caption, dict) else ""
        if not text:
            frags = (((p.get("text_post_app_info") or {}).get("text_fragments") or {}).get("fragments") or [])
            text = "".join(f.get("plaintext", "") for f in frags if isinstance(f, dict))
        text = (text or "").strip()
        images = _extract_post_images(p)
        if not username or (not text and not images):
            return
        dedup_key = pk or code or f"{username}:{text[:50]}"
        if dedup_key in seen_pks:
            return
        seen_pks.add(dedup_key)

        info = p.get("text_post_app_info") or {}
        reply_to_user = ((info.get("reply_to_author") or {}).get("username") or "") if isinstance(info.get("reply_to_author"), dict) else ""
        extracted.append(
            {
                "code": code,
                "username": username,
                "avatar_url": user.get("profile_pic_url") or "",
                "text": text,
                "image_urls": images,
                "likes": int(p.get("like_count") or 0),
                "replies": int(info.get("direct_reply_count") or 0),
                "reposts": int((info.get("repost_count") or 0) + (info.get("quote_count") or 0)),
                "reply_to_username": reply_to_user,
                "is_reply": bool(info.get("is_reply") or reply_to_user),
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
                            code: '',
                            username,
                            avatar_url: avatarImg ? avatarImg.src : '',
                            text,
                            image_urls: [],
                            likes: 0,
                            replies: 0,
                            reposts: 0,
                            is_reply: true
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
    root_is_vn = is_vietnamese_text(root.get("text", ""), min_accents=2)
    seen_norm_texts: set[str] = set()
    root_norm = re.sub(r"\W+", "", (root.get("text") or "").lower())[:48]
    if root_norm:
        seen_norm_texts.add(root_norm)

    clean: list[dict[str, Any]] = []
    for r in replies:
        txt = (r.get("text") or "").strip()
        if r.get("username") != author and is_spam_comment(txt):
            continue
        if not txt and not r.get("image_urls"):
            continue
        # Filter out unrelated guest-sidebar foreign posts (e.g. English breaking news on a Vietnamese thread)
        if root_is_vn and r.get("username") != author:
            if "is_reply" in r and not r.get("is_reply"):
                continue
            if len(txt) > 22 and not is_vietnamese_text(txt, min_accents=1):
                continue
        # Deduplicate copy-paste duplicate replies
        norm_key = re.sub(r"\W+", "", txt.lower())[:48]
        if norm_key and norm_key in seen_norm_texts:
            continue
        if norm_key:
            seen_norm_texts.add(norm_key)
        clean.append(r)

    if comment_mode == CommentMode.AUTHOR_ONLY.value:
        candidates = [r for r in clean if r.get("username") == author]
    elif comment_mode == CommentMode.TOP_LIKES_NO_AUTHOR.value:
        candidates = [r for r in clean if r.get("username") != author]
        candidates.sort(key=lambda x: int(x.get("likes", 0)), reverse=True)
    else:
        candidates = list(clean)
        candidates.sort(key=lambda x: int(x.get("likes", 0)), reverse=True)

    if target_duration_sec <= 0 or not candidates:
        return candidates[:max_comments]

    est_sec = estimate_segment_seconds(root.get("text", ""), voice_speed=voice_speed) + max(0.0, cta_reserve_sec) + 0.35
    hard_cap = max(max_comments, min(30, int(target_duration_sec // 2.8)))
    min_keep = min(3, max_comments, len(candidates))
    chosen: list[dict[str, Any]] = []

    for c in candidates[:hard_cap]:
        c_dur = estimate_segment_seconds(c.get("text", ""), voice_speed=voice_speed)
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
        req = urllib.request.Request(url, headers={"User-Agent": _BROWSER_UA})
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
    vi_map = str.maketrans(
        "àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ",
        "aaaaaaaaaaaaaaaaaeeeeeeeeeeeiiiiiooooooooooooooooouuuuuuuuuuuyyyyyd",
    )
    slug = re.sub(r"[^a-z0-9_]", "", raw.translate(vi_map))
    return slug[:32] or "threads_video"
