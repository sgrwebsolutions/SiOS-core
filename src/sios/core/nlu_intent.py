"""Offline Semantic & Fuzzy Intent Classifier for SiOS NLU (ADR 0133, expanded in ADR 0135).

Upgrades rigid phrase matching to normalized token + synonym-family + cached fuzzy
typo scoring so everyday natural phrasing works reliably offline at < 1 ms median:
  - "why is my laptop so slow lately" / "my laptop is crawling today" -> live_explainer
  - "I deleted my essay by accident, get it back" / "accidntally delted my esay" -> file_recovery
  - "I messed up my report, put the old version back" -> file_recovery
  - "undo what I just did" / "put everything back how it was" -> rewind_timeline
  - "wifi keeps dropping" -> os_checkup
  - "make my screen easier to read" -> voice_comfort
  - "open VLC for me" -> app_concierge
  - "save a copy of my setup" -> personal_backup
  - "something broke, fix it" -> self_repair
  - "switch to normal desktop mode" -> smart_home_hub (and workspace_mode in chat_router)
"""

from __future__ import annotations

from functools import lru_cache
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
    ("yesterday's", "yesterday"),
    ("today's", "today"),
)

# Each intent has:
# - strong_phrases: multi-word patterns giving a strong direct boost (+2.5)
# - concept_groups: list of (weight, frozenset_of_synonyms); matching >=1 token in a group adds weight
# - min_score: minimum score required to accept this intent
_INTENT_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": "file_recovery",
        "min_score": 2.4,
        "required_any": frozenset(
            {
                "recover", "restore", "undelete", "undo", "back", "retrieve", "rescue",
                "untrash", "accident", "accidentally", "mistake", "oops", "lost",
                "missing", "gone", "messed", "overwrote", "overwritten", "version",
                "where", "trashed", "deleted", "erased",
            }
        ),
        "strong_phrases": (
            "get it back",
            "bring it back",
            "get back",
            "bring back",
            "put the old version back",
            "old version",
            "previous version",
            "earlier version",
            "by accident",
            "accidentally deleted",
            "accidentally trashed",
            "deleted by accident",
            "undelete",
            "recover my",
            "restore my",
            "lost my",
            "where did my",
            "messed up my",
            "overwrote my",
        ),
        "concept_groups": (
            (1.4, frozenset({"delete", "deleted", "deleting", "erase", "erased", "remove", "removed", "trash", "trashed", "lost", "missing", "gone", "accident", "accidentally", "mistake", "oops", "messed", "overwrote", "overwritten", "overwrite", "renamed", "moved"})),
            (1.6, frozenset({"recover", "restore", "undelete", "undo", "back", "retrieve", "rescue", "untrash", "revert", "version", "yesterday", "where"})),
            (1.0, frozenset({"file", "files", "essay", "document", "doc", "docs", "photo", "photos", "picture", "pictures", "folder", "report", "note", "notes", "homework", "paper", "spreadsheet", "pdf", "video", "project", "draft", "presentation", "slides", "budget", "xlsx", "docx", "txt"})),
        ),
    },
    {
        "id": "rewind_timeline",
        "min_score": 2.2,
        "strong_phrases": (
            "undo last",
            "undo my last",
            "undo what i just did",
            "what i just did",
            "revert my last",
            "revert last",
            "put everything back",
            "how it was",
            "what did i change",
            "revert changes",
            "go back in time",
            "rewind my pc",
            "undo everything",
        ),
        "concept_groups": (
            (1.6, frozenset({"undo", "rewind", "revert", "rollback", "timeline"})),
            (0.9, frozenset({"last", "change", "changes", "history", "recent", "action", "actions", "everything", "just", "did", "back"})),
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
            "feels slow",
            "acting slow",
        ),
        "concept_groups": (
            (1.6, frozenset({"slow", "sluggish", "lag", "laggy", "lagging", "freeze", "freezing", "frozen", "stutter", "stuttering", "crawl", "crawling", "unresponsive", "hang", "hanging", "sloth", "choppy"})),
            (1.1, frozenset({"laptop", "pc", "computer", "machine", "desktop", "system", "cpu", "ram", "memory", "processor", "lately", "today", "running"})),
            (0.8, frozenset({"why", "what", "explain", "check", "running", "using", "hogging", "doing"})),
        ),
    },
    {
        "id": "power_startup",
        "min_score": 2.2,
        "strong_phrases": (
            "fan is loud",
            "fans are loud",
            "fan noise",
            "battery drain",
            "battery draining",
            "draining fast",
            "dies so fast",
            "running hot",
            "getting hot",
            "too hot",
            "boot time",
            "takes forever to boot",
            "takes forever to start",
            "save battery",
        ),
        "concept_groups": (
            (1.7, frozenset({"battery", "charge", "charging", "drain", "draining", "overheat", "overheating", "hot", "heat", "thermal", "temperature", "temp", "fan", "fans", "loud", "boot", "startup"})),
            (0.9, frozenset({"laptop", "pc", "computer", "fast", "quick", "quickly", "power", "energy", "plug", "unplugged", "life", "noisy", "dies", "dying", "save"})),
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
            "running out of space",
        ),
        "concept_groups": (
            (1.5, frozenset({"disk", "drive", "storage", "space", "ssd", "hdd", "gigabytes", "gb", "junk", "cache", "clutter", "downloads"})),
            (1.3, frozenset({"full", "low", "clean", "cleanup", "free", "clear", "reclaim", "tidy", "empty", "bloat", "heavy", "almost"})),
        ),
    },
    {
        "id": "os_checkup",
        "min_score": 2.2,
        "strong_phrases": (
            "wifi broken",
            "wi-fi broken",
            "wifi keeps dropping",
            "wi-fi keeps dropping",
            "keeps dropping",
            "no internet",
            "internet broken",
            "internet down",
            "wifi not working",
            "wifi is slow",
            "check my computer",
            "how is my laptop",
            "is my pc okay",
            "is everything okay",
            "system check",
        ),
        "concept_groups": (
            (1.5, frozenset({"wifi", "internet", "network", "connection", "health", "checkup", "diagnostic", "diagnostics", "status", "okay", "healthy"})),
            (1.1, frozenset({"broken", "down", "working", "dropping", "drops", "disconnecting", "unstable", "check", "laptop", "pc", "computer", "system", "issue", "problem", "wrong"})),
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
            "nothing left my pc",
            "phone home",
            "weekly privacy receipt",
            "prove my privacy",
            "verify my privacy receipt",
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
            "turn off internet",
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
            "copy of my setup",
            "copy of my settings",
        ),
        "concept_groups": (
            (1.7, frozenset({"backup", "backups", "snapshot", "snapshots", "archive"})),
            (0.9, frozenset({"create", "make", "run", "list", "show", "verify", "restore", "files", "data", "safe", "setup", "settings", "copy"})),
        ),
    },
    {
        "id": "hardware_preflight",
        "min_score": 2.1,
        "strong_phrases": (
            "will sios work on my laptop",
            "will sios work on my pc",
            "will sios work on my computer",
            "can i dual boot",
            "dual boot with windows",
            "dual-boot with windows",
            "check my hardware before installing",
            "is my pc ready for sios",
            "is my laptop ready for sios",
            "hardware preflight",
            "hardware pre-flight",
            "can my laptop run sios",
            "can my pc run sios",
            "ready to install sios",
            "will it work on my mac",
            "apple silicon",
            "check bitlocker",
            "check secure boot",
        ),
        "concept_groups": (
            (1.6, frozenset({"preflight", "dual", "dualboot", "bitlocker", "uefi", "bios", "bootloader", "compatible", "compatibility"})),
            (1.1, frozenset({"install", "installing", "boot", "windows", "laptop", "hardware", "mac", "ready", "sios", "work", "pc", "nvidia", "broadcom"})),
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
            "something broke",
            "what went wrong",
            "why did it fail",
            "fix it",
            "repair my system",
            "self repair",
            "heal my pc",
            "stopped working",
        ),
        "concept_groups": (
            (1.6, frozenset({"repair", "fix", "heal", "corrupt", "corrupted", "broken", "broke", "glitch", "glitching"})),
            (1.0, frozenset({"pc", "laptop", "computer", "system", "os", "sios", "settings", "self", "something", "it"})),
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
            "mute notifications",
        ),
        "concept_groups": (
            (1.6, frozenset({"focus", "concentrate", "concentration", "distraction", "distractions", "dnd", "pomodoro", "quiet", "silence"})),
            (0.9, frozenset({"mode", "start", "enable", "turn", "block", "notifications", "work", "study", "help", "mute"})),
        ),
    },
    {
        "id": "mode_bridge",
        "min_score": 2.2,
        "strong_phrases": (
            "use the pc manually",
            "use the computer manually",
            "use the laptop manually",
            "switch to manual mode",
            "switch to hybrid mode",
            "switch to talk mode",
            "back to talk mode",
            "back to breath",
            "manual mode",
            "hybrid mode",
            "talk mode",
            "leave me alone",
            "leave me alone for now",
            "what i am stuck on",
            "see what i am stuck on",
            "am i stuck",
            "need a hand",
        ),
        "concept_groups": (
            (1.6, frozenset({"manual", "manually", "hybrid", "talk", "breath", "alone", "stuck"})),
            (1.0, frozenset({"mode", "switch", "back", "leave", "hand", "quiet", "helper", "pc"})),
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
            "easier to read",
            "easier on my eyes",
            "eye strain",
            "high contrast",
            "reduce motion",
            "speak to me",
        ),
        "concept_groups": (
            (1.6, frozenset({"voice", "speak", "spoken", "aloud", "brief", "briefing", "font", "contrast", "accessibility", "comfort", "vision", "eyes", "text"})),
            (0.9, frozenset({"read", "easier", "daily", "bigger", "larger", "small", "strain", "motion", "calm", "settings", "screen"})),
        ),
    },
    {
        "id": "offline_catchup",
        "min_score": 2.2,
        "strong_phrases": (
            "offline catch up",
            "offline catch-up",
            "offline catch-up plan",
            "what did i queue offline",
            "weeks offline",
            "catch-up queue",
            "catch up queue",
            "show my offline queue",
        ),
        "concept_groups": (
            (1.6, frozenset({"catchup", "catch-up", "queue", "queued", "deferred"})),
            (1.1, frozenset({"offline", "plan", "weeks", "reconnect", "online", "pending"})),
        ),
    },
    {
        "id": "continuity_resume",
        "min_score": 2.2,
        "strong_phrases": (
            "pick up where i left off",
            "pick up where we left off",
            "continue where i left off",
            "where i left off",
            "what was i doing",
            "what was i working on",
            "resume my work",
            "resume my last session",
            "recent work summary",
        ),
        "concept_groups": (
            (1.6, frozenset({"resume", "continuity", "left", "off", "working"})),
            (1.1, frozenset({"pick", "continue", "session", "recent", "work", "doing"})),
        ),
    },
    {
        "id": "continuity_adaptation",
        "min_score": 2.2,
        "strong_phrases": (
            "what have you learned about me",
            "what did you learn about me",
            "show my 7-day rhythm",
            "show my 7 day rhythm",
            "my 7-day rhythm",
            "my local adaptation",
            "what traits have you learned",
            "forget what you learned about me",
        ),
        "concept_groups": (
            (1.7, frozenset({"rhythm", "adaptation", "traits", "learned"})),
            (1.0, frozenset({"about", "me", "local", "preferences", "patterns", "7-day", "week"})),
        ),
    },
    {
        "id": "open_anything",
        "min_score": 2.2,
        "strong_phrases": (
            "open anything",
            "open setup.exe",
            "run setup.exe",
            "how do i run this dmg",
            "how do i open a dmg",
            "how do i open this dmg",
            "open my appimage",
            "run my appimage",
            "open this exe",
            "open this dmg",
            "open this msi",
            "open this deb",
            "plan how to open",
        ),
        "concept_groups": (
            (1.6, frozenset({"dmg", "pkg", "msi", "appimage", "deb", "rpm", "flatpakref", "setup.exe"})),
            (1.1, frozenset({"open", "run", "install", "launch", "extract", "file", "installer", "anything", "exe"})),
        ),
    },
    {
        "id": "boot_safety_sentinel",
        "min_score": 2.2,
        "strong_phrases": (
            "check boot safety",
            "boot safety check",
            "boot safety sentinel",
            "am i safe to reboot",
            "safe to reboot",
            "show self-improvement audit log",
            "self-improvement audit log",
            "self improvement audit log",
            "verify improvement ledger",
            "improvement audit ledger",
        ),
        "concept_groups": (
            (1.4, frozenset({"boot", "reboot", "sentinel", "ledger", "audit"})),
            (1.2, frozenset({"safety", "safe", "improvement", "verify", "chain", "log"})),
        ),
    },
    {
        "id": "old_os_migration",
        "min_score": 2.2,
        "strong_phrases": (
            "import files from my old os",
            "import from my old os",
            "bring my windows files over",
            "bring my mac files over",
            "bring my linux files over",
            "skip old os import",
            "skip migration",
            "old os migration",
            "old os import",
        ),
        "concept_groups": (
            (1.4, frozenset({"migrate", "migration", "import", "bring", "skip"})),
            (1.2, frozenset({"old", "windows", "macos", "drive", "os", "files"})),
        ),
    },
    {
        "id": "model_lifecycle_transfer",
        "min_score": 2.2,
        "strong_phrases": (
            "best local model for my pc",
            "best local ai for my pc",
            "upgrade my local ai",
            "upgrade my local model",
            "transfer my ai knowledge",
            "transfer my local knowledge",
            "knowledge transfer bundle",
            "local model lifecycle",
        ),
        "concept_groups": (
            (1.3, frozenset({"model", "ai", "brain", "qwen", "llm"})),
            (1.2, frozenset({"upgrade", "transfer", "bundle", "headroom", "lifecycle", "swap"})),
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
            "launch an app",
            "ask for an app",
            "ask for a game",
            "edit a video",
            "edit photos",
            "make music",
            "record my screen",
            "stream games",
            "code a website",
            "write a document",
        ),
        "concept_groups": (
            (1.4, frozenset({"play", "run", "launch", "install", "open", "compatible", "compatibility"})),
            (1.2, frozenset({"game", "games", "app", "apps", "program", "software", "steam", "windows", "exe", "vlc", "firefox", "chrome", "chromium", "spotify", "discord", "gimp", "blender", "libreoffice", "obs", "vscode"})),
        ),
    },
    {
        "id": "smart_home_hub",
        "min_score": 2.2,
        "strong_phrases": (
            "normal desktop mode",
            "normal mode",
            "desktop mode",
            "today hub",
            "what should i do today",
            "switch to normal",
        ),
        "concept_groups": (
            (1.5, frozenset({"desktop", "normal", "hub", "today", "workspace", "hybrid"})),
            (1.0, frozenset({"mode", "switch", "change", "standard", "regular", "back"})),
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
            "double files",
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
            "my printer",
        ),
        "concept_groups": (
            (1.6, frozenset({"usb", "bluetooth", "monitor", "monitors", "headphones", "speaker", "speakers", "keyboard", "mouse", "printer", "device", "devices", "peripheral", "webcam", "microphone"})),
            (0.8, frozenset({"connect", "connected", "plugged", "detect", "check", "audio", "display", "screen"})),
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
_ALL_VOCAB_SET: frozenset[str] = frozenset(_ALL_VOCAB)

# Common short 3-letter typo fixes (too short for fuzzy matching without false positives)
_SHORT_TYPO_MAP: dict[str, str] = {
    "slw": "slow",
    "fst": "fast",
    "del": "delete",
    "rec": "recover",
    "und": "undo",
}


@lru_cache(maxsize=512)
def _fuzzy_vocab_match(tok: str) -> str | None:
    """Cached fuzzy match for a single 4+ char token against the intent vocabulary."""
    import difflib

    near = difflib.get_close_matches(tok, _ALL_VOCAB, n=1, cutoff=0.80)
    if near and abs(len(near[0]) - len(tok)) <= 2:
        return near[0]
    return None


def _normalize_text(text: str) -> str:
    from sios.core.text_norm import fold_accents

    low = fold_accents(str(text or "").strip()).lower()
    for src, dst in _CONTRACTIONS:
        low = low.replace(src, dst)
    low = re.sub(r"[^a-z0-9а-я\s\-_.]", " ", low)
    low = re.sub(r"\s+", " ", low).strip()
    return low


def _tokenize_with_stems(norm: str) -> set[str]:
    raw_tokens = re.findall(r"[a-z0-9а-я]+", norm)
    tokens: set[str] = set()
    for tok in raw_tokens:
        tokens.add(tok)
        if tok in _SHORT_TYPO_MAP:
            tokens.add(_SHORT_TYPO_MAP[tok])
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
        if len(tok) >= 4 and tok not in _ALL_VOCAB_SET:
            matched = _fuzzy_vocab_match(tok)
            if matched:
                tokens.add(matched)
    return tokens


def classify_semantic_intent(text: str) -> tuple[str | None, float]:
    """Return (capability_id, score) for an everyday natural-language sentence, or (None, 0.0)."""
    raw = str(text or "").strip()
    if not raw:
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
        if spec["id"] == "app_concierge" and re.search(r"\.(?:dmg|pkg|msi|deb|rpm|appimage|flatpak|snap)\b", raw, re.IGNORECASE):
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
