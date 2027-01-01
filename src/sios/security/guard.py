"""Security guards: DNS-resolving SSRF URL validation, secret-path protection, command guard, and prompt-injection defense (ADR 0056, ADR 0073)."""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

# ipaddress, socket and urllib.request (which pulls in ssl, http.client and
# email) are only needed for URL/SSRF checks. They load on first use so the
# first chat reply, which only needs the secret-path checks, does not pay for
# them (ADR 0201). Module __getattr__ still exposes them as attributes.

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

_SECRET_DIR_PARTS = frozenset(
    {
        ".ssh",
        ".gnupg",
        ".aws",
        ".kube",
        ".docker",
        ".azure",
        ".password-store",
        "sealed_keys",
        "keyrings",
    }
)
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
        ".npmrc",
        ".pypirc",
        ".pgpass",
        ".git-credentials",
        ".bash_history",
        ".zsh_history",
        ".fish_history",
        ".sh_history",
        ".python_history",
        "fish_history",
        "logins.json",
        "key4.db",
        "cookies.sqlite",
        "login data",
        "cookies",
        "local state",
    }
)
_SECRET_EXTENSIONS = frozenset({".pem", ".key", ".p12", ".pfx", ".kdbx"})
_SENSITIVE_FILENAME_RE = re.compile(
    r"(?:password|passwd|secret|private[_\-. ]?key|recovery[_\-. ]?code|seed[_\-. ]?phrase|credentials|wallet\.dat)",
    re.IGNORECASE,
)
_BROWSER_PROFILE_SUBPATHS = (
    (".mozilla", "firefox"),
    (".config", "google-chrome"),
    (".config", "chromium"),
    (".config", "bravesoftware"),
    (".config", "microsoft-edge"),
)


def _check_single_secret_path(cand: Path) -> tuple[bool, str]:
    scand = str(cand)
    parts = set(cand.parts)
    low_parts = tuple(p.lower() for p in cand.parts)

    if scand in ("/etc/shadow", "/etc/gshadow", "/etc/sudoers") or scand.startswith("/etc/sudoers.d/"):
        return True, f"Blocked secret system file: {cand.name}"
    if parts & _SECRET_DIR_PARTS:
        return True, "Blocked secret credential directory"
    if ".config" in low_parts:
        for sensitive_cfg in ("gh", "gcloud", "bitwarden", "rclone", "filezilla"):
            if sensitive_cfg in low_parts:
                return True, f"Blocked sensitive credential directory (.config/{sensitive_cfg})"

    for seg_a, seg_b in _BROWSER_PROFILE_SUBPATHS:
        for i in range(len(low_parts) - 1):
            if low_parts[i] == seg_a and low_parts[i + 1] == seg_b:
                return True, f"Blocked browser credential/profile directory ({seg_b})"

    sios_roots: list[Path] = []
    try:
        sios_roots.append(Path(os.path.realpath(str(sios_home()))))
        sios_roots.append(Path(os.path.expanduser(str(sios_home()))))
    except (OSError, ValueError):
        pass
    try:
        home_sios = Path(os.path.expanduser("~/.sios"))
        sios_roots.append(home_sios)
        sios_roots.append(Path(os.path.realpath(str(home_sios))))
    except (OSError, ValueError):
        pass

    for sroot in sios_roots:
        for sub in ("security", "keys", "sealed_keys"):
            kdir = sroot / sub
            try:
                cand.relative_to(kdir)
                return True, f"Blocked SiOS security store: {sub}"
            except ValueError:
                pass

    low_name = cand.name.lower()
    if low_name == ".env" or low_name.startswith(".env."):
        return True, f"Blocked environment secret file: {cand.name}"
    if low_name in _SECRET_FILENAMES or low_name.startswith("id_rsa") or low_name.startswith("id_ed25519"):
        return True, f"Blocked secret/credential file: {cand.name}"
    if cand.suffix.lower() in _SECRET_EXTENSIONS:
        return True, f"Blocked private key or vault extension: {cand.suffix}"
    if _SENSITIVE_FILENAME_RE.search(low_name):
        return True, f"Blocked sensitive credential filename: {cand.name}"
    return False, "ok"


def is_secret_path(path: Path | str) -> tuple[bool, str]:
    """Unified secret-path guard: resolves symlinks and checks both raw and resolved paths."""
    try:
        raw_expanded = Path(os.path.expanduser(str(path)))
        resolved = raw_expanded.resolve(strict=False)
        real = Path(os.path.realpath(str(raw_expanded)))
    except OSError:
        return True, "unresolvable path"
    for cand in (raw_expanded, resolved, real):
        blocked, why = _check_single_secret_path(cand)
        if blocked:
            return True, why
    return False, "ok"


def check_secret_path(path: Path | str) -> str | None:
    """Return a refusal message if path is a secret/credential path, else None."""
    blocked, why = is_secret_path(path)
    if blocked:
        return f"Refused: {why}."
    return None


def is_secret_read_path(path: Path | str) -> tuple[bool, str]:
    """Backward-compatible alias for the unified secret-path guard."""
    return is_secret_path(path)

ALLOWED_USER_HOME_DIRS = frozenset({"Documents", "Downloads", "Pictures", "Music", "Videos", "Desktop"})


def has_hidden_component(path: Path | str, *, relative_to: Path | None = None) -> bool:
    """Return True if any path component (excluding '.' and '..') starts with '.'."""
    p = Path(path)
    if relative_to is not None:
        try:
            p = p.relative_to(relative_to)
        except ValueError:
            pass
    return any(part.startswith(".") and part not in (".", "..") for part in p.parts)


