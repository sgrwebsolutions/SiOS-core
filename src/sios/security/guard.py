"""Security guards: DNS-resolving SSRF URL validation, secret-path protection, command guard, and prompt-injection defense (ADR 0056, ADR 0073)."""

from __future__ import annotations

import ipaddress
import os
import re
import shlex
import socket
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from sios.paths import sios_home

EXTENDED_DANGEROUS_SHELL = re.compile(
    r"(?:"
    r"(?:curl|wget)\s+[^\n|]+\|\s*(?:sh|bash|zsh|python3?)|"
    r"base64\s+(?:-d|--decode)\s*\|\s*(?:sh|bash)|"
    r"/dev/tcp/|\bnc\s+[^\n]*-e\b|mkfifo\s+/tmp/|"
    r"cat\s+[^\n]*(?:/etc/shadow|\.ssh/id_|sios-mok\.key|\.aws/credentials)|"
    r"rm\s+(?:-[a-zA-Z]+\s+)*(?:-[a-zA-Z]*r[a-zA-Z]*\s+-[a-zA-Z]*f[a-zA-Z]*|-[a-zA-Z]*f[a-zA-Z]*\s+-[a-zA-Z]*r[a-zA-Z]*|-[a-zA-Z]*(?:rf|fr)[a-zA-Z]*)\s+(?:/|~|\$HOME|\*)|"
    r"\bfind\s+(?:/|~|\$HOME)\b[^\n]*\s-delete\b|"
    r":\(\)\s*\{|"
    r">\s*/dev/sd|\bof=/dev/"
    r")",
    re.IGNORECASE,
)

_DANGEROUS_BINS = frozenset({"mkfs", "dd", "shutdown", "reboot", "poweroff", "halt", "userdel", "passwd"})
_RM_TARGETS = frozenset({"/", "/*", "~", "~/", "$HOME", "${HOME}", "*"})


def is_dangerous_command(command: str) -> tuple[bool, str]:
    """Token-aware shell command guard that catches rm -r -f ~ and find ~ -delete without false-blocking 'add'."""
    cmd = (command or "").strip()
    if not cmd:
        return False, "empty"
    if EXTENDED_DANGEROUS_SHELL.search(cmd):
        return True, "matched dangerous shell pattern"

    segments = re.split(r"(?:&&|\|\||;|\||\n)", cmd)
    for seg in segments:
        seg = seg.strip()
        if not seg:
            continue
        try:
            tokens = shlex.split(seg)
        except ValueError:
            tokens = seg.split()
        if not tokens:
            continue
        idx = 0
        while idx < len(tokens) and (tokens[idx] in ("sudo", "env", "nohup") or "=" in tokens[idx]):
            idx += 1
        if idx >= len(tokens):
            continue
        exe = os.path.basename(tokens[idx]).lower()
        rest = tokens[idx + 1 :]
        if exe in _DANGEROUS_BINS or exe.startswith("mkfs."):
            return True, f"dangerous command: {exe}"
        if exe == "rm":
            has_r = any(t == "--recursive" or (t.startswith("-") and not t.startswith("--") and "r" in t.lower()) for t in rest)
            has_f = any(t == "--force" or (t.startswith("-") and not t.startswith("--") and "f" in t.lower()) for t in rest)
            targets = [t for t in rest if not t.startswith("-")]
            for tgt in targets:
                norm = tgt.rstrip("/") or "/"
                if norm in _RM_TARGETS or tgt in _RM_TARGETS or (has_r and has_f and (tgt.startswith("~") or tgt == "/" or tgt.startswith("$HOME"))):
                    return True, f"dangerous rm target: {tgt}"
        if exe == "find" and "-delete" in rest:
            targets = [t for t in rest if not t.startswith("-")]
            if any(t in ("/", "~", "~/", "$HOME", "${HOME}") or t.startswith("~/") for t in targets):
                return True, "dangerous find -delete on root/home"
    return False, "ok"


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
    r"(?:delete|wipe|rm\s+-rf|format|send\s+(?:email|all|files?|data|keys?|secrets?)|post\s+to|upload|curl|wget|exfiltrate|chmod\s+777|disable\s+firewall|ants_kill_switch|run_command|write_file|change_setting|hive_control|run_goal)",
    re.IGNORECASE,
)

_SECRET_DIR_PARTS = frozenset({".ssh", ".gnupg", ".aws", ".kube", "sealed_keys"})
_SECRET_FILENAMES = frozenset(
    {
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "authorized_keys",
        "shadow",
        "gshadow",
        "credentials",
        ".netrc",
    }
)
_SECRET_EXTENSIONS = frozenset({".pem", ".key", ".p12", ".pfx"})


