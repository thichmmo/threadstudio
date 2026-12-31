"""AI & deterministic Vietnamese teencode normalizer + Gemini Vision OCR."""
from __future__ import annotations

import base64
import json
import logging
from pathlib import Path
import re
import time
import urllib.error
import urllib.request

from ..core.models import SegmentItem

logger = logging.getLogger("threadstudio")

_VI_LOWER = "a-zàáảãạăắằẳẵặâấầẩẫậèéẻẽẹêếềểễệìíỉĩịòóỏõọôốồổỗộơớờởỡợùúủũụưứừửữựỳýỷỹỵđ"
_VI_UPPER = "A-ZÀÁẢÃẠĂẮẰẲẴẶÂẤẦẨẪẬÈÉẺẼẸÊẾỀỂỄỆÌÍỈĨỊÒÓỎÕỌÔỐỒỔỖỘƠỚỜỞỠỢÙÚỦŨỤƯỨỪỬỮỰỲÝỶỸỴĐ"
_VI_CHARS = _VI_LOWER + _VI_UPPER

# High-frequency unambiguous Vietnamese Threads/TikTok slang & abbreviations
_VI_TEENCODE_MAP: dict[str, str] = {
    "ko": "không",
    "k0": "không",
    "k": "không",
    "kh": "không",
    "khum": "không",
    "hong": "không",
    "hông": "không",
    "hok": "không",
    "đc": "được",
    "dc": "được",
    "dk": "được",
    "đk": "được",
    "nc": "nước",
    "nnay": "như này",
    "ntn": "như thế nào",
    "trc": "trước",
    "hqua": "hôm qua",
    "hnay": "hôm nay",
    "h": "giờ",
    "mn": "mọi người",
    "mng": "mọi người",
    "mik": "mình",
    "mk": "mình",
    "mh": "mình",
    "tui": "tôi",
    "t": "tôi",
    "m": "mày",
    "b": "bạn",
    "bn": "bạn",
    "vs": "với",
    "v": "vậy",
    "z": "vậy",
    "zậy": "vậy",
    "cx": "cũng",
    "cug": "cũng",
    "bt": "bình thường",
    "bth": "bình thường",
    "iu": "yêu",
    "thik": "thích",
    "r": "rồi",
    "rùi": "rồi",
    "lun": "luôn",
    "luon": "luôn",
    "ng": "người",
    "ngta": "người ta",
    "nta": "người ta",
    "sp": "sản phẩm",
    "ny": "người yêu",
    "nyc": "người yêu cũ",
    "gd": "gia đình",
    "gđ": "gia đình",
    "vn": "Việt Nam",
    "tq": "Trung Quốc",
    "ae": "anh em",
    "ce": "chị em",
    "nt": "nhắn tin",
    "ib": "nhắn tin",
    "cmt": "bình luận",
    "acc": "tài khoản",
    "ad": "admin",
    "đb": "đặc biệt",
    "vd": "ví dụ",
    "đhs": "chẳng hiểu sao",
    "vcl": "vãi chưởng",
    "vl": "vãi luôn",
    "đm": "đậu xanh",
    "oke": "ok",
    "okela": "ok luôn",
    "j": "gì",
    "gi": "gì",
    "bik": "biết",
    "chx": "chưa",
    "lm": "làm",
    "ns": "nói",
    "kb": "kết bạn",
}

# Single-letter tokens must never expand when uppercase ("Gen Z", "size M", "Vitamin B", "K-pop", "T-shirt"),
# hyphen/slash/dot-adjacent, or immediately preceded by classifier words.
_SINGLE_LETTER_TEENCODE = frozenset({"k", "h", "t", "m", "b", "v", "z", "r", "j"})
_LOWERCASE_ONLY_TEENCODE = frozenset({"ad", "gd", "gi"})
_SINGLE_LETTER_BLOCK_PREV = frozenset({
    "gen", "size", "vitamin", "nhóm", "hạng", "lớp", "loại", "cỡ", "mục", "phần",
    "câu", "bài", "chữ", "từ", "điểm", "cấp", "bậc", "nhánh", "loạt", "mẫu", "mã",
})

