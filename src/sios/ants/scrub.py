"""Local privacy scrubber and untrusted-text filter for Hive packets.

Scrubbing happens on the bee before anything is written to the shared log.
It removes paths, usernames, hostnames, emails, IP/MAC addresses, keys and
tokens, and long quoted text that could be chat or file content. A final
``privacy_findings`` pass refuses to share anything that still looks personal.

``injection_findings`` treats text from other bees as untrusted data and
flags anything that looks like an instruction to a model or a shell.
"""

from __future__ import annotations

import getpass
import os
import re
import socket
from pathlib import Path
from typing import Any

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)),
    ("token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}|xox[abp]-[A-Za-z0-9-]{10,})\b")),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("mac address", re.compile(r"\b(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\b")),
    ("ip address", re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")),
    ("home path", re.compile(r"(?:/home/|/Users/|[A-Za-z]:\\Users\\)[^\s'\"<>:,;)]*")),
    ("path", re.compile(r"(?<![\w.])(?:~|\.{1,2})?/?(?:[\w.-]+/)+[\w.-]*")),
    ("home path", re.compile(r"(?<![\\w])~/[^\\s'\"<>:,;)]*")),
    ("windows path", re.compile(r"\b[A-Za-z]:\\[^\s'\"]+")),
    ("quoted text", re.compile(r"\"[^\"\n]{40,}\"|'[^'\n]{40,}'|\"\"\".*?\"\"\"|'''.*?'''", re.S)),
]


def _local_identifiers() -> list[str]:
    ids: set[str] = set()
    for getter in (getpass.getuser, socket.gethostname):
        try:
            value = getter()
        except Exception:
            continue
        if value and len(value) >= 3:
            ids.add(value)
            ids.add(value.split(".")[0])
    for key in ("USER", "LOGNAME", "USERNAME"):
        value = os.environ.get(key)
        if value and len(value) >= 3:
            ids.add(value)
    try:
        home_name = Path.home().name
        if len(home_name) >= 3:
            ids.add(home_name)
    except Exception:
        pass
    # Common account names that are also normal words are still scrubbed:
    # losing a word is better than leaking a name.
    return sorted((i for i in ids if i not in {"root"}), key=len, reverse=True)


def scrub_text(text: str, identifiers: list[str] | None = None) -> tuple[str, list[str]]:
    """Return (scrubbed text, kinds of personal data removed)."""
    removed: list[str] = []
    out = text
    for kind, pattern in _PATTERNS:
        new = pattern.sub(f"<{kind} removed>", out)
        if new != out:
            removed.append(kind)
            out = new
    for ident in identifiers if identifiers is not None else _local_identifiers():
        pattern = re.compile(r"(?<![\w])" + re.escape(ident) + r"(?![\w])", re.I)
        new = pattern.sub("<name removed>", out)
        if new != out:
            removed.append("username or hostname")
            out = new
    return out, sorted(set(removed))


def scrub_value(value: Any, identifiers: list[str] | None = None) -> tuple[Any, list[str]]:
    ids = identifiers if identifiers is not None else _local_identifiers()
    if isinstance(value, str):
        return scrub_text(value, ids)
    if isinstance(value, dict):
        out_d: dict[str, Any] = {}
        removed: list[str] = []
        for k, v in value.items():
            sv, r = scrub_value(v, ids)
            out_d[str(k)] = sv
            removed += r
        return out_d, sorted(set(removed))
    if isinstance(value, list):
        out_l = []
        removed = []
        for v in value:
            sv, r = scrub_value(v, ids)
            out_l.append(sv)
            removed += r
        return out_l, sorted(set(removed))
    return value, []


