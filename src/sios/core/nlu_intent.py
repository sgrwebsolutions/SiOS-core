"""Offline Semantic & Fuzzy Intent Classifier for SiOS NLU (ADR 0133).

Upgrades rigid phrase matching to normalized token + synonym-family + fuzzy
weighted scoring so everyday natural phrasing works reliably offline:
  - "why is my laptop so slow lately" -> live_explainer / system_health
  - "I deleted my essay by accident, get it back" -> file_recovery
  - "my battery drains super fast and the fan is loud" -> power_startup
  - "my hard drive is almost full" -> storage_cleanup
  - "is anything spying on me?" -> privacy_receipt
"""

from __future__ import annotations

import difflib
import re
from typing import Any

_CONTRACTIONS: tuple[tuple[str, str], ...] = (
    ("don't", "do not"),
    ("doesn't", "does not"),
    ("didn't", "did not"),
    ("can't", "can not"),
    ("cannot", "can not"),
    ("won't", "will not"),
    ("isn't", "is not"),
    ("aren't", "are not"),
    ("wasn't", "was not"),
    ("i've", "i have"),
    ("i'm", "i am"),
    ("it's", "it is"),
    ("what's", "what is"),
    ("where's", "where is"),
    ("who's", "who is"),
    ("that's", "that is"),
    ("let's", "let us"),
)

# Explicit manual-mode / non-assistant requests must NEVER be hijacked by semantic fallback.
_MANUAL_EXCLUSION_RE = re.compile(
    r"\b(?:use\s+(?:the\s+)?(?:pc|computer|laptop)\s+manually|manual\s+mode|leave\s+me\s+alone|stop\s+helping|don't\s+help)\b",
    re.IGNORECASE,
)

