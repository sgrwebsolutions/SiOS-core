"""100%-Offline Everyday Text Helper (ADR 0113).

Lets users clean, structure, inspect, or privacy-redact text locally without
pasting private notes into third-party websites.

Modes:
- clean_text: normalizes line endings, collapses blank lines/trailing spaces,
  straightens smart quotes and dashes.
- extract_checklist: turns messy lines/bullets/numbers into clean deduplicated
  Markdown '- [ ] ...' checklist items.
- summarize_stats: exact word/char/line counts, estimated reading time, and
  first 3 non-empty lines (zero fabricated prose).
- redact_secrets: masks emails, phone numbers, API keys/tokens, and 13-19 digit
  payment-card-like numbers with exact counts by category.
"""

from __future__ import annotations

import math
import re
from typing import Any

MAX_TEXT_LENGTH = 200_000

VALID_MODES: tuple[str, ...] = (
    "clean_text",
    "extract_checklist",
    "summarize_stats",
    "redact_secrets",
)

_BULLET_PREFIX_RE = re.compile(
    r"^\s*(?:[-*•–—]\s*(?:\[[ xX]\]\s*)?|\[[ xX]\]\s*|\d+[.)]\s+)+"
)

_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-+/=]{8,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_CARD_RE = re.compile(r"(?<!\d)(?:\d[ \-]?){13,19}(?!\d)")
_PHONE_RE = re.compile(
    r"(?<!\w)(?:\+?\d{1,3}[\s.\-]?)?(?:\(\d{2,4}\)|\d{2,4})[\s.\-]\d{2,4}[\s.\-]\d{2,4}(?:[\s.\-]\d{2,4})?(?!\w)"
)

_SMART_CHAR_MAP = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u00a0": " ",
    }
)


def _clean_text(text: str) -> dict[str, Any]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = normalized.translate(_SMART_CHAR_MAP).replace("\u2026", "...")
    lines = [line.rstrip() for line in normalized.split("\n")]
    joined = "\n".join(lines)
    collapsed = re.sub(r"\n{3,}", "\n\n", joined).strip()
    return {
        "ok": True,
        "mode": "clean_text",
        "output": collapsed,
        "input_chars": len(text),
        "output_chars": len(collapsed),
        "plain_summary": f"Cleaned text locally ({len(text)} -> {len(collapsed)} characters).",
    }


def _extract_checklist(text: str) -> dict[str, Any]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    items: list[str] = []
    seen: set[str] = set()
    for raw_line in normalized.split("\n"):
        cleaned = _BULLET_PREFIX_RE.sub("", raw_line).strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        items.append(cleaned)
    output = "\n".join(f"- [ ] {item}" for item in items)
    return {
        "ok": True,
        "mode": "extract_checklist",
        "output": output,
        "items": items,
        "item_count": len(items),
        "plain_summary": f"Extracted {len(items)} unique checklist item(s) locally.",
    }


def _summarize_stats(text: str) -> dict[str, Any]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n") if normalized else []
    non_empty = [ln.strip() for ln in lines if ln.strip()]
    words = re.findall(r"\S+", normalized)
    word_count = len(words)
    char_count = len(normalized)
    line_count = len(lines)
    reading_minutes = math.ceil(word_count / 200) if word_count > 0 else 0
    preview_lines = [ln[:160] for ln in non_empty[:3]]

    out_lines = [
        f"Words: {word_count}",
        f"Characters: {char_count}",
        f"Lines: {line_count} ({len(non_empty)} non-empty)",
        f"Estimated reading time: ~{reading_minutes} min",
    ]
    if preview_lines:
        out_lines.append("First lines:")
        for idx, pl in enumerate(preview_lines, 1):
            out_lines.append(f"  {idx}. {pl}")

    return {
        "ok": True,
        "mode": "summarize_stats",
        "output": "\n".join(out_lines),
        "word_count": word_count,
        "char_count": char_count,
        "line_count": line_count,
        "non_empty_lines": len(non_empty),
        "reading_time_minutes": reading_minutes,
        "preview_lines": preview_lines,
        "plain_summary": (
            f"{word_count} words, {char_count} characters, {line_count} lines "
            f"(~{reading_minutes} min read)."
        ),
    }


def _redact_secrets(text: str) -> dict[str, Any]:
    counts = {"token": 0, "email": 0, "card": 0, "phone": 0}
    out = text

    for pat in _TOKEN_PATTERNS:
        out, n = pat.subn("[REDACTED_TOKEN]", out)
        counts["token"] += n

    out, n_email = _EMAIL_RE.subn("[REDACTED_EMAIL]", out)
    counts["email"] += n_email

    def _replace_card(match: re.Match[str]) -> str:
        raw = match.group(0)
        digits = re.sub(r"\D", "", raw)
        if 13 <= len(digits) <= 19:
            counts["card"] += 1
            return "[REDACTED_CARD]"
        return raw

    out = _CARD_RE.sub(_replace_card, out)

    def _replace_phone(match: re.Match[str]) -> str:
        raw = match.group(0)
        digits = re.sub(r"\D", "", raw)
        if 7 <= len(digits) <= 15:
            counts["phone"] += 1
            return "[REDACTED_PHONE]"
        return raw

    out = _PHONE_RE.sub(_replace_phone, out)

    total = sum(counts.values())
    if total:
        parts = [f"{v} {k}" for k, v in counts.items() if v > 0]
        summary = f"Redacted {total} sensitive item(s) locally ({', '.join(parts)})."
    else:
        summary = "No emails, phone numbers, API tokens, or payment-card numbers detected."

    return {
        "ok": True,
        "mode": "redact_secrets",
        "output": out,
        "redactions": counts,
        "total_redactions": total,
        "plain_summary": summary,
    }


def transform_text(mode: str, text: str) -> dict[str, Any]:
    """Run one deterministic 100%-offline text transformation."""
    clean_mode = str(mode or "").strip().lower()
    if clean_mode not in VALID_MODES:
        return {
            "ok": False,
            "error": f"Unknown mode '{mode}'. Choose one of: {', '.join(VALID_MODES)}.",
        }
    if not isinstance(text, str):
        return {"ok": False, "error": "Text input must be a string."}
    if len(text) > MAX_TEXT_LENGTH:
        return {
            "ok": False,
            "error": f"Text is too long ({len(text)} chars). Maximum supported length is {MAX_TEXT_LENGTH} characters.",
        }

    if clean_mode == "clean_text":
        return _clean_text(text)
    if clean_mode == "extract_checklist":
        return _extract_checklist(text)
    if clean_mode == "summarize_stats":
        return _summarize_stats(text)
    return _redact_secrets(text)
