"""Zero-Jargon Error Translator & Automatic Next-Step Recovery (ADR 0137).

Turns raw Python/Linux/HTTP errors into warm, plain-English explanations with
concrete next-step recovery actions while strictly scrubbing secrets, tokens,
passwords, absolute paths, and raw tracebacks.
"""

from __future__ import annotations

import errno
import json
import os
import re
import secrets
import socket
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

FRIENDLY_ERRORS_FILENAME = "friendly_errors.json"
MAX_FRIENDLY_ERRORS = 20

_SECRET_TOKEN_RE = re.compile(
    r"(?:"
    r"sk-[A-Za-z0-9_-]{8,}"
    r"|ghp_[A-Za-z0-9]{10,}"
    r"|gho_[A-Za-z0-9]{10,}"
    r"|github_pat_[A-Za-z0-9_]{10,}"
    r"|xox[baprs]-[A-Za-z0-9-]{8,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}"
    r")",
    flags=re.IGNORECASE,
)

_SECRET_KV_RE = re.compile(
    r"\b("
    r"password|passwd|pwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token"
    r"|auth[_-]?token|session[_-]?token|confirm[_-]?token|approval[_-]?token|private[_-]?key"
    r")\s*([:=])\s*([^\s,;\'\"\}\]\)]+)",
    flags=re.IGNORECASE,
)