def check_user_file_access(
    path: Path | str,
    *,
    operation: str = "read",
    confirmed: bool = False,
    home_dir: Path | None = None,
) -> tuple[bool, bool, str]:
    """Allowlist-first guard for user file tools.

    Returns (allowed, requires_confirmation, reason).
    - Known secret/credential paths are always hard-blocked (allowed=False, requires_confirmation=False).
    - Inside $HOME, only Documents, Downloads, Pictures, Music, Videos, and Desktop are allowed unprompted;
      anything else (and any hidden file/folder) requires explicit user confirmation.
    - Moving or copying a hidden folder/file anywhere always requires explicit confirmation.
    """
    blocked, why = is_secret_path(path)
    if blocked:
        return False, False, why

    try:
        raw_expanded = Path(os.path.expanduser(str(path)))
        resolved = raw_expanded.resolve(strict=False)
        real = Path(os.path.realpath(str(raw_expanded)))
    except OSError:
        return False, False, "unresolvable path"

    home = (home_dir or Path.home()).resolve()

    for cand in (raw_expanded, resolved, real):
        try:
            rel = cand.relative_to(home)
        except ValueError:
            # Outside $HOME: still block unconfirmed move/copy of hidden folder/file
            if operation in ("move", "copy") and cand.name.startswith(".") and cand.name not in (".", ".."):
                if not confirmed:
                    return False, True, "Moving or copying a hidden folder or file requires explicit confirmation."
            continue

        parts = rel.parts
        if operation in ("move", "copy") and has_hidden_component(rel):
            if not confirmed:
                return False, True, "Moving or copying a hidden folder or file requires explicit confirmation."

        if not parts:
            if not confirmed:
                return (
                    False,
                    True,
                    "Accessing the home folder root requires explicit confirmation (allowed unprompted: Documents, Downloads, Pictures, Music, Videos, Desktop).",
                )
            continue

        if parts[0] not in ALLOWED_USER_HOME_DIRS:
            if not confirmed:
                return (
                    False,
                    True,
                    f"Path is outside allowed user folders (Documents, Downloads, Pictures, Music, Videos, Desktop) and requires explicit confirmation.",
                )

        if has_hidden_component(rel):
            if not confirmed:
                return False, True, "Accessing a hidden file or folder requires explicit confirmation."

    return True, False, "ok"



_NETS: dict[str, Any] = {}


def _net(name: str) -> Any:
    """Reserved network constants, built on first URL check."""
    if not _NETS:
        import ipaddress

        _NETS["sandbox"] = ipaddress.ip_network("198.18.0.0/15")
        _NETS["cgnat"] = ipaddress.ip_network("100.64.0.0/10")
    return _NETS[name]
_LOOPBACK_ALIAS_DOMAINS = (
    "localtest.me",
    "lvh.me",
    "vcap.me",
    "localhost.localdomain",
)


def _is_loopback_alias_host(host: str) -> bool:
    h = host.rstrip(".").lower()
    for dom in _LOOPBACK_ALIAS_DOMAINS:
        if h == dom or h.endswith("." + dom):
            return True
    return False


def _is_non_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    import ipaddress

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address) and ip in _net("sandbox"):
        return False
    if isinstance(ip, ipaddress.IPv4Address) and ip in _net("cgnat"):
        return True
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
    import ipaddress
    import socket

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
            or _is_loopback_alias_host(host)
        ):
            return False, f"Blocked local/internal SSRF target: {host}"

        parsed_ip = _parse_numeric_or_short_ip(host)
        if parsed_ip is not None:
            if _is_non_public_ip(parsed_ip):
                return False, f"Blocked non-public IP SSRF target: {parsed_ip}"
            return True, "ok"

        if resolve_dns:
            import socket

            try:
                infos = socket.getaddrinfo(host, None)
            except (socket.gaierror, OSError) as exc:
                return False, f"Blocked unresolvable host (fail-closed): {host} ({exc})"
            if not infos:
                return False, f"Blocked host with no DNS records (fail-closed): {host}"
            for info in infos:
                addr_str = str(info[4][0]).split("%", 1)[0]
                ip = _parse_numeric_or_short_ip(addr_str)
                if ip is None or _is_non_public_ip(ip):
                    return False, f"Blocked DNS-resolved non-public SSRF target: {host} -> {addr_str}"
    return True, "ok"


_REDIRECT_HANDLER: list[Any] = []


def _redirect_handler_class() -> Any:
    """Build SafeRedirectHandler on first use (urllib.request loads lazily, ADR 0201)."""
    if _REDIRECT_HANDLER:
        return _REDIRECT_HANDLER[0]
    import urllib.error
    import urllib.request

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

    _REDIRECT_HANDLER.append(SafeRedirectHandler)
    return SafeRedirectHandler


def safe_urlopen(req: urllib.request.Request | str, *, timeout: float = 10.0, allow_private: bool = False) -> Any:
    """Open an HTTP(S) URL while validating the initial target AND every redirect hop."""
    import urllib.error
    import urllib.request

    url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
    ok, why = validate_safe_url(url, allow_private=allow_private)
    if not ok:
        raise urllib.error.URLError(f"Blocked unsafe URL: {why}")
    handler_cls = _redirect_handler_class()
    opener = urllib.request.build_opener(handler_cls(allow_private=allow_private))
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


def __getattr__(name: str) -> Any:
    """Expose the lazily loaded network modules as module attributes (PEP 562)."""
    if name in {"ipaddress", "socket"}:
        import importlib

        value = importlib.import_module(name)
    elif name == "SafeRedirectHandler":
        value = _redirect_handler_class()
    elif name in {"urllib"}:
        import urllib.request  # noqa: F401
        import urllib

        value = urllib
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value
