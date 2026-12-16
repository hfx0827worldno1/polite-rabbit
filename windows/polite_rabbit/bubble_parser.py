"""Bubble parsing, filtering, composer placeholder handling, and redaction.

Ported 1:1 from Mac WACompanionCore (BubbleParser, MessageFilter, ComposerText,
AnchorText, Redaction) with conservative metadata stripping and strict redaction.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

_ENGLISH_WORD_RE = re.compile(r"[A-Za-z]+")

# Only strip clearly separated WhatsApp accessibility metadata suffixes; never clip
# natural body text like "Let's meet at 10:30" or "Shipped today, from Boston".
_METADATA_PATTERNS = (
    re.compile(r"[,，]\s*(已读|已送达|已发送|已播放|Read|Delivered|Sent|Played)\s*$", re.IGNORECASE),
    re.compile(
        r"[,，]\s*(?:已发送给|发送给|发给)\s*[^,，]{1,80}?(?:收到|发来)?\s*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"[,，]\s*(?:来自|由(?!于)|从)\s*[^,，]{1,80}?(?:收到|发来)\s*$",
        re.IGNORECASE,
    ),
    re.compile(r"[,，]\s*(?:收到|发来)\s*$", re.IGNORECASE),
    re.compile(
        r"[,，]\s*(昨天|今天|前天|Yesterday|Today|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)"
        r"(?:\s*(?:上午|下午|晚上))?\s*\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp][Mm])?\s*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"[,，]\s*(?:上午|下午|晚上)\s*\d{1,2}:\d{2}(?::\d{2})?\s*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"[,，]\s*\d{1,2}:\d{2}(?::\d{2})?\s*[AaPp][Mm]\s*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"[,，]\s*\d{0,4}\s*年?\s*\d{1,2}\s*月\s*\d{1,2}\s*日"
        r"(?:\s*(?:上午|下午|晚上)?\s*\d{1,2}:\d{2}(?::\d{2})?)?\s*$",
        re.IGNORECASE,
    ),
    # Only strip standalone newline-separated trailing timestamp or explicit AM/PM metadata.
    re.compile(r"\n+\s*(?:上午|下午|晚上)?\s*\d{1,2}:\d{2}(?:\s*[AaPp][Mm])?\s*$", re.IGNORECASE),
    re.compile(r"(?<=[.?!。？！])\s+\d{1,2}:\d{2}\s*[AaPp][Mm]\s*$", re.IGNORECASE),
)

_SKIP_PREFIXES = (
    "照片", "视频", "语音消息", "语音,", "语音，", "贴纸", "动图", "文档",
    "联系人", "位置", "正在等待此消息", "端到端加密", "这条消息已删除", "你已删除",
    "Photo", "Video", "Voice message", "Sticker", "GIF", "Waiting for this message",
    "end-to-end encrypted", "This message was deleted",
)

_DIRECTION_PREFIXES: tuple[tuple[str, str], ...] = (
    ("你的消息,", "outgoing"),
    ("你的消息，", "outgoing"),
    ("Your message,", "outgoing"),
    ("Your message，", "outgoing"),
    ("You:", "outgoing"),
    ("You：", "outgoing"),
    ("你:", "outgoing"),
    ("你：", "outgoing"),
    ("消息,", "incoming"),
    ("消息，", "incoming"),
    ("Message,", "incoming"),
    ("Message，", "incoming"),
)

_COMPOSER_PLACEHOLDERS = ("撰写消息", "输入消息", "Type a message", "Message")
_SAFE_ASCII_PUNCT = frozenset(" .,?!:;+-/_|()[]")


class MessageDirection(str, Enum):
    INCOMING = "incoming"
    OUTGOING = "outgoing"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ParsedBubble:
    direction: MessageDirection
    body: str
    raw: str


def strip_bidi(text: str) -> str:
    if not text:
        return ""
    return "".join(
        ch for ch in text
        if not (
            0x200E <= ord(ch) <= 0x200F
            or 0x202A <= ord(ch) <= 0x202E
            or 0x2066 <= ord(ch) <= 0x2069
        )
    )


def _split_prefix(text: str) -> tuple[MessageDirection | None, str]:
    lowered = text.lower()
    for prefix, direction_value in _DIRECTION_PREFIXES:
        if text.startswith(prefix) or lowered.startswith(prefix.lower()):
            return MessageDirection(direction_value), text[len(prefix):].strip()
    return None, text


def _direction_from_coordinates(bubble_mid_x: float | None, container_mid_x: float | None) -> MessageDirection:
    if bubble_mid_x is None or container_mid_x is None or bubble_mid_x == container_mid_x:
        return MessageDirection.UNKNOWN
    return MessageDirection.INCOMING if bubble_mid_x < container_mid_x else MessageDirection.OUTGOING


def strip_metadata(body: str) -> str:
    text = body.strip()
    changed = True
    guard = 0
    while changed and guard < 8:
        changed = False
        guard += 1
        for pattern in _METADATA_PATTERNS:
            match = pattern.search(text)
            if match:
                candidate = text[:match.start()].strip()
                if candidate:
                    text = candidate
                    changed = True
    return text


def parse_bubble(
    raw: str,
    bubble_mid_x: float | None = None,
    container_mid_x: float | None = None,
) -> ParsedBubble:
    cleaned = strip_bidi(raw).strip()
    prefix_dir, remainder = _split_prefix(cleaned)
    body = strip_metadata(remainder)
    direction = prefix_dir or _direction_from_coordinates(bubble_mid_x, container_mid_x)
    return ParsedBubble(direction=direction, body=body, raw=cleaned)


def _has_skip_prefix(text: str) -> bool:
    lowered = text.lower()
    for head in _SKIP_PREFIXES:
        if text.startswith(head) or lowered.startswith(head.lower()):
            return True
    return False


def _hanzi_count(text: str) -> int:
    return sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")


def _english_word_count(text: str) -> int:
    return len(_ENGLISH_WORD_RE.findall(text))


def _is_only_urls(text: str) -> bool:
    parts = [part for part in re.split(r"[\s,，]+", text) if part]
    if not parts:
        return False
    for part in parts:
        cleaned = part.strip(".,;:!?()[]{}<>\"'，。；：！？（）【】")
        lowered = cleaned.lower()
        if not (lowered.startswith("http://") or lowered.startswith("https://") or lowered.startswith("www.")):
            return False
    return True


def _is_pure_emoji_or_symbols(text: str) -> bool:
    for ch in text:
        if ch.isalpha() or ch.isdigit() or ("\u4e00" <= ch <= "\u9fff"):
            return False
    return True


def _is_mostly_digits(text: str) -> bool:
    if not text:
        return False
    digits = sum(1 for ch in text if ch.isdigit())
    words = _english_word_count(text)
    if words >= 2:
        return False
    return digits > 0 and (digits / len(text)) > 0.5


def should_translate(raw: str, body: str) -> bool:
    stripped = strip_bidi(raw).strip()
    text = body.strip()
    if not text or not stripped:
        return False
    if _has_skip_prefix(stripped) or _has_skip_prefix(text):
        return False
    if _is_only_urls(text):
        return False
    if _is_pure_emoji_or_symbols(text):
        return False
    if _is_mostly_digits(text):
        return False
    words = _english_word_count(text)
    if words == 0:
        return False
    han = _hanzi_count(text)
    measurable = sum(1 for ch in text if not ch.isspace())
    ratio = han / max(measurable, 1)
    if ratio > 0.5 and words < 2:
        return False
    return True


def meaningful_composer_text(raw: str, placeholder: str | None = None, description: str | None = None) -> str:
    cleaned = strip_bidi(raw).strip()
    if not cleaned:
        return ""
    blocked = {
        strip_bidi(item).strip().casefold()
        for item in (placeholder, description, *_COMPOSER_PLACEHOLDERS)
        if item and strip_bidi(item).strip()
    }
    if cleaned.casefold() in blocked:
        return ""
    return cleaned


def make_anchor(source: str, limit: int = 42) -> str:
    collapsed = " ".join(source.replace("\n", " ").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(1, limit - 2)] + "…"


def redact_skeleton(raw: str, limit: int = 120) -> str:
    """Strictly redact letters, digits, CJK, bidi marks, and emojis/raw symbols."""
    mapped = []
    for ch in raw[:limit]:
        code = ord(ch)
        if 0x4E00 <= code <= 0x9FFF:
            mapped.append("汉")
        elif ch.isalpha():
            mapped.append("A")
        elif ch.isdigit():
            mapped.append("0")
        elif 0x200E <= code <= 0x200F or 0x202A <= code <= 0x202E or 0x2066 <= code <= 0x2069:
            mapped.append("·")
        elif ch in _SAFE_ASCII_PUNCT:
            mapped.append(ch)
        else:
            mapped.append("*")
    return "".join(mapped)


def redact_summary(raw: str | None) -> str:
    if not raw:
        return "empty"
    han = _hanzi_count(raw)
    latin = sum(1 for ch in raw if ch.isalpha() and ord(ch) < 128)
    bidi = sum(1 for ch in raw if 0x200E <= ord(ch) <= 0x200F or 0x202A <= ord(ch) <= 0x202E)
    stripped = strip_bidi(raw).strip()
    lowered = stripped.lower()
    prefix = "other"
    for candidate in (
        "你的消息", "Your message", "消息", "Message", "照片", "视频", "语音", "贴纸", "正在等待",
    ):
        if stripped.startswith(candidate) or lowered.startswith(candidate.lower()):
            prefix = candidate
            break
    if prefix == "other" and "端到端加密" in stripped:
        prefix = "端到端加密"
    return f"prefix={prefix} len={len(raw)} han={han} latin={latin} bidi={bidi} skeleton={redact_skeleton(raw)}"