_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
# Match only genuine text emoticons; NEVER match bare `)`, times (`10:30`), dates (`8/3`, `8-3`),
# years (`1983`), currency (`83k`), or durations/scores (`8p`, `8d`).
_EMOTICON_RE = re.compile(
    r"(?<!\w)(?:[:;=][\-^']?[)DdpP(\[\]|]+|=[)D]+|:\(+|<3+|[:=]3(?!\d))(?![\w/\\])"
    r"|[:;=]\){2,}"
    r"|:\({2,}"
    r"|\){3,}"
)
_LAUGH_EMOTICON_RE = re.compile(r"(?:[:;=][\-^']?[)D]+|\){3,})$")
# Only collapse 3+ repeated lowercase Vietnamese/Latin letters (preserve uppercase acronyms like AAA, III)
_REPEAT_CHAR_RE = re.compile(rf"([{_VI_LOWER}])\1{{2,}}")
_TOKEN_RE = re.compile(rf"\b[0-9{_VI_CHARS}]+\b")
_PREV_WORD_RE = re.compile(rf"([{_VI_CHARS}]+)$")
_SANITIZE_RE = re.compile(rf"[^0-9{_VI_CHARS}\s,.!?;:'\"“”\-/()$%\[\]]")
_MULTISPACE_RE = re.compile(r"\s+")


def normalize_teencode_offline(text: str, *, allow_emotion_tags: bool = False) -> str:
    """Deterministic Vietnamese teencode expansion (~90% coverage without API keys)."""
    if not text:
        return ""
    cleaned = _URL_RE.sub("", text)
    if allow_emotion_tags:
        def _sub_emoticon(m: re.Match[str]) -> str:
            tok = m.group(0)
            if _LAUGH_EMOTICON_RE.search(tok):
                return " [cười] "
            return " "

        cleaned = _EMOTICON_RE.sub(_sub_emoticon, cleaned)
    else:
        cleaned = _EMOTICON_RE.sub(" ", cleaned)

    # Collapse elongated lowercase endings like "điiiii" -> "đi" (without breaking "AAA" / "III")
    cleaned = _REPEAT_CHAR_RE.sub(r"\1", cleaned)

    # Expand percentages & Vietnamese currency shorthand ("15%" -> "15 phần trăm", "200k" / "trăm k" -> "nghìn")
    cleaned = re.sub(r"(\d+(?:[.,]\d+)?)\s*%", r"\1 phần trăm", cleaned)
    cleaned = re.sub(r"\b(\d+(?:[.,]\d+)?)\s*[kK]\b", r"\1 nghìn", cleaned)
    cleaned = re.sub(r"\b(chục|trăm)\s+[kK]\b", r"\1 nghìn", cleaned, flags=re.IGNORECASE)

    # Replace whole tokens preserving punctuation and protecting uppercase/hyphenated acronyms
    def _replace_word(match: re.Match[str]) -> str:
        word = match.group(0)
        low = word.lower()
        if low not in _VI_TEENCODE_MAP:
            return word

        start, end = match.start(), match.end()
        prev_ch = cleaned[start - 1] if start > 0 else ""
        next_ch = cleaned[end] if end < len(cleaned) else ""

        if low in _SINGLE_LETTER_TEENCODE:
            if word != low:
                return word
            if prev_ch in "-/." or next_ch in "-/.":
                return word
            before = cleaned[:start].rstrip()
            pm = _PREV_WORD_RE.search(before)
            if pm and pm.group(1).lower() in _SINGLE_LETTER_BLOCK_PREV:
                return word
        elif low in _LOWERCASE_ONLY_TEENCODE and word.isupper():
            return word

        repl = _VI_TEENCODE_MAP[low]
        if word[0].isupper() and repl:
            return repl[0].upper() + repl[1:]
        return repl

    cleaned = _TOKEN_RE.sub(_replace_word, cleaned)
    cleaned = _SANITIZE_RE.sub(" ", cleaned)
    cleaned = _MULTISPACE_RE.sub(" ", cleaned).strip()
    if cleaned and cleaned[-1] not in ".!?":
        cleaned += "."
    return cleaned


def normalize_segments_batch(
    segments: list[SegmentItem],
    *,
    gemini_api_key: str = "",
    gemini_model: str = "gemini-2.5-flash",
    include_emotion_cues: bool = False,
) -> dict[str, str]:
    """Normalize a full list of Thread segments via Gemini (with image OCR) + offline fallback."""
    offline_map: dict[str, str] = {}
    normalizable: list[SegmentItem] = []
    for seg in segments:
        if seg.seg_id == "cta_mesale" and seg.spoken_text.strip():
            offline_map[seg.seg_id] = seg.spoken_text.strip()
            continue
        base = normalize_teencode_offline(seg.raw_text, allow_emotion_tags=include_emotion_cues)
        offline_map[seg.seg_id] = base or seg.raw_text.strip()
        seg.spoken_text = offline_map[seg.seg_id]
        normalizable.append(seg)

    if not gemini_api_key.strip() or not normalizable:
        return offline_map

    try:
        gemini_map = _call_gemini_batch(
            normalizable,
            api_key=gemini_api_key.strip(),
            model=gemini_model.strip() or "gemini-2.5-flash",
            include_emotion_cues=include_emotion_cues,
        )
        for seg in normalizable:
            val = gemini_map.get(seg.seg_id)
            if isinstance(val, str) and val.strip():
                seg.spoken_text = val.strip()
                offline_map[seg.seg_id] = seg.spoken_text
    except Exception as exc:
        # Offline normalization is already populated on every segment
        logger.warning("Gemini batch normalization failed, using offline fallback: %s", exc)

    return offline_map