# Each intent has:
# - strong_phrases: multi-word patterns giving a strong direct boost (+3.0)
# - concept_groups: list of (weight, frozenset_of_synonyms); matching >=1 token in a group adds weight
# - min_score: minimum score required to accept this intent
_INTENT_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": "file_recovery",
        "min_score": 2.5,
        "required_any": frozenset({"recover", "restore", "undelete", "undo", "back", "retrieve", "rescue", "untrash", "accident", "accidentally", "mistake", "oops", "lost", "missing", "gone"}),
        "strong_phrases": (
            "get it back",
            "bring it back",
            "get back",
            "bring back",
            "by accident",
            "accidentally deleted",
            "deleted by accident",
            "undelete",
            "recover my",
            "restore my",
            "lost my",
        ),
        "concept_groups": (
            (1.4, frozenset({"delete", "deleted", "deleting", "erase", "erased", "remove", "removed", "trash", "trashed", "lost", "missing", "gone", "accident", "accidentally", "mistake", "oops"})),
            (1.6, frozenset({"recover", "restore", "undelete", "undo", "back", "retrieve", "rescue", "untrash", "revert"})),
            (0.9, frozenset({"file", "files", "essay", "document", "doc", "docs", "photo", "photos", "picture", "pictures", "folder", "report", "note", "notes", "homework", "paper", "spreadsheet", "pdf", "video", "project", "draft"})),
        ),
    },
    {
        "id": "live_explainer",
        "min_score": 2.2,
        "strong_phrases": (
            "so slow",
            "running slow",
            "really slow",
            "super slow",
            "lagging",
            "sluggish",
            "freezing",
            "stuttering",
            "crawling",
            "bogged down",
            "eating ram",
            "eating cpu",
            "high cpu",
            "high memory",
            "what is using",
            "slowing down",
        ),
        "concept_groups": (
            (1.6, frozenset({"slow", "sluggish", "lag", "laggy", "lagging", "freeze", "freezing", "frozen", "stutter", "stuttering", "crawl", "crawling", "unresponsive", "hang", "hanging", "sloth"})),
            (1.1, frozenset({"laptop", "pc", "computer", "machine", "desktop", "system", "cpu", "ram", "memory", "processor", "lately", "today"})),
            (0.8, frozenset({"why", "what", "explain", "check", "running", "using", "hogging", "doing"})),
        ),
    },
    {
        "id": "power_startup",
        "min_score": 2.2,
        "strong_phrases": (
            "fan is loud",
            "fans are loud",
            "battery drain",
            "battery draining",
            "draining fast",
            "running hot",
            "getting hot",
            "too hot",
            "boot time",
            "takes forever to boot",
            "takes forever to start",
        ),
        "concept_groups": (
            (1.7, frozenset({"battery", "charge", "charging", "drain", "draining", "overheat", "overheating", "hot", "heat", "thermal", "temperature", "temp", "fan", "fans", "loud", "boot", "startup"})),
            (0.9, frozenset({"laptop", "pc", "computer", "fast", "quick", "quickly", "power", "energy", "plug", "unplugged", "life", "noisy"})),
        ),
    },
    {
        "id": "storage_cleanup",
        "min_score": 2.2,
        "strong_phrases": (
            "out of space",
            "disk full",
            "drive full",
            "hard drive full",
            "storage full",
            "almost full",
            "low on space",
            "free up space",
            "clean up",
            "empty trash",
            "clear cache",
        ),
        "concept_groups": (
            (1.5, frozenset({"disk", "drive", "storage", "space", "ssd", "hdd", "gigabytes", "gb", "junk", "cache", "clutter", "downloads"})),
            (1.3, frozenset({"full", "low", "clean", "cleanup", "free", "clear", "reclaim", "tidy", "empty", "bloat", "heavy"})),
        ),
    },
    {
        "id": "os_checkup",
        "min_score": 2.2,
        "strong_phrases": (
            "wifi broken",
            "wi-fi broken",
            "no internet",
            "internet broken",
            "internet down",
            "wifi not working",
            "check my computer",
            "how is my laptop",
            "is my pc okay",
            "is everything okay",
            "system check",
        ),
        "concept_groups": (
            (1.4, frozenset({"wifi", "internet", "network", "connection", "health", "checkup", "diagnostic", "diagnostics", "status", "okay", "healthy"})),
            (1.1, frozenset({"broken", "down", "working", "check", "laptop", "pc", "computer", "system", "issue", "problem", "wrong"})),
        ),
    },
    {
        "id": "privacy_receipt",
        "min_score": 2.2,
        "strong_phrases": (
            "spying on me",
            "tracking me",
            "sending my data",
            "am i private",
            "am i safe",
            "privacy check",
            "security check",
            "data leak",
        ),
        "concept_groups": (
            (1.6, frozenset({"privacy", "private", "spy", "spying", "track", "tracking", "telemetry", "tracker", "trackers", "leak", "leaking", "security", "secure", "safe"})),
            (0.9, frozenset({"check", "prove", "proof", "receipt", "verify", "audit", "data", "anything", "anyone", "me"})),
        ),
    },
    {
        "id": "trust_center",
        "min_score": 2.3,
        "strong_phrases": (
            "go offline",
            "offline lockdown",
            "cut the internet",
            "disconnect everything",
            "trust proof",
            "lock down",
        ),
        "concept_groups": (
            (1.6, frozenset({"lockdown", "offline", "disconnect", "airplane", "trust", "integrity", "tamper"})),
            (1.0, frozenset({"proof", "verify", "center", "mode", "everything", "network", "internet"})),
        ),
    },
    {
        "id": "personal_backup",
        "min_score": 2.2,
        "strong_phrases": (
            "back up my",
            "backup my",
            "save a copy",
            "protect my files",
            "restore backup",
            "my backups",
        ),
        "concept_groups": (
            (1.7, frozenset({"backup", "backups", "snapshot", "snapshots", "archive"})),
            (0.9, frozenset({"create", "make", "run", "list", "show", "verify", "restore", "files", "data", "safe"})),
        ),
    },
    {
        "id": "self_repair",
        "min_score": 2.2,
        "strong_phrases": (
            "fix my pc",
            "fix my laptop",
            "fix my computer",
            "something is broken",
            "repair my system",
            "self repair",
            "heal my pc",
        ),
        "concept_groups": (
            (1.6, frozenset({"repair", "fix", "heal", "corrupt", "corrupted", "broken", "glitch", "glitching"})),
            (1.0, frozenset({"pc", "laptop", "computer", "system", "os", "sios", "settings", "self"})),
        ),
    },
    {
        "id": "focus_start",
        "min_score": 2.2,
        "strong_phrases": (
            "do not disturb",
            "block distractions",
            "help me focus",
            "need to focus",
            "need to concentrate",
            "deep work",
            "study mode",
            "quiet mode",
        ),
        "concept_groups": (
            (1.6, frozenset({"focus", "concentrate", "concentration", "distraction", "distractions", "dnd", "pomodoro", "quiet", "silence"})),
            (0.9, frozenset({"mode", "start", "enable", "turn", "block", "notifications", "work", "study", "help"})),
        ),
    },
    {
        "id": "voice_comfort",
        "min_score": 2.2,
        "strong_phrases": (
            "read aloud",
            "daily brief",
            "morning brief",
            "bigger text",
            "larger text",
            "font too small",
            "hard to read",
            "eye strain",
            "high contrast",
            "reduce motion",
        ),
        "concept_groups": (
            (1.6, frozenset({"voice", "speak", "spoken", "aloud", "brief", "briefing", "font", "contrast", "accessibility", "comfort", "vision", "eyes"})),
            (0.9, frozenset({"read", "daily", "bigger", "larger", "small", "strain", "motion", "calm", "settings"})),
        ),
    },
    {
        "id": "app_concierge",
        "min_score": 2.2,
        "strong_phrases": (
            "can i play",
            "can i run",
            "want to play",
            "want to run",
            "install an app",
            "install software",
            "open an app",
        ),
        "concept_groups": (
            (1.4, frozenset({"play", "run", "launch", "install", "open", "compatible", "compatibility"})),
            (1.2, frozenset({"game", "games", "app", "apps", "program", "software", "steam", "windows", "exe"})),
        ),
    },
    {
        "id": "rewind_timeline",
        "min_score": 2.2,
        "strong_phrases": (
            "undo last",
            "undo my last",
            "what did i change",
            "revert changes",
            "go back in time",
            "rewind my pc",
        ),
        "concept_groups": (
            (1.6, frozenset({"undo", "rewind", "revert", "rollback", "timeline"})),
            (0.9, frozenset({"last", "change", "changes", "history", "recent", "action", "actions"})),
        ),
    },
    {
        "id": "duplicate_scan",
        "min_score": 2.2,
        "strong_phrases": (
            "duplicate files",
            "same file twice",
            "extra copies",
            "find duplicates",
        ),
        "concept_groups": (
            (1.8, frozenset({"duplicate", "duplicates", "dupes", "copies", "redundant"})),
            (0.8, frozenset({"files", "photos", "find", "scan", "check", "remove"})),
        ),
    },
    {
        "id": "device_helper",
        "min_score": 2.2,
        "strong_phrases": (
            "usb drive",
            "bluetooth headphones",
            "external monitor",
            "second screen",
            "connected devices",
        ),
        "concept_groups": (
            (1.6, frozenset({"usb", "bluetooth", "monitor", "monitors", "screen", "headphones", "speaker", "speakers", "keyboard", "mouse", "printer", "device", "devices", "peripheral"})),
            (0.8, frozenset({"connect", "connected", "plugged", "detect", "check", "audio", "display"})),
        ),
    },
)