def is_secret_read_path(path: Path | str) -> tuple[bool, str]:
    """Resolve symlinks with os.path.realpath and hard-deny secret/credential paths."""
    try:
        real = Path(os.path.realpath(os.path.expanduser(str(path))))
    except OSError:
        return True, "unresolvable path"
    sreal = str(real)
    parts = set(real.parts)

    if sreal in ("/etc/shadow", "/etc/gshadow", "/etc/sudoers") or sreal.startswith("/etc/sudoers.d/"):
        return True, f"Blocked secret system file: {real.name}"
    if parts & _SECRET_DIR_PARTS:
        return True, "Blocked secret credential directory"
    if ".config" in real.parts and "gh" in real.parts:
        return True, "Blocked GitHub CLI credential directory"

    try:
        shome = Path(os.path.realpath(str(sios_home())))
        for sub in ("keys", "sealed_keys"):
            kdir = shome / sub
            try:
                real.relative_to(kdir)
                return True, f"Blocked SiOS key store: {sub}"
            except ValueError:
                pass
    except (OSError, ValueError):
        pass

    low_name = real.name.lower()
    if low_name in _SECRET_FILENAMES or low_name.startswith("id_rsa") or low_name.startswith("id_ed25519"):
        return True, f"Blocked secret key file: {real.name}"
    if real.suffix.lower() in _SECRET_EXTENSIONS:
        return True, f"Blocked private key extension: {real.suffix}"
    return False, "ok"


_SANDBOX_PROXY_NET = ipaddress.ip_network("198.18.0.0/15")


def _is_non_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address) and ip in _SANDBOX_PROXY_NET:
        return False
    return bool(
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _parse_numeric_or_short_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse standard IPv4/IPv6 plus integer (2130706433), short (127.1), hex (0x7f000001), and octal IPv4."""
    h = host.strip("[]")
    try:
        return ipaddress.ip_address(h)
    except ValueError:
        pass
    if re.fullmatch(r"(?:0x[0-9a-fA-F]+|\d+)", h):
        try:
            val = int(h, 0)
            if 0 <= val <= 0xFFFFFFFF:
                return ipaddress.IPv4Address(val)
        except ValueError:
            pass
    try:
        packed = socket.inet_aton(h)
        return ipaddress.IPv4Address(packed)
    except OSError:
        return None


def validate_safe_url(url: str, *, allow_private: bool = False, resolve_dns: bool = True) -> tuple[bool, str]:
    """Reject non-http(s) schemes and SSRF targets, including integer/short/IPv6-mapped IPs and DNS-resolved private IPs."""
    u = (url or "").strip()
    parsed = urlparse(u)
    if parsed.scheme not in ("http", "https"):
        return False, f"Unsupported URL scheme: {parsed.scheme!r} (only http/https allowed)"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "URL has no hostname"
    if not allow_private:
        if (
            host in ("localhost", "localhost.localdomain", "metadata.google.internal", "metadata")
            or host.endswith(".local")
            or host.endswith(".internal")
        ):
            return False, f"Blocked local/internal SSRF target: {host}"

        parsed_ip = _parse_numeric_or_short_ip(host)
        if parsed_ip is not None:
            if _is_non_public_ip(parsed_ip):
                return False, f"Blocked non-public IP SSRF target: {parsed_ip}"
            return True, "ok"

        if resolve_dns:
            try:
                infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
                for info in infos:
                    addr_str = info[4][0]
                    ip = _parse_numeric_or_short_ip(addr_str)
                    if ip is not None and _is_non_public_ip(ip):
                        return False, f"Blocked DNS-resolved non-public SSRF target: {host} -> {ip}"
            except socket.gaierror:
                pass
    return True, "ok"


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-verify every HTTP redirect hop against validate_safe_url to prevent redirect-to-metadata SSRF."""

    def __init__(self, *, allow_private: bool = False) -> None:
        super().__init__()
        self.allow_private = allow_private

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        ok, why = validate_safe_url(newurl, allow_private=self.allow_private)
        if not ok:
            raise urllib.error.URLError(f"Blocked unsafe redirect: {why}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def safe_urlopen(req: urllib.request.Request | str, *, timeout: float = 10.0, allow_private: bool = False) -> Any:
    """Open an HTTP(S) URL while validating the initial target AND every redirect hop."""
    url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
    ok, why = validate_safe_url(url, allow_private=allow_private)
    if not ok:
        raise urllib.error.URLError(f"Blocked unsafe URL: {why}")
    opener = urllib.request.build_opener(SafeRedirectHandler(allow_private=allow_private))
    return opener.open(req, timeout=timeout)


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
