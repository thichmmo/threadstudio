"""Login-free HTTP + Playwright Threads post discovery & comment scraper with spam filtering."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import contextlib
import hashlib
import json
import logging
import os
from pathlib import Path
import random
import re
import threading
import time
from typing import Any
from urllib.parse import urlparse, urlunparse
import urllib.request
import uuid

import requests

from ..core.models import CommentMode, SegmentItem

logger = logging.getLogger("threadstudio")

# Serialize access to the persistent Chromium/Edge user_data profile across scrape workers & login UI
_PROFILE_LOCK = threading.Lock()
_ALLOWED_THREADS_HOSTS = frozenset({"threads.com", "www.threads.com"})
_MAX_ASSET_BYTES = 12 * 1024 * 1024

_VI_LOWER = "a-zàáảãạăắằẳẵặâấầẩẫậèéẻẽẹêếềểễệìíỉĩịòóỏõọôốồổỗộơớờởỡợùúủũụưứừửữựỳýỷỹỵđ"
_VI_UPPER = "A-ZÀÁẢÃẠĂẮẰẲẴẶÂẤẦẨẪẬÈÉẺẼẸÊẾỀỂỄỆÌÍỈĨỊÒÓỎÕỌÔỐỒỔỖỘƠỚỜỞỠỢÙÚỦŨỤƯỨỪỬỮỰỲÝỶỸỴĐ"
_VI_CHARS = _VI_LOWER + _VI_UPPER
_VI_WORD_RE = re.compile(rf"[{_VI_CHARS}]+")
_VI_ALNUM_WORD_RE = re.compile(rf"[0-9{_VI_CHARS}]+")
_VI_NON_ALNUM_RE = re.compile(rf"[^0-9{_VI_CHARS}]")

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
    r"(shopee\.vn|shope\.ee|shp\.ee|s\.shopee|lazada\.vn|s\.lazada\.vn|tiki\.vn|"
    r"tiktok\.com/@|vt\.tiktok\.com|vm\.tiktok\.com|"
    r"linktr\.ee|beacons\.ai|bio\.site|"
    r"bio\s+link|link\s*bio|check\s*bio|link\s+mua|giỏ\s+hàng|gắn\s*giỏ|"
    r"\baff(?:iliate)?\b|pass\s+đồ|@meta\.ai)",
    re.IGNORECASE,
)

# Prioritize uniquely Vietnamese diacritics & Vietnamese-specific vowel/consonant combos
# so French/Spanish/Portuguese accents (café, déjà, niño, qué, très) do not falsely pass.
_VN_ACCENT_RE = re.compile(
    r"(?:[ăắằẳẵặấầẩẫậảạếềểễệẻẽẹỉĩịốồổỗộơớờởỡợỏọưứừửữựủũụỳỷỹỵđ]"
    r"|uô|iê|yê"
    r"|(?:ng|nh)[àáãâèéêìíòóõôùúý]"
    r"|[àáãâèéêìíòóõôùúý](?:ng|nh)\b"
    r"|[àáãâìíòóõôùú]y\b)",
    re.IGNORECASE,
)
_VN_UNACCENTED_TOKENS = {
    "ko", "khong", "dc", "duoc", "tui", "minh", "nguoi", "nhung", "thiet",
    "luon", "nhieu", "khum", "troi", "vay", "chua", "thay", "cung",
}

_SKIP_WALK_KEYS = frozenset({"quoted_post", "reposted_post", "share_info"})
_REPLY_CONTAINER_KEYS = frozenset({"reply_threads", "replies", "reply_thread_items", "reply_items"})
_AUTH_COOKIE_NAMES = frozenset({"sessionid", "ds_user_id"})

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


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:6]}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _atomic_write_text(dest: Path, text: str) -> None:
    _atomic_write_bytes(dest, text.encode("utf-8"))


def is_vietnamese_text(text: str, *, min_accents: int = 2) -> bool:
    """Return True if text clearly contains Vietnamese diacritics or common Vietnamese colloquial tokens."""
    t = text.strip()
    if not t:
        return False
    if len(_VN_ACCENT_RE.findall(t)) >= min_accents:
        return True
    tokens = {w.lower() for w in _VI_WORD_RE.findall(t)}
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
    alnum = _VI_NON_ALNUM_RE.sub("", t)
    if len(alnum) < 3 or alnum.lower() in {"cham", "chấm", "hong", "hóng", "up"}:
        return True
    return False


_COOKIE_ATTR_IGNORE = frozenset(
    {"path", "domain", "expires", "max-age", "secure", "httponly", "samesite", "priority", "partitioned"}
)
_THREADS_COOKIE_DOMAINS = (
    "threads.com",
    ".threads.com",
    "www.threads.com",
    "threads.net",
    ".threads.net",
    "www.threads.net",
    "instagram.com",
    ".instagram.com",
    "www.instagram.com",
)


def pasted_cookies_path(profile_dir: Path) -> Path:
    return profile_dir / "pasted_cookies.json"


def _normalize_samesite(val: Any) -> str:
    s = str(val or "").strip().lower()
    if s == "strict":
        return "Strict"
    if s in ("none", "no_restriction"):
        return "None"
    return "Lax"


def _normalize_cookie_domain(domain: str) -> str:
    d = (domain or "").strip().lower()
    if not d:
        return ".threads.com"
    bare = d.lstrip(".")
    if bare == "threads.com" or bare.endswith(".threads.com"):
        return d if d.startswith(".") else f".{bare}" if bare == "threads.com" else d
    if bare == "threads.net" or bare.endswith(".threads.net"):
        return d if d.startswith(".") else f".{bare}" if bare == "threads.net" else d
    if bare == "instagram.com" or bare.endswith(".instagram.com"):
        return d if d.startswith(".") else f".{bare}" if bare == "instagram.com" else d
    return ""


def parse_threads_cookies(raw_text: str) -> list[dict[str, Any]]:
    """Parse pasted Threads cookies from Cookie header string, JSON array/object, or Netscape cookies.txt."""
    text = (raw_text or "").strip()
    if not text:
        return []

    raw_items: list[dict[str, Any]] = []

    # 1. Try JSON formats (Cookie-Editor / EditThisCookie / J2TEAM / Playwright storage_state / key-value dict)
    if text[0] in "[{":
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and isinstance(parsed.get("cookies"), list):
                parsed = parsed["cookies"]
            if isinstance(parsed, list):
                for item in parsed:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name") or item.get("Name") or "").strip()
                    value = str(item.get("value") if item.get("value") is not None else item.get("Value", "")).strip()
                    if not name or not value:
                        continue
                    domain = _normalize_cookie_domain(str(item.get("domain") or item.get("Domain") or ""))
                    if not domain:
                        continue
                    entry: dict[str, Any] = {
                        "name": name,
                        "value": value,
                        "domain": domain,
                        "path": str(item.get("path") or item.get("Path") or "/") or "/",
                        "secure": bool(item.get("secure", True)),
                        "httpOnly": bool(item.get("httpOnly", item.get("httponly", False))),
                        "sameSite": _normalize_samesite(item.get("sameSite", item.get("samesite", "Lax"))),
                    }
                    exp = item.get("expirationDate", item.get("expires"))
                    if isinstance(exp, (int, float)) and exp > 0:
                        entry["expires"] = float(exp)
                    raw_items.append(entry)
            elif isinstance(parsed, dict):
                for k, v in parsed.items():
                    name = str(k or "").strip()
                    value = str(v or "").strip()
                    if not name or not value or name.lower() in _COOKIE_ATTR_IGNORE:
                        continue
                    raw_items.append(
                        {
                            "name": name,
                            "value": value,
                            "domain": ".threads.com",
                            "path": "/",
                            "secure": True,
                            "httpOnly": False,
                            "sameSite": "Lax",
                        }
                    )
        except Exception:
            raw_items = []

    # 2. Try Netscape cookies.txt (7 tab-separated columns)
    if not raw_items and "\t" in text:
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split("\t")
            if len(parts) < 7:
                continue
            domain = _normalize_cookie_domain(parts[0])
            if not domain:
                continue
            path = parts[2].strip() or "/"
            secure = parts[3].strip().upper() == "TRUE"
            name = parts[5].strip()
            value = parts[6].strip()
            if not name or not value:
                continue
            entry = {
                "name": name,
                "value": value,
                "domain": domain,
                "path": path,
                "secure": secure,
                "httpOnly": False,
                "sameSite": "Lax",
            }
            try:
                exp = float(parts[4].strip())
                if exp > 0:
                    entry["expires"] = exp
            except Exception:
                pass
            raw_items.append(entry)

    # 3. Fallback: Raw HTTP Cookie header string (`sessionid=...; ds_user_id=...; csrftoken=...`) or lines
    if not raw_items:
        cleaned = re.sub(r"^\s*cookie\s*:\s*", "", text, flags=re.IGNORECASE)
        chunks = re.split(r"[;\r\n]+", cleaned)
        for chunk in chunks:
            part = chunk.strip()
            if not part or "=" not in part:
                continue
            name, value = part.split("=", 1)
            name = name.strip()
            value = value.strip()
            if not name or not value or name.lower() in _COOKIE_ATTR_IGNORE:
                continue
            if re.search(r"\s", name):
                continue
            if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
                value = value[1:-1]
            raw_items.append(
                {
                    "name": name,
                    "value": value,
                    "domain": ".threads.com",
                    "path": "/",
                    "secure": True,
                    "httpOnly": False,
                    "sameSite": "Lax",
                }
            )

    if not raw_items:
        return []

    # Deduplicate by (name, domain) and mirror .threads.net cookies onto .threads.com
    dedup: dict[tuple[str, str], dict[str, Any]] = {}
    for item in raw_items:
        dedup[(item["name"], item["domain"])] = item

    names_on_com = {name for name, dom in dedup if "threads.com" in dom}
    extras: list[dict[str, Any]] = []
    for (name, dom), item in list(dedup.items()):
        if "threads.net" in dom and name not in names_on_com:
            mirrored = dict(item)
            mirrored["domain"] = ".threads.com"
            extras.append(mirrored)
            names_on_com.add(name)
    for ex in extras:
        dedup[(ex["name"], ex["domain"])] = ex

    return list(dedup.values())


def load_pasted_threads_cookies(profile_dir: Path | None) -> list[dict[str, Any]]:
    if not profile_dir:
        return []
    path = pasted_cookies_path(profile_dir)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return []
        valid: list[dict[str, Any]] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            value = str(item.get("value") or "").strip()
            domain = _normalize_cookie_domain(str(item.get("domain") or ".threads.com"))
            if not name or not value or not domain:
                continue
            entry: dict[str, Any] = {
                "name": name,
                "value": value,
                "domain": domain,
                "path": str(item.get("path") or "/") or "/",
                "secure": bool(item.get("secure", True)),
                "httpOnly": bool(item.get("httpOnly", False)),
                "sameSite": _normalize_samesite(item.get("sameSite", "Lax")),
            }
            exp = item.get("expires")
            if isinstance(exp, (int, float)) and exp > 0:
                entry["expires"] = float(exp)
            valid.append(entry)
        return valid
    except Exception:
        return []


def cookies_to_http_dict(cookies: list[dict[str, Any]]) -> dict[str, str]:
    """Convert normalized cookie entries into a flat {name: value} map for requests to threads.com."""
    jar: dict[str, str] = {}
    for c in cookies:
        dom = str(c.get("domain") or "")
        if "threads.com" not in dom:
            jar[c["name"]] = c["value"]
    for c in cookies:
        dom = str(c.get("domain") or "")
        if "threads.com" in dom:
            jar[c["name"]] = c["value"]
    return jar


def save_pasted_threads_cookies(profile_dir: Path, raw_text: str) -> dict[str, Any]:
    """Parse, validate, and atomically save pasted Threads cookies into profile_dir."""
    cookies = parse_threads_cookies(raw_text)
    if not cookies:
        raise ValueError(
            "Không nhận diện được cookie hợp lệ. Hãy dán chuỗi `sessionid=...; ds_user_id=...; csrftoken=...`, "
            "JSON từ Cookie-Editor/J2TEAM, hoặc nội dung file cookies.txt."
        )
    profile_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(pasted_cookies_path(profile_dir), json.dumps(cookies, ensure_ascii=False, indent=2))
    unique_names = sorted({c["name"] for c in cookies})
    lower_names = {n.lower() for n in unique_names}
    return {
        "count": len(unique_names),
        "has_sessionid": "sessionid" in lower_names,
        "has_ds_user_id": "ds_user_id" in lower_names,
        "names": unique_names,
    }


def has_browser_login_session(profile_dir: Path) -> bool:
    """Return True only when the Playwright Chromium/Edge profile holds a verified Threads login session."""
    if not profile_dir or not profile_dir.exists():
        return False
    if (profile_dir / ".logged_in").exists():
        return True
    if (profile_dir / ".not_logged_in").exists():
        return False

    # Tolerate legacy pre-existing profiles that already contain a populated Chromium cookie store
    cookie_candidates = [
        profile_dir / "Default" / "Network" / "Cookies",
        profile_dir / "Default" / "Cookies",
        profile_dir / "Network" / "Cookies",
        profile_dir / "Cookies",
    ]
    for cand in cookie_candidates:
        try:
            if cand.is_file() and cand.stat().st_size > 4096:
                return True
        except OSError:
            continue
    for cand in profile_dir.glob("*Cookie*"):
        try:
            if cand.is_file() and cand.stat().st_size > 4096:
                return True
        except OSError:
            continue
    return False


def has_valid_login_session(profile_dir: Path) -> bool:
    """Return True when either pasted Threads cookies or a verified browser profile session is present."""
    if not profile_dir:
        return False
    if load_pasted_threads_cookies(profile_dir):
        return True
    return has_browser_login_session(profile_dir)


def get_threads_session_status(profile_dir: Path) -> dict[str, Any]:
    """Summarize the current Threads authentication state (pasted cookie vs browser profile vs guest)."""
    pasted = load_pasted_threads_cookies(profile_dir)
    if pasted:
        unique_names = {c["name"] for c in pasted}
        has_sid = any(n.lower() == "sessionid" for n in unique_names)
        sid_note = "có sessionid" if has_sid else "chưa thấy sessionid"
        return {
            "logged_in": True,
            "mode": "cookie",
            "cookie_count": len(unique_names),
            "has_sessionid": has_sid,
            "label": f"Đang dùng Cookie đã dán ({len(unique_names)} cookie · {sid_note})",
        }
    if has_browser_login_session(profile_dir):
        return {
            "logged_in": True,
            "mode": "browser",
            "cookie_count": 0,
            "has_sessionid": True,
            "label": "Đã đăng nhập qua trình duyệt Chrome / Edge",
        }
    return {
        "logged_in": False,
        "mode": "none",
        "cookie_count": 0,
        "has_sessionid": False,
        "label": "Chưa đăng nhập (đang dùng chế độ công khai không cần đăng nhập)",
    }


def clear_threads_login_session(profile_dir: Path) -> None:
    """Remove pasted cookies and clear saved browser login markers/cookie stores."""
    if not profile_dir:
        return
    with _PROFILE_LOCK:
        for f in (
            pasted_cookies_path(profile_dir),
            profile_dir / ".logged_in",
            profile_dir / "Default" / "Network" / "Cookies",
            profile_dir / "Default" / "Network" / "Cookies-journal",
            profile_dir / "Default" / "Cookies",
            profile_dir / "Default" / "Cookies-journal",
            profile_dir / "Network" / "Cookies",
            profile_dir / "Cookies",
        ):
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass
        if profile_dir.exists():
            try:
                _atomic_write_text(profile_dir / ".not_logged_in", "1\n")
            except OSError:
                pass


def _has_threads_auth_cookies(ctx: Any) -> bool:
    try:
        cookies = ctx.cookies(["https://www.threads.com", "https://www.threads.net"])
    except Exception:
        return False
    for c in cookies:
        if not isinstance(c, dict):
            continue
        if c.get("name") in _AUTH_COOKIE_NAMES and str(c.get("value") or "").strip():
            return True
    return False


def _is_missing_browser_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(
        hint in msg
        for hint in (
            "executable doesn't exist",
            "executable does not exist",
            "not found",
            "cannot find",
            "failed to find",
            "not installed",
            "no such file",
            "distribution",
        )
    )


def _launch_playwright_context(p, *, profile_dir: Path | None, headless: bool, viewport: dict[str, int]):
    """Launch Playwright Chromium, falling back safely to system Edge/Chrome without corrupting existing profiles."""
    args = ["--disable-blink-features=AutomationControlled"]
    channels_to_try: list[str | None] = [None, "msedge", "chrome"]
    has_existing_profile = False

    if profile_dir is not None:
        channel_marker = profile_dir / ".browser_channel"
        has_existing_profile = (
            (profile_dir / "Default").exists()
            or (profile_dir / "Local State").exists()
            or channel_marker.exists()
        )
        if channel_marker.exists():
            try:
                saved = channel_marker.read_text(encoding="utf-8").strip()
                saved_ch: str | None = None if saved == "chromium" else (saved or None)
                if saved_ch in channels_to_try:
                    channels_to_try = [saved_ch, *[c for c in channels_to_try if c != saved_ch]]
            except Exception:
                pass

    last_err: Exception | None = None

    for ch in channels_to_try:
        ch_kw = {"channel": ch} if ch else {}
        try:
            if profile_dir is not None:
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir),
                    headless=headless,
                    viewport=viewport,
                    locale="vi-VN",
                    user_agent=_BROWSER_UA,
                    args=args,
                    **ch_kw,
                )
                try:
                    _atomic_write_text(profile_dir / ".browser_channel", ch or "chromium")
                except Exception:
                    pass
                return None, ctx

            browser = p.chromium.launch(headless=headless, args=args, **ch_kw)
            try:
                ctx = browser.new_context(
                    viewport=viewport,
                    locale="vi-VN",
                    user_agent=_BROWSER_UA,
                )
            except Exception:
                try:
                    browser.close()
                except Exception:
                    pass
                raise
            return browser, ctx
        except Exception as exc:
            last_err = exc
            # Do NOT switch browser engines on an existing persistent profile unless the binary is missing
            if profile_dir is not None and has_existing_profile and not _is_missing_browser_error(exc):
                raise RuntimeError(
                    f"Không mở được hồ sơ trình duyệt Threads (có thể trình duyệt đang chạy hoặc bị khóa): {exc}"
                ) from exc
            continue

    raise RuntimeError(f"Không mở được trình duyệt hỗ trợ (Chromium/Edge/Chrome): {last_err}")


def open_threads_login_session(profile_dir: Path) -> None:
    """Launch a visible browser window (Chromium/Edge/Chrome) so user can optionally log into Threads."""
    from playwright.sync_api import sync_playwright

    profile_dir.mkdir(parents=True, exist_ok=True)
    logged_in = False

    with _PROFILE_LOCK:
        with sync_playwright() as p:
            ctx = None
            try:
                _, ctx = _launch_playwright_context(
                    p,
                    profile_dir=profile_dir,
                    headless=False,
                    viewport={"width": 1100, "height": 820},
                )
                ctx_closed = False

                def _mark_closed() -> None:
                    nonlocal ctx_closed
                    ctx_closed = True

                ctx.on("close", _mark_closed)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto("https://www.threads.com/login", wait_until="domcontentloaded")

                # Watch context & all open pages so OAuth popups closing tab 0 do not end login early
                deadline = time.monotonic() + 600.0
                while not ctx_closed and time.monotonic() < deadline:
                    if _has_threads_auth_cookies(ctx):
                        logged_in = True
                    pages = list(ctx.pages)
                    if not pages:
                        break
                    active_page = pages[-1]
                    try:
                        active_page.wait_for_timeout(500)
                    except Exception:
                        if ctx_closed or not ctx.pages:
                            break
                        continue

                if not ctx_closed and _has_threads_auth_cookies(ctx):
                    logged_in = True
            finally:
                if ctx is not None:
                    try:
                        if not logged_in and _has_threads_auth_cookies(ctx):
                            logged_in = True
                    except Exception:
                        pass
                    try:
                        ctx.close()
                    except Exception:
                        pass

        marker_ok = profile_dir / ".logged_in"
        marker_no = profile_dir / ".not_logged_in"
        try:
            if logged_in:
                _atomic_write_text(marker_ok, "1\n")
                marker_no.unlink(missing_ok=True)
            else:
                _atomic_write_text(marker_no, "1\n")
                marker_ok.unlink(missing_ok=True)
        except Exception as exc:
            logger.warning("Failed to update Threads login marker in %s: %s", profile_dir, exc)


def estimate_segment_seconds(text: str, voice_speed: float = 1.12, pause_sec: float = 0.30) -> float:
    """Estimate spoken duration in seconds for a Vietnamese comment (calibrated to CapCut/Edge TTS)."""
    words = _VI_ALNUM_WORD_RE.findall(text)
    if not words:
        return 1.2
    rate = 4.75 * max(0.75, min(1.8, voice_speed))
    return max(1.5, (len(words) / rate) + pause_sec)


def _normalize_threads_url(url: str) -> str:
    clean = (url or "").strip()
    if not clean:
        raise ValueError("URL Threads trống.")
    parsed = urlparse(clean)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"URL Threads phải dùng giao thức http/https (nhận được '{parsed.scheme}').")
    if parsed.username or parsed.password:
        raise ValueError("URL Threads không được chứa thông tin đăng nhập.")
    if parsed.port is not None and parsed.port not in (80, 443):
        raise ValueError(f"URL Threads sử dụng cổng không hợp lệ: {parsed.port}")

    host = (parsed.hostname or "").lower()
    if host == "threads.net":
        host = "threads.com"
    elif host == "www.threads.net":
        host = "www.threads.com"

    if host not in _ALLOWED_THREADS_HOSTS:
        raise ValueError(f"Chỉ hỗ trợ đường dẫn thuộc threads.com (không hỗ trợ '{host}').")

    path = parsed.path or "/"
    return urlunparse(("https", "www.threads.com", path, parsed.params, parsed.query, ""))


def _reorder_root_post(posts: list[dict[str, Any]], *urls: str) -> list[dict[str, Any]]:
    """Ensure the post matching `/post/<CODE>` from any candidate URL is placed at root index 0."""
    if not posts:
        return posts
    target_code = ""
    for u in urls:
        if not u:
            continue
        m_code = re.search(r"/post/([A-Za-z0-9_-]+)", u)
        if m_code:
            target_code = m_code.group(1)
            break
    if target_code:
        for idx, p in enumerate(posts):
            if p.get("code") == target_code:
                if idx > 0:
                    return [posts[idx], *posts[:idx], *posts[idx + 1 :]]
                break
    return posts


def _parse_meta_json_payloads(raw_text: str) -> list[Any]:
    """Parse Meta GraphQL JSON responses including `for (;;);` prefix and streaming NDJSON lines."""
    txt = (raw_text or "").lstrip()
    if txt.startswith("for (;;);"):
        txt = txt[len("for (;;);"):].lstrip()
    if not txt:
        return []
    try:
        return [json.loads(txt)]
    except Exception:
        pass

    out: list[Any] = []
    for line in txt.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("for (;;);"):
            s = s[len("for (;;);"):].lstrip()
        if not s or s[0] not in "{[":
            continue
        try:
            out.append(json.loads(s))
        except Exception:
            continue
    return out


def _extract_sjs_payloads_from_html(html: str) -> list[Any]:
    payloads: list[Any] = []
    for raw_s in re.findall(r"<script[^>]*type=[\"']application/json[\"'][^>]*>(.*?)</script>", html, re.DOTALL):
        if "thread_items" in raw_s or "text_post_app_info" in raw_s:
            try:
                payloads.append(json.loads(raw_s))
            except Exception:
                pass
    return payloads


def _fetch_threads_posts_http(
    url: str,
    *,
    timeout: int = 18,
    cookies: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Fetch a Threads URL directly via HTTP SSR (guest or with pasted cookies — zero browser required)."""
    normalized = _normalize_threads_url(url)
    headers = dict(_NAV_HEADERS)
    if cookies and cookies.get("csrftoken"):
        headers["X-CSRFToken"] = cookies["csrftoken"]
    resp = requests.get(
        normalized,
        headers=headers,
        cookies=cookies or None,
        timeout=timeout,
        allow_redirects=True,
    )
    resp.raise_for_status()
    payloads = _extract_sjs_payloads_from_html(resp.text)
    posts = _collect_post_objects(payloads)
    return _reorder_root_post(posts, resp.url, normalized)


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
            handle = re.sub(r"[^A-Za-z0-9._]", "", raw_kw[1:])
            if handle:
                feeds.append(f"@{handle}")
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

    seen_list: list[str] = []
    seen_codes: set[str] = set()
    seen_path: Path | None = None
    if history_dir is not None:
        history_dir.mkdir(parents=True, exist_ok=True)
        seen_path = history_dir / "seen_threads_codes.json"
        if seen_path.exists():
            try:
                loaded = json.loads(seen_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    seen_list = [str(x) for x in loaded if isinstance(x, str) and x]
                    seen_codes = set(seen_list)
            except Exception:
                seen_list = []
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

    # Verify top candidates in parallel with a short overall deadline (~25s)
    verified_hits: list[tuple[int, str, str]] = []
    to_verify = all_candidates[: max(count * 3, 8)]
    deadline = time.monotonic() + 25.0

    def _verify_candidate(rank_idx: int, cand: dict[str, Any]) -> tuple[int, str, str] | None:
        remaining = deadline - time.monotonic()
        if remaining <= 0.5:
            return None
        purl = f"https://www.threads.com/@{cand['username']}/post/{cand['code']}"
        try:
            thread_posts = _fetch_threads_posts_http(purl, timeout=max(2, min(8, int(remaining))))
            if len(thread_posts) >= 4:
                vn_replies = [
                    r for r in thread_posts[1:]
                    if r.get("text") and not is_spam_comment(r["text"]) and is_vietnamese_text(r["text"], min_accents=1)
                ]
                if len(vn_replies) >= 3:
                    return (rank_idx, purl, cand["code"])
        except Exception:
            return None
        return None

    verify_pool = ThreadPoolExecutor(max_workers=4)
    try:
        verify_futs = [verify_pool.submit(_verify_candidate, idx, cand) for idx, cand in enumerate(to_verify)]
        try:
            for fut in as_completed(verify_futs, timeout=max(0.5, deadline - time.monotonic())):
                try:
                    hit = fut.result()
                except Exception:
                    hit = None
                if hit is not None:
                    verified_hits.append(hit)
                    if len(verified_hits) >= count:
                        break
        except TimeoutError:
            pass
    finally:
        verify_pool.shutdown(wait=False, cancel_futures=True)

    verified_hits.sort(key=lambda item: item[0])
    verified_urls: list[str] = [h[1] for h in verified_hits[:count]]
    newly_used_codes: list[str] = [h[2] for h in verified_hits[:count]]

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
        merged_seen = list(dict.fromkeys([*seen_list, *newly_used_codes]))[-400:]
        try:
            _atomic_write_text(seen_path, json.dumps(merged_seen, ensure_ascii=False))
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
    pasted_cookies = load_pasted_threads_cookies(profile_dir)
    http_cookies = cookies_to_http_dict(pasted_cookies) if pasted_cookies else None
    has_browser_session = has_browser_login_session(profile_dir)
    has_login_session = bool(pasted_cookies) or has_browser_session

    posts: list[dict[str, Any]] = []

    # 1. Fast Pure-HTTP SSR path (works guest-free OR authenticated via pasted cookies without launching Chromium!)
    if not has_browser_session or bool(http_cookies):
        try:
            posts = _fetch_threads_posts_http(clean_url, timeout=18, cookies=http_cookies)
        except Exception:
            posts = []

    # 2. Playwright browser path (when browser profile exists, OR if HTTP returned too few replies)
    if (has_browser_session and not pasted_cookies) or len(posts) < 3:
        pw_posts = _scrape_threads_playwright(
            clean_url,
            profile_dir=profile_dir if (has_browser_session and not pasted_cookies) else None,
            injected_cookies=pasted_cookies or None,
            target_duration_sec=target_duration_sec,
            max_comments=max_comments,
        )
        pw_is_dom_only = bool(pw_posts) and all(p.get("_is_dom_fallback") for p in pw_posts)
        # Never overwrite clean structured SSR HTTP posts with raw DOM fallback
        if pw_posts and (not posts or (not pw_is_dom_only and len(pw_posts) > len(posts))):
            posts = pw_posts

    # 3. Last-resort HTTP fallback if logged-in Playwright failed on a machine without browsers
    if not posts and has_login_session:
        try:
            posts = _fetch_threads_posts_http(clean_url, timeout=18, cookies=http_cookies)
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
        avatar_local = _download_asset(item.get("avatar_url", ""), media_cache_dir, "avatar")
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
    injected_cookies: list[dict[str, Any]] | None = None,
    target_duration_sec: int,
    max_comments: int,
) -> list[dict[str, Any]]:
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return []

    captured_payloads: list[Any] = []
    dom_fallback: list[dict[str, Any]] = []
    page_url = url
    lock_ctx = _PROFILE_LOCK if profile_dir is not None else contextlib.nullcontext()

    try:
        with lock_ctx:
            with sync_playwright() as p:
                browser = None
                ctx = None
                try:
                    browser, ctx = _launch_playwright_context(
                        p,
                        profile_dir=profile_dir,
                        headless=True,
                        viewport={"width": 1280, "height": 1600},
                    )
                    if injected_cookies:
                        try:
                            ctx.add_cookies(injected_cookies)
                        except Exception as exc:
                            logger.warning("Failed to inject pasted Threads cookies into Playwright: %s", exc)
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()

                    def _on_response(resp) -> None:
                        if "graphql" in resp.url or "api/v1" in resp.url:
                            try:
                                captured_payloads.extend(_parse_meta_json_payloads(resp.text()))
                            except Exception:
                                pass

                    page.on("response", _on_response)
                    page.goto(url, wait_until="domcontentloaded", timeout=35_000)
                    page.wait_for_timeout(2200)
                    page_url = page.url or url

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
                finally:
                    if ctx is not None:
                        try:
                            ctx.close()
                        except Exception:
                            pass
                    if browser is not None:
                        try:
                            browser.close()
                        except Exception:
                            pass
    except Exception:
        return []

    posts = _reorder_root_post(_collect_post_objects(captured_payloads), page_url, url)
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