# Precompute vocabulary for lightweight typo fuzzy matching
_ALL_VOCAB: tuple[str, ...] = tuple(
    sorted(
        {
            word
            for spec in _INTENT_SPECS
            for _w, group in spec["concept_groups"]
            for word in group
            if len(word) >= 4
        }
    )
)


def _normalize_text(text: str) -> str:
    low = str(text or "").strip().lower()
    for src, dst in _CONTRACTIONS:
        low = low.replace(src, dst)
    low = re.sub(r"[^a-z0-9\s\-_.]", " ", low)
    return re.sub(r"\s+", " ", low).strip()


def _tokenize_with_stems(norm: str) -> set[str]:
    raw_tokens = re.findall(r"[a-z0-9]+", norm)
    tokens: set[str] = set()
    for tok in raw_tokens:
        tokens.add(tok)
        if len(tok) > 4:
            if tok.endswith("ies"):
                tokens.add(tok[:-3] + "y")
            elif tok.endswith("ing") and len(tok) > 5:
                tokens.add(tok[:-3])
                tokens.add(tok[:-3] + "e")
            elif tok.endswith("ed") and len(tok) > 4:
                tokens.add(tok[:-2])
                tokens.add(tok[:-1])
            elif tok.endswith("s") and not tok.endswith("ss"):
                tokens.add(tok[:-1])
        # Typo tolerance for 4+ char words not already in vocab
        if len(tok) >= 4 and tok not in _ALL_VOCAB:
            near = difflib.get_close_matches(tok, _ALL_VOCAB, n=1, cutoff=0.84)
            if near:
                tokens.add(near[0])
    return tokens


def classify_semantic_intent(text: str) -> tuple[str | None, float]:
    """Return (capability_id, score) for an everyday natural-language sentence, or (None, 0.0)."""
    raw = str(text or "").strip()
    if not raw or _MANUAL_EXCLUSION_RE.search(raw):
        return None, 0.0
    norm = _normalize_text(raw)
    if not norm:
        return None, 0.0
    tokens = _tokenize_with_stems(norm)

    best_id: str | None = None
    best_score = 0.0
    for spec in _INTENT_SPECS:
        if spec["id"] == "privacy_receipt" and "ants" in tokens:
            continue
        req_any = spec.get("required_any")
        if req_any and not (tokens & req_any):
            continue
        score = 0.0
        for phrase in spec["strong_phrases"]:
            if phrase in norm:
                score += 2.5
                break
        for weight, group in spec["concept_groups"]:
            if tokens & group:
                score += float(weight)
        if score >= float(spec["min_score"]) and score > best_score:
            best_score = score
            best_id = str(spec["id"])
    return best_id, round(best_score, 3)