_ABS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(?:home|Users|root|etc|var|tmp|opt|usr|srv|mnt|media|proc|sys)(?:/[^\s\'\"\)\],;:]+)+"
)

_SENSITIVE_NAME_RE = re.compile(
    r"(?:password|passwd|secret|credential|token|id_rsa|id_ed25519|\.env(?:\.|$)|\.pem$|\.key$|\.p12$|\.pfx$|shadow)",
    flags=re.IGNORECASE,
)

_TRACEBACK_LINE_RE = re.compile(
    r"(?:^Traceback \(most recent call last\):.*$|^\s*File \".*\", line \d+.*$)",
    flags=re.MULTILINE,
)

_ERROR_RULES: tuple[dict[str, Any], ...] = (
    {
        "code": "secret_file_blocked",
        "exc_types": (),
        "errnos": (),
        "keywords": (
            "blocked sensitive credential",
            "secret_path",
            "sensitive filename",
            "credential file",
            "is_secret_path",
            "refused sensitive",
            "sensitive file blocked",
        ),
        "human_message": "SiOS kept a private file safe and did not open it.",
        "why_it_happened": "Files that look like passwords, keys, or login secrets are automatically protected so nothing can read or leak them by mistake.",
        "suggested_actions": [
            {"label": "Review privacy protections", "capability": "privacy_receipt", "command": "sios privacy --receipt"},
        ],
    },
    {
        "code": "ssrf_blocked",
        "exc_types": (),
        "errnos": (),
        "keywords": (
            "blocked local/internal ssrf",
            "ssrf",
            "localtest.me",
            "unsafe local url",
            "blocked loopback",
            "private/internal address",
            "blocked internal",
        ),
        "human_message": "SiOS blocked an unsafe local web address.",
        "why_it_happened": "That link points to your own computer or private network, which SiOS blocks to keep local apps and settings safe.",
        "suggested_actions": [
            {"label": "Check Trust & Privacy settings", "capability": "trust_center", "command": "sios privacy --receipt"},
        ],
    },
    {
        "code": "approval_required",
        "exc_types": (),
        "errnos": (),
        "keywords": (
            "confirm_token",
            "approval_token",
            "approval denied",
            "approval required",
            "confirmation required",
            "invalid_session",
            "missing_token",
            "expired token",
            "unauthorized",
            "forbidden",
            "http_401",
            "http_403",
            "http 401",
            "http 403",
            "401",
            "403",
        ),
        "human_message": "SiOS paused because this step needs your quick confirmation first.",
        "why_it_happened": "Sensitive changes always wait for your direct approval, or the previous confirmation timed out for safety.",
        "suggested_actions": [
            {"label": "Review & confirm safely", "capability": "rewind_timeline", "command": "sios undo --preview"},
            {"label": "Run a quick self-check", "capability": "self_repair", "command": "sios self-repair"},
        ],
    },
    {
        "code": "file_not_found",
        "exc_types": (FileNotFoundError,),
        "errnos": (errno.ENOENT,),
        "keywords": (
            "filenotfounderror",
            "enoent",
            "no such file",
            "file not found",
            "cannot find the file",
            "does not exist",
            "not_found",
            "http_404",
            "http 404",
        ),
        "human_message": "SiOS couldn't find that file or item.",
        "why_it_happened": "It may have been moved, renamed, or deleted recently.",
        "suggested_actions": [
            {"label": "Undo or get a deleted file back", "capability": "file_recovery", "command": "sios undo --preview"},
            {"label": "Search your files", "capability": "human_finder", "command": "sios find"},
        ],
    },
    {
        "code": "permission_denied",
        "exc_types": (PermissionError,),
        "errnos": (errno.EACCES, errno.EPERM),
        "keywords": (
            "permissionerror",
            "eacces",
            "eperm",
            "permission denied",
            "operation not permitted",
            "access is denied",
        ),
        "human_message": "Your computer didn't allow access to that file or setting.",
        "why_it_happened": "That item is protected against accidental changes, or its folder permissions need a quick check.",
        "suggested_actions": [
            {"label": "Check & fix SiOS permissions", "capability": "self_repair", "command": "sios self-repair --preview"},
            {"label": "Review Trust Center", "capability": "trust_center", "command": "sios privacy --receipt"},
        ],
    },
    {
        "code": "disk_full",
        "exc_types": (),
        "errnos": (errno.ENOSPC,),
        "keywords": (
            "enospc",
            "no space left",
            "disk full",
            "not enough space",
            "storage full",
            "out of disk space",
        ),
        "human_message": "Your disk is running out of free space.",
        "why_it_happened": "There isn't enough room left to finish saving or creating that file.",
        "suggested_actions": [
            {"label": "Free up space safely", "capability": "storage_cleanup", "command": "sios clean --preview"},
            {"label": "Find duplicate files", "capability": "duplicate_scan", "command": "sios find"},
        ],
    },
    {
        "code": "read_only_filesystem",
        "exc_types": (),
        "errnos": (errno.EROFS,),
        "keywords": (
            "erofs",
            "read-only file system",
            "read only filesystem",
            "read-only filesystem",
            "write protected",
        ),
        "human_message": "This drive or USB stick is currently read-only.",
        "why_it_happened": "Files on it can be opened, but nothing can be changed or saved there right now.",
        "suggested_actions": [
            {"label": "Save a safe local backup instead", "capability": "personal_backup", "command": "sios backup --list"},
            {"label": "Run a quick self-check", "capability": "self_repair", "command": "sios self-repair"},
        ],
    },
    {
        "code": "port_in_use",
        "exc_types": (),
        "errnos": (errno.EADDRINUSE,),
        "keywords": (
            "eaddrinuse",
            "address already in use",
            "port already in use",
            "port is already in use",
        ),
        "human_message": "SiOS or another app is already using that local port.",
        "why_it_happened": "Another copy of SiOS may already be open on your computer.",
        "suggested_actions": [
            {"label": "Start SiOS on another port", "capability": "self_repair", "command": "sios web --port 8790"},
            {"label": "Check what your PC is doing", "capability": "live_explainer", "command": "sios explain"},
        ],
    },
    {
        "code": "local_ai_unavailable",
        "exc_types": (),
        "errnos": (),
        "keywords": (
            "ollama",
            "model not found",
            "no local model",
            "missing local ai",
            "llm offline",
            "11434",
            "pull model",
        ),
        "human_message": "Your local AI helper isn't running or has no model ready yet.",
        "why_it_happened": "SiOS still works for files, settings, and repairs without it, and can check which small model fits your PC.",
        "suggested_actions": [
            {"label": "Check which local AI fits your PC", "capability": "local_ai_advisor", "command": "sios ai-advisor"},
            {"label": "Check PC status offline", "capability": "live_explainer", "command": "sios explain"},
        ],
    },
    {
        "code": "offline_network",
        "exc_types": (ConnectionError, socket.gaierror),
        "errnos": (),
        "keywords": (
            "connectionerror",
            "urlerror",
            "gaierror",
            "name or service not known",
            "temporary failure in name resolution",
            "network is unreachable",
            "connection refused",
            "no internet",
            "offline",
            "dns",
            "failed to establish a new connection",
        ),
        "human_message": "Your computer looks offline right now.",
        "why_it_happened": "SiOS couldn't reach that web address, but all of your local SiOS tools still work completely offline.",
        "suggested_actions": [
            {"label": "Check PC & network status", "capability": "live_explainer", "command": "sios explain"},
            {"label": "Run a quick self-check", "capability": "self_repair", "command": "sios self-repair"},
        ],
    },
    {
        "code": "timeout",
        "exc_types": (TimeoutError, socket.timeout),
        "errnos": (errno.ETIMEDOUT,),
        "keywords": (
            "timeouterror",
            "timed out",
            "timeout expired",
            "deadline exceeded",
            "etimedout",
        ),
        "human_message": "That took longer than expected, so SiOS stopped waiting.",
        "why_it_happened": "Your computer or connection might be busy right now.",
        "suggested_actions": [
            {"label": "Check why your PC is busy", "capability": "live_explainer", "command": "sios explain"},
            {"label": "Switch to lightweight quiet mode", "capability": "power_startup", "command": "sios quickset quiet"},
        ],
    },
    {
        "code": "corrupt_settings",
        "exc_types": (json.JSONDecodeError,),
        "errnos": (),
        "keywords": (
            "jsondecodeerror",
            "expecting value",
            "corrupt json",
            "malformed json",
            "corrupted settings",
            "invalid json",
            "invalid_json",
        ),
        "human_message": "One of SiOS's local settings files got scrambled.",
        "why_it_happened": "This can happen if power was lost while saving. SiOS can safely set the damaged file aside and restore clean settings.",
        "suggested_actions": [
            {"label": "Run safe self-repair", "capability": "self_repair", "command": "sios self-repair --preview"},
            {"label": "Restore from a local backup", "capability": "personal_backup", "command": "sios backup --list"},
        ],
    },
    {
        "code": "missing_app_or_command",
        "exc_types": (ModuleNotFoundError,),
        "errnos": (),
        "keywords": (
            "command not found",
            "not installed",
            "no such program",
            "executable not found",
            "missing dependency",
            "modulenotfounderror",
        ),
        "human_message": "A program needed for that step isn't installed yet.",
        "why_it_happened": "SiOS can help you plan a safe install or use a built-in local tool instead.",
        "suggested_actions": [
            {"label": "Plan a safe app install", "capability": "app_concierge", "command": "sios apps"},
            {"label": "Run a quick self-check", "capability": "self_repair", "command": "sios self-repair"},
        ],
    },
    {
        "code": "invalid_input",
        "exc_types": (ValueError,),
        "errnos": (),
        "keywords": (
            "valueerror",
            "path traversal",
            "outside allowed",
            "invalid path",
            "invalid_action",
            "invalid input",
            "bad request",
            "invalid argument",
            "http_400",
            "http 400",
        ),
        "human_message": "SiOS couldn't use that input or location as written.",
        "why_it_happened": "Some details were missing, formatted unexpectedly, or pointed outside your safe user folders.",
        "suggested_actions": [
            {"label": "Search your safe folders", "capability": "human_finder", "command": "sios find"},
            {"label": "Run a quick self-check", "capability": "self_repair", "command": "sios self-repair"},
        ],
    },
)

_FALLBACK_RULE: dict[str, Any] = {
    "code": "unexpected_error",
    "human_message": "Something unexpected got in the way, so SiOS stopped safely.",
    "why_it_happened": "Your files were not harmed. A quick self-check can usually spot what needs attention.",
    "suggested_actions": [
        {"label": "Run a quick self-check", "capability": "self_repair", "command": "sios self-repair"},
        {"label": "Undo last change", "capability": "rewind_timeline", "command": "sios undo --preview"},
    ],
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_home(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home).expanduser().resolve()
    env_home = os.environ.get("SIOS_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    from sios.paths import sios_home as default_sios_home

    return default_sios_home().resolve()


def _replace_path(match: re.Match[str]) -> str:
    raw = match.group(0)
    base = os.path.basename(raw.rstrip("/"))
    if not base or _SENSITIVE_NAME_RE.search(base):
        return "<private-file>"
    return base


def scrub_error_text(raw: str, *, max_len: int = 240) -> str:
    """Remove secrets, tokens, passwords, tracebacks, and full filesystem paths."""
    text = str(raw or "")
    text = _TRACEBACK_LINE_RE.sub("", text)
    text = _SECRET_TOKEN_RE.sub("<redacted>", text)
    text = _SECRET_KV_RE.sub(r"\1\2<redacted>", text)
    text = _ABS_PATH_RE.sub(_replace_path, text)
    text = " ".join(text.split()).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _materialize_rule(rule: dict[str, Any]) -> dict[str, Any]:
    return {
        "code": str(rule["code"]),
        "human_message": str(rule["human_message"]),
        "why_it_happened": str(rule["why_it_happened"]),
        "suggested_actions": [dict(a) for a in rule["suggested_actions"]],
        "recoverable": True,
    }


def _classify_exception(
    exc: BaseException | None,
    low: str,
    ctx_low: str,
) -> dict[str, Any]:
    err_no = getattr(exc, "errno", None) if isinstance(exc, OSError) else None
    combined = f"{low} {ctx_low}".strip()
    for rule in _ERROR_RULES:
        exc_types = rule["exc_types"]
        if exc is not None and exc_types and isinstance(exc, exc_types):
            return _materialize_rule(rule)
        if err_no is not None and err_no in rule["errnos"]:
            return _materialize_rule(rule)
        if any(k in combined for k in rule["keywords"]):
            return _materialize_rule(rule)
    return _materialize_rule(_FALLBACK_RULE)


def translate_error(exc_or_msg: Any, context: str = "") -> dict[str, Any]:
    """Translate any exception or error string into warm, zero-jargon English."""
    exc: BaseException | None = exc_or_msg if isinstance(exc_or_msg, BaseException) else None
    raw_msg = f"{type(exc).__name__}: {exc}" if exc is not None else str(exc_or_msg or "")
    low = raw_msg.lower()
    ctx_clean = scrub_error_text(context, max_len=120) if context else ""
    result = _classify_exception(exc, low, ctx_clean.lower())
    if ctx_clean:
        result["context"] = ctx_clean
    return result


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    encoded = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, encoded)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _read_journal(base: Path) -> list[dict[str, Any]]:
    path = base / FRIENDLY_ERRORS_FILENAME
    if not path.is_file() or path.is_symlink():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, dict):
        return []
    entries = raw.get("entries")
    if not isinstance(entries, list):
        return []
    return [item for item in entries if isinstance(item, dict)]


def record_friendly_error(
    exc_or_msg: Any,
    *,
    context: str = "",
    source: str = "",
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Translate an error and append a scrubbed entry to SIOS_HOME/friendly_errors.json."""
    translated = translate_error(exc_or_msg, context=context)
    entry: dict[str, Any] = {
        "timestamp": _utc_now_iso(),
        "code": translated["code"],
        "source": scrub_error_text(source, max_len=64) if source else "sios",
        "context": translated.get("context", ""),
        "human_message": translated["human_message"],
        "why_it_happened": translated["why_it_happened"],
        "suggested_actions": translated["suggested_actions"],
        "recoverable": bool(translated["recoverable"]),
    }
    try:
        base = _resolve_home(sios_home)
        entries = _read_journal(base)
        entries.append(entry)
        entries = entries[-MAX_FRIENDLY_ERRORS:]
        _atomic_write_json(
            base / FRIENDLY_ERRORS_FILENAME,
            {
                "schema_version": 1,
                "updated_at": entry["timestamp"],
                "entries": entries,
            },
        )
    except OSError:
        pass
    return translated


def get_recent_friendly_errors(
    limit: int = 5,
    *,
    sios_home: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Return up to `limit` most-recent scrubbed friendly error entries (newest first)."""
    capped = max(1, min(int(limit or 5), MAX_FRIENDLY_ERRORS))
    try:
        base = _resolve_home(sios_home)
        entries = _read_journal(base)
    except OSError:
        return []
    return list(reversed(entries[-capped:]))