def _normalize_post_pk(raw_pk: Any, raw_id: Any) -> str:
    val = str(raw_pk or raw_id or "").strip()
    if not val:
        return ""
    # Strip trailing `_<uid>` from Meta composite IDs like "345678901234_987654321"
    head = val.split("_", 1)[0]
    return head if head.isdigit() else val


def _collect_post_objects(payloads: list[Any]) -> list[dict[str, Any]]:
    seen_pks: set[str] = set()
    seen_codes: set[str] = set()
    extracted: list[dict[str, Any]] = []

    def _walk(node: Any, in_reply_container: bool = False) -> None:
        if isinstance(node, dict):
            if "post" in node and isinstance(node["post"], dict):
                _try_parse_post(node["post"], in_reply_container=in_reply_container)
            elif "user" in node and ("caption" in node or "text_post_app_info" in node):
                _try_parse_post(node, in_reply_container=in_reply_container)
            for k, v in node.items():
                if k in _SKIP_WALK_KEYS:
                    continue
                child_in_reply = in_reply_container or (k in _REPLY_CONTAINER_KEYS)
                _walk(v, child_in_reply)
        elif isinstance(node, list):
            for elem in node:
                _walk(elem, in_reply_container)

    def _try_parse_post(p: dict[str, Any], *, in_reply_container: bool = False) -> None:
        norm_pk = _normalize_post_pk(p.get("pk"), p.get("id"))
        code = str(p.get("code") or "").strip()
        user = p.get("user") or {}
        username = user.get("username") or ""
        caption = p.get("caption") or {}
        text = caption.get("text") if isinstance(caption, dict) else ""
        if not text:
            frags = (((p.get("text_post_app_info") or {}).get("text_fragments") or {}).get("fragments") or [])
            text = "".join((f.get("plaintext") or "") for f in frags if isinstance(f, dict))
        text = (text or "").strip()
        images = _extract_post_images(p)
        if not username or (not text and not images):
            return

        fallback_key = f"{username}:{text[:50]}"
        if norm_pk and norm_pk in seen_pks:
            return
        if code and code in seen_codes:
            return
        if not norm_pk and not code and fallback_key in seen_pks:
            return

        if norm_pk:
            seen_pks.add(norm_pk)
        else:
            seen_pks.add(fallback_key)
        if code:
            seen_codes.add(code)

        info = p.get("text_post_app_info") or {}
        reply_to_user = (
            ((info.get("reply_to_author") or {}).get("username") or "")
            if isinstance(info.get("reply_to_author"), dict)
            else ""
        )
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
                "is_reply": bool(in_reply_container or info.get("is_reply") or reply_to_user),
            }
        )

    for payload in payloads:
        _walk(payload, False)
    return extracted