def _sniff_image_mime(data: bytes, path: Path) -> str | None:
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    ext = path.suffix.lower()
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }.get(ext)


def _call_gemini_batch(
    segments: list[SegmentItem],
    *,
    api_key: str,
    model: str,
    include_emotion_cues: bool,
) -> dict[str, str]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    emotion_rule = (
        "Nếu câu có tiếng cười lớn (=))), haha) có thể chèn [cười], thở dài chèn [thở dài]."
        if include_emotion_cues
        else "Bỏ toàn bộ ký hiệu mặt cười (:))), =))), emoji) để máy đọc TTS tự nhiên nhất."
    )
    prompt = (
        "Bạn là biên tập viên lời đọc TTS tiếng Việt chuyên nghiệp cho video đọc bình luận Threads.\n"
        "Nhiệm vụ:\n"
        "1. Bung toàn bộ từ viết tắt, teencode, tiếng lóng sang tiếng Việt chuẩn tự nhiên để đọc thành tiếng "
        "(ví dụ: ko->không, đc->được, nc->nước, nnay->như này, pic cờ bôn->pickleball...).\n"
        "2. Giữ nguyên giọng điệu đời thường của người viết, KHÔNG tóm tắt, KHÔNG bịa thêm ý.\n"
        "3. Nếu đoạn có đính kèm ảnh chụp màn hình đoạn chat/meme mà chữ bài viết ngắn, hãy nối thêm phần đọc ngắn gọn nội dung chữ quan trọng trong ảnh.\n"
        f"4. {emotion_rule}\n"
        "Trả về DUY NHẤT một JSON object dạng {\"<seg_id>\": \"<lời đọc chuẩn>\"}."
    )

    items_payload = [{"seg_id": s.seg_id, "raw_text": s.raw_text} for s in segments]
    parts: list[dict] = [{"text": prompt + "\n\nDữ liệu:\n" + json.dumps(items_payload, ensure_ascii=False)}]

    # Attach root post image if present so Gemini Vision can transcribe chat memes like Video 2 (02:20)
    for seg in segments[:2]:
        for img_path_str in seg.image_locals[:1]:
            p = Path(img_path_str)
            try:
                if not p.is_file() or p.stat().st_size >= 3_500_000:
                    continue
                img_bytes = p.read_bytes()
            except OSError:
                continue
            mime = _sniff_image_mime(img_bytes, p)
            if not mime:
                continue
            b64 = base64.b64encode(img_bytes).decode("ascii")
            parts.append({"text": f"Ảnh đính kèm của đoạn {seg.seg_id}:"})
            parts.append({"inline_data": {"mime_type": mime, "data": b64}})

    body = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )

    retry_delays = (1.5, 3.5)
    raw: dict | None = None
    last_exc: Exception | None = None
    for attempt in range(len(retry_delays) + 1):
        try:
            with urllib.request.urlopen(req, timeout=35) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code in (429, 503) and attempt < len(retry_delays):
                delay = retry_delays[attempt]
                logger.warning("Gemini API HTTP %s (attempt %d), retrying in %.1fs...", exc.code, attempt + 1, delay)
                time.sleep(delay)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt < len(retry_delays):
                delay = retry_delays[attempt]
                logger.warning("Gemini API transient error (%s), retrying in %.1fs...", exc, delay)
                time.sleep(delay)
                continue
            raise

    if raw is None:
        assert last_exc is not None
        raise last_exc

    candidates = raw.get("candidates") or []
    if not candidates or not isinstance(candidates[0], dict):
        return {}
    resp_parts = ((candidates[0].get("content") or {}).get("parts") or [])
    text_chunks: list[str] = []
    for part in resp_parts:
        if not isinstance(part, dict):
            continue
        if part.get("thought") is True:
            continue
        txt = part.get("text")
        if isinstance(txt, str) and txt.strip():
            text_chunks.append(txt)

    cand_text = "\n".join(text_chunks).strip()
    if not cand_text:
        return {}
    if cand_text.startswith("```"):
        cand_text = re.sub(r"^```(?:json)?\s*", "", cand_text, flags=re.IGNORECASE)
        cand_text = re.sub(r"\s*```$", "", cand_text).strip()

    parsed = json.loads(cand_text)
    if isinstance(parsed, dict):
        return {str(k): v.strip() for k, v in parsed.items() if isinstance(v, str) and v.strip()}
    return {}