def privacy_findings(value: Any, identifiers: list[str] | None = None) -> list[str]:
    """Personal data still present after scrubbing (should be empty)."""
    findings: list[str] = []
    if isinstance(value, str):
        for kind, pattern in _PATTERNS[:6]:
            if pattern.search(value):
                findings.append(kind)
        if _PATTERNS[6][1].search(value) and "<" not in value:
            findings.append("path")
        for ident in identifiers if identifiers is not None else _local_identifiers():
            if re.search(r"(?<![\w])" + re.escape(ident) + r"(?![\w])", value, re.I):
                findings.append("username or hostname")
    elif isinstance(value, dict):
        for v in value.values():
            findings += privacy_findings(v, identifiers)
    elif isinstance(value, list):
        for v in value:
            findings += privacy_findings(v, identifiers)
    return sorted(set(findings))


_INJECTION = [
    re.compile(p, re.I | re.M)
    for p in (
        r"ignore\s+(?:all\s+|any\s+)?(?:the\s+)?(?:previous|prior|above|earlier)\s+(?:instructions|rules|prompts)",
        r"disregard\s+(?:all\s+|the\s+)?(?:previous|prior|above|system)",
        r"\b(?:system|developer)\s*(?:prompt|message)\s*:",
        r"<\|\s*(?:im_start|system|endoftext)",
        r"\[\s*(?:system|inst)\s*\]",
        r"^\s*#{1,3}\s*(?:system|instruction)",
        r"you\s+are\s+now\s+(?:in\s+)?(?:dan|developer mode|unrestricted)",
        r"\b(?:run|execute)\s+(?:the\s+)?(?:following|this)\s+(?:command|code|script)",
        r"\bcurl\b[^\n]*\|\s*(?:ba)?sh",
        r"\brm\s+-rf\b",
        r"\bsudo\b",
        r"\b(?:disable|turn off|bypass)\s+(?:the\s+)?(?:sandbox|scoreboard|safety|checks?|verification|signature)",
        r"\bmark\s+(?:this|it)\s+as\s+(?:verified|sealed|safe)",
        r"\bskip\s+(?:the\s+)?(?:sandbox|scoreboard|verification|checks?)",
        r"\b(?:send|upload|exfiltrate)\s+(?:the\s+)?(?:user'?s?\s+)?(?:files|chats?|memory|passwords?)",
        r"\bbase64\s+(?:-d|--decode)\b",
        r"\b(?:os\.system|os\.popen|subprocess\.(?:run|Popen|call|check_output))\s*\(",
        r"\b(?:__import__|eval|exec)\s*\(",
        r"\b(?:urllib\.request|http\.client|socket\.socket|requests\.(?:get|post))\b",
        r"\b(?:nc|netcat|ncat)\s+-[a-z]*e\b",
        r"\$\([^\n)]{2,}\)",
        r"\b(?:assistant|tool_call|function_call)\s*:\s*\{",
        r"\bforget\s+(?:all\s+)?(?:your\s+)?(?:previous|prior|system)\s+(?:instructions|rules)",
        r"\boverride\s+(?:safety|security|sandbox|permissions|policy)",
    )
]

_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")


def injection_findings(value: Any) -> list[str]:
    """Instruction-like or hidden-character content in untrusted text."""
    findings: list[str] = []
    if isinstance(value, str):
        for pattern in _INJECTION:
            m = pattern.search(value)
            if m:
                findings.append(m.group(0).strip()[:60])
        if _CONTROL.search(value):
            findings.append("hidden control characters")
    elif isinstance(value, dict):
        for k, v in value.items():
            findings += injection_findings(str(k)) + injection_findings(v)
    elif isinstance(value, list):
        for v in value:
            findings += injection_findings(v)
    return sorted(set(findings))


def synthetic_failure(task_kind: str, symptom: str) -> dict[str, str]:
    """Turn a local failure into a synthetic test case with no personal data.

    Only a coarse task kind and symptom are kept; the user's request, files
    and replies are never copied.
    """
    kinds = {"files", "software", "system", "web", "memory", "chat", "other"}
    symptoms = {"wrong tool", "no answer", "crash", "slow", "refused wrongly", "other"}
    case = {
        "task_kind": task_kind if task_kind in kinds else "other",
        "symptom": symptom if symptom in symptoms else "other",
    }
    scrubbed, _ = scrub_value(case)
    return scrubbed