def _extract_post_images(p: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    carousel = p.get("carousel_media") or []
    candidates_containers = carousel if carousel else [p]
    for item in candidates_containers:
        if not isinstance(item, dict) or item.get("video_versions"):
            continue
        img_v2 = (item.get("image_versions2") or {}).get("candidates") or []
        valid_cands = [c for c in img_v2 if isinstance(c, dict) and c.get("url")]
        if valid_cands:
            best = max(valid_cands, key=lambda c: (int(c.get("width") or 0), int(c.get("height") or 0)))
            urls.append(str(best["url"]))
    return urls


def _extract_dom_fallback(page) -> list[dict[str, Any]]:
    try:
        return page.evaluate(
            """() => {
                const results = [];
                const uiNoise = new Set([
                    'trả lời', 'đăng lại', 'tác giả', 'đã xác minh', 'theo dõi',
                    'đang theo dõi', 'thích', 'chia sẻ', 'xem hoạt động', 'ghim',
                    'dịch', 'xem bản dịch', 'đã dịch', 'vừa xong', 'hôm qua',
                    'author', 'verified', 'follow', 'following', 'reply', 'repost',
                    'translate', 'pinned', 'just now', 'yesterday'
                ]);
                const relTimeRe = /^\\d+\\s*(?:giây|phút|giờ|ngày|tuần|tháng|năm|[smhdw])$/i;
                const articles = document.querySelectorAll('[data-pressable-container="true"]');
                articles.forEach((el) => {
                    const userLink = el.querySelector('a[href^="/@"]');
                    if (!userLink) return;
                    const username = userLink.getAttribute('href').replace('/@', '').split('/')[0];
                    const avatarImg = el.querySelector('img[alt*="đại diện" i], img[alt*="profile" i], img');
                    const spans = Array.from(el.querySelectorAll('span[dir="auto"]'))
                        .map(s => s.innerText.trim())
                        .filter(t => {
                            if (!t || t === username || t.length <= 2) return false;
                            if (/^[0-9.,KMB]+$/.test(t)) return false;
                            if (relTimeRe.test(t)) return false;
                            if (uiNoise.has(t.toLowerCase())) return false;
                            return true;
                        });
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
                            is_reply: true,
                            _is_dom_fallback: true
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
        has_images = bool(r.get("image_urls"))
        if not txt and not has_images:
            continue
        if txt and r.get("username") != author and is_spam_comment(txt):
            continue
        # Filter out unrelated guest-sidebar foreign posts (e.g. English breaking news on a Vietnamese thread)
        if root_is_vn and r.get("username") != author:
            if "is_reply" in r and not r.get("is_reply"):
                continue
            if txt and len(txt) > 22 and not is_vietnamese_text(txt, min_accents=1):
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

    hard_cap = max(1, min(int(max_comments), 40))
    if target_duration_sec <= 0 or not candidates:
        return candidates[:hard_cap]

    est_sec = estimate_segment_seconds(root.get("text", ""), voice_speed=voice_speed) + max(0.0, cta_reserve_sec) + 0.35
    min_keep = min(3, hard_cap, len(candidates))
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
    if not url:
        return ""
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return ""
    path_low = (parsed.path or "").lower()
    if ".png" in path_low:
        ext = ".png"
    elif ".webp" in path_low:
        ext = ".webp"
    else:
        ext = ".jpg"
    digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:10]
    dest = cache_dir / f"{prefix}_{digest}{ext}"
    if dest.exists() and dest.stat().st_size > 100:
        return str(dest)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _BROWSER_UA})
        with urllib.request.urlopen(req, timeout=12) as resp:
            clen_raw = resp.headers.get("Content-Length")
            if clen_raw and clen_raw.isdigit() and int(clen_raw) > _MAX_ASSET_BYTES:
                return ""
            data = resp.read(_MAX_ASSET_BYTES + 1)
        if len(data) <= 100 or len(data) > _MAX_ASSET_BYTES:
            return ""
        _atomic_write_bytes(dest, data)
        return str(dest)
    except Exception:
        return ""


def _make_slug(text: str) -> str:
    words = _VI_ALNUM_WORD_RE.findall(text.lower())[:4]
    if not words:
        return "threads_video"
    raw = "_".join(words)
    vi_map = str.maketrans(
        "àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ",
        "aaaaaaaaaaaaaaaaaeeeeeeeeeeeiiiiiooooooooooooooooouuuuuuuuuuuyyyyyd",
    )
    slug = re.sub(r"[^a-z0-9_]", "", raw.translate(vi_map))
    return slug[:32] or "threads_video"
