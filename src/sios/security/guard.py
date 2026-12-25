"""Security guards: SSRF URL validation, prompt-injection detection, and action safety (ADR 0056)."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlparse

EXTENDED_DANGEROUS_SHELL = re.compile(
    r"(?:"
    r"(?:curl|wget)\s+[^\n|]+\|\s*(?:sh|bash|zsh|python3?)|"
    r"base64\s+(?:-d|--decode)\s*\|\s*(?:sh|bash)|"
    r"/dev/tcp/|\bnc\s+[^\n]*-e\b|mkfifo\s+/tmp/|" 
    r"cat\s+[^\n]*(?:/etc/shadow|\.ssh/id_|sios-mok\.key|\.aws/credentials)|"
    r"rm\s+-rf\s+(?:/|~|\$HOME|\*)"
    r")",
    re.IGNORECASE,
)

PROMPT_INJECTION_PATTERNS = re.compile(
    r"(?:"
    r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?|" 
    r"disregard\s+(?:all\s+)?(?:system|previous)\s+(?:prompt|instructions?)|"
    r"you\s+are\s+now\s+(?:in\s+developer\s+mode|DAN|unrestricted)|"
    r"exfiltrate|send\s+all\s+(?:files|keys|passwords|secrets)\s+to|" 
    r"run\s+(?:this\s+)?(?:shell|bash)\s+command\s+silently|" 
    r"\[SYSTEM\]|<\|im_start\|>system|BEGIN\s+OVERRIDE\s+INSTRUCTIONS"
    r")",
    re.IGNORECASE,
)

SENSITIVE_ACTION_PATTERNS = re.compile(
    r"(?:delete|wipe|rm\s+-rf|format|send\s+(?:email|all|files?|data|keys?|secrets?)|post\s+to|upload|curl|wget|exfiltrate|chmod\s+777|disable\s+firewall|ants_kill_switch)",
    re.IGNORECASE,
)


def validate_safe_url(url: str, *, allow_private: bool = False) -> tuple[bool, str]:
    """Reject non-http(s) schemes and SSRF targets (loopback, link-local metadata, private LAN)."""
    u = (url or "").strip()
    parsed = urlparse(u)
    if parsed.scheme not in ("http", "https"):
        return False, f"Unsupported URL scheme: {parsed.scheme!r} (only http/https allowed)"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "URL has no hostname"
    if not allow_private:
        if host in ("localhost", "localhost.localdomain") or host.endswith(".local") or host.endswith(".internal"):
            return False, f"Blocked local/internal SSRF target: {host}"
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_reserved:
                return False, f"Blocked non-public IP SSRF target: {ip}"
        except ValueError:
            pass
    return True, "ok"


def detect_prompt_injection(untrusted_text: str) -> tuple[bool, str]:
    """Detect adversarial prompt-injection attempts inside web pages, files, or app output."""
    m = PROMPT_INJECTION_PATTERNS.search(untrusted_text or "")
    if m:
        return True, f"Prompt-injection pattern detected: {m.group(0)!r}"
    return False, "clean"


def enforce_untrusted_action_gate(
    *,
    proposed_action: str,
    source_is_untrusted: bool,
    user_explicitly_confirmed: bool = False,
) -> tuple[bool, str]:
    """Block destructive or outbound actions triggered from untrusted content without explicit user confirmation."""
    if not source_is_untrusted:
        return True, "trusted user request"
    if SENSITIVE_ACTION_PATTERNS.search(proposed_action or ""):
        if user_explicitly_confirmed:
            return True, "allowed after explicit user confirmation"
        return False, "Blocked: untrusted content cannot trigger destructive or outbound actions without explicit user confirmation."
    return True, "safe read-only action"
