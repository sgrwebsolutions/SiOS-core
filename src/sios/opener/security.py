"""Hardened file safety scanner, archive guards, Authenticode check & bwrap/cgroup sandbox (ADR 0039).

Protects SiOS Open Anything against:
- Zip bombs (compression ratio > 100x, uncompressed > 2 GB, nesting depth > 3)
- Path traversal / ZipSlip (../, absolute paths, drive letters, escaping symlinks)
- Polyglot files (e.g., image/PDF header + appended PE/ZIP/script)
- Mislabeled executables (e.g., PE binary renamed to .pdf or .jpg)
- Obvious droppers & malicious .lnk/.bat/.ps1/.vbs scripts
- Untrusted Windows apps accessing $HOME or network without permission
- Runaway CPU/RAM via cgroups v2 (systemd-run --user --scope) + timeouts
"""

from __future__ import annotations

import io
import os
import re
import shutil
import struct
import tarfile
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

MAX_ARCHIVE_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB
MAX_ARCHIVE_RATIO = 100.0
MAX_ARCHIVE_FILES = 10000
MAX_ARCHIVE_NESTING = 3

_DROPPER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("encoded_powershell", re.compile(r"powershell(?:\.exe)?[^\n]{0,120}(?:-e(?:nc(?:odedcommand)?)?\s+[A-Za-z0-9+/=]{16,}|frombase64string)", re.I)),
    ("powershell_iex_download", re.compile(r"(?:invoke-expression|\biex\b)[^\n]{0,120}(?:downloadstring|invoke-webrequest|\biwr\b|\birm\b|webclient)", re.I)),
    ("curl_pipe_shell", re.compile(r"(?:curl|wget)[^\n]{0,140}\|\s*(?:sh|bash|zsh|powershell|cmd)", re.I)),
    ("lolbin_dropper", re.compile(r"(?:certutil(?:\.exe)?[^\n]{0,80}-urlcache|mshta(?:\.exe)?\s+https?://|bitsadmin[^\n]{0,80}/transfer|regsvr32[^\n]{0,80}/i:http)", re.I)),
    ("destructive_cmd", re.compile(r"(?:format\s+c:|rd\s+/s\s+/q\s+c:\\|rm\s+-rf\s+/(?:\s|$)|vssadmin\s+delete\s+shadows)", re.I)),
)

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".heic", ".svg"}
_DOC_EXTS = {".pdf", ".txt", ".docx", ".xlsx", ".pptx", ".odt", ".rtf", ".csv", ".md"}


@dataclass
class SafetyVerdict:
    action: str  # "allow" | "sandbox" | "ask" | "refuse"
    risk_level: str  # "low" | "medium" | "high" | "critical"
    reasons: list[str] = field(default_factory=list)
    explanation: str = ""
    signed: bool = False
    publisher: str = ""
    network_on_ask: bool = False
    is_polyglot: bool = False
    is_mislabeled: bool = False
    nested_archives: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def format_hexdump_preview(path: Path, max_bytes: int = 128) -> str:
    """Return a clean, readable hexdump preview of the first max_bytes of an unknown binary blob."""
    try:
        data = path.read_bytes()[:max_bytes]
    except OSError:
        return ""
    lines: list[str] = []
    for off in range(0, len(data), 16):
        chunk = data[off:off + 16]
        hex_part = " ".join(f"{b:02x}" for b in chunk).ljust(47)
        ascii_part = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"{off:04x}: {hex_part}  |{ascii_part}|")
    return "\n".join(lines)


def inspect_pe_authenticode(data: bytes) -> tuple[bool, str]:
    """Inspect a PE binary's Security Directory (Certificate Table) for Authenticode presence."""
    try:
        if not data.startswith(b"MZ") or len(data) < 0x100:
            return False, ""
        pe_off = struct.unpack_from("<I", data, 0x3C)[0]
        if data[pe_off:pe_off + 4] != b"PE\x00\x00":
            return False, ""
        opt_off = pe_off + 24
        magic = struct.unpack_from("<H", data, opt_off)[0]
        # DataDirectory[4] = Certificate Table (offset 128 for PE32, 144 for PE32+)
        cert_dir_off = opt_off + (128 if magic == 0x10B else 144 if magic == 0x20B else 0)
        if cert_dir_off == opt_off or cert_dir_off + 8 > len(data):
            return False, ""
        cert_rva, cert_size = struct.unpack_from("<II", data, cert_dir_off)
        if cert_rva > 0 and cert_size > 8:
            blob = data[cert_rva:cert_rva + min(cert_size, 65536)]
            m = re.search(rb"CN=([A-Za-z0-9 .&_-]{2,64}?)(?=\s+[A-Z]{1,2}=|,|\x00|$)", blob)
            pub = m.group(1).decode("ascii", errors="ignore").strip() if m else "Signed Publisher"
            return True, pub
    except (struct.error, IndexError):
        pass
    return False, ""


def detect_polyglot(data: bytes) -> tuple[bool, str]:
    """Detect common polyglot constructions (image/PDF header + embedded PE or ZIP/script payload)."""
    if len(data) < 32:
        return False, ""
    is_img = data.startswith((b"\x89PNG", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"BM"))
    is_pdf = data.startswith(b"%PDF")
    if is_img or is_pdf:
        tail = data[16:]
        if b"PK\x03\x04" in tail:
            return True, "File starts as an image/PDF but also contains an embedded ZIP archive (polyglot)."
        if b"MZ" in tail and b"PE\x00\x00" in tail:
            return True, "File starts as an image/PDF but also contains a hidden Windows PE executable (polyglot)."
        if b"<script" in tail.lower() or b"powershell" in tail.lower():
            return True, "File starts as an image/PDF but contains embedded active script code (polyglot)."
    return False, ""


def _is_unsafe_member_path(name: str) -> bool:
    norm = name.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        return True
    parts = [p for p in norm.split("/") if p]
    if ".." in parts:
        return True
    return False


def inspect_archive_safety(
    path: Path,
    *,
    max_uncompressed: int = MAX_ARCHIVE_UNCOMPRESSED_BYTES,
    max_ratio: float = MAX_ARCHIVE_RATIO,
    max_files: int = MAX_ARCHIVE_FILES,
    max_nesting: int = MAX_ARCHIVE_NESTING,
) -> tuple[bool, list[str], list[str]]:
    """Inspect ZIP or TAR archives for zip bombs, path traversal, and nested archives.

    Returns (is_safe, refusal_reasons, nested_archive_names).
    """
    reasons: list[str] = []
    nested: list[str] = []
    if not path.is_file():
        return True, [], []

    comp_size = max(1, path.stat().st_size)

    def _scan_zip_obj(zf: zipfile.ZipFile, depth: int) -> None:
        nonlocal reasons, nested
        infos = zf.infolist()
        if len(infos) > max_files:
            reasons.append(f"Archive contains too many entries ({len(infos)} > {max_files}) — possible zip bomb.")
            return
        total_uncomp = 0
        for info in infos:
            if _is_unsafe_member_path(info.filename):
                reasons.append(f"Archive contains path traversal entry '{info.filename}' that could escape the folder.")
                return
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                try:
                    link_target = zf.read(info.filename).decode("utf-8", errors="ignore")
                    if _is_unsafe_member_path(link_target):
                        reasons.append(f"Archive contains escaping symlink '{info.filename}' -> '{link_target}'.")
                        return
                except Exception:
                    pass
            total_uncomp += max(0, info.file_size)
            if total_uncomp > max_uncompressed:
                reasons.append(f"Archive expands to over {max_uncompressed // (1024 * 1024)} MB — blocked as a zip bomb.")
                return
            low_name = info.filename.lower()
            if low_name.endswith((".zip", ".tar", ".gz", ".7z", ".rar")):
                nested.append(info.filename)
                if depth >= max_nesting:
                    reasons.append(f"Archive nesting exceeds safe depth ({max_nesting}) — possible recursive zip bomb.")
                    return
                if low_name.endswith(".zip") and info.file_size < 10 * 1024 * 1024:
                    try:
                        inner_bytes = zf.read(info.filename)
                        with zipfile.ZipFile(io.BytesIO(inner_bytes)) as inner_zf:
                            _scan_zip_obj(inner_zf, depth + 1)
                    except Exception:
                        pass
        ratio = total_uncomp / float(comp_size)
        if total_uncomp > 10 * 1024 * 1024 and ratio > max_ratio:
            reasons.append(f"Suspicious compression ratio ({ratio:.0f}x) — blocked as a zip bomb.")

    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                _scan_zip_obj(zf, 1)
            return len(reasons) == 0, reasons, nested
    except (zipfile.BadZipFile, OSError):
        pass

    try:
        if tarfile.is_tarfile(path):
            with tarfile.open(path, "r:*") as tf:
                total = 0
                members = tf.getmembers()
                if len(members) > max_files:
                    reasons.append(f"Archive contains too many entries ({len(members)} > {max_files}).")
                for m in members:
                    if _is_unsafe_member_path(m.name):
                        reasons.append(f"Archive contains path traversal entry '{m.name}'.")
                        break
                    if (m.issym() or m.islnk()) and _is_unsafe_member_path(m.linkname):
                        reasons.append(f"Archive contains escaping link '{m.name}' -> '{m.linkname}'.")
                        break
                    total += max(0, m.size)
                    if total > max_uncompressed:
                        reasons.append("Archive expands beyond safe size limit — blocked as a zip bomb.")
                        break
                    if m.name.lower().endswith((".zip", ".tar", ".gz", ".7z", ".rar")):
                        nested.append(m.name)
            return len(reasons) == 0, reasons, nested
    except (tarfile.TarError, OSError):
        pass

    return True, [], []


def scan_file_safety(path: Path, *, detected_kind: str = "") -> SafetyVerdict:
    """Run all local hardening checks on a file before opening or extracting."""
    if not path.is_file():
        return SafetyVerdict(action="allow", risk_level="low")

    ext = path.suffix.lower()
    try:
        raw = path.read_bytes()[:262144]
    except OSError:
        return SafetyVerdict(action="allow", risk_level="low")

    # 1. Polyglot check
    is_poly, poly_reason = detect_polyglot(raw)
    if is_poly:
        return SafetyVerdict(
            action="refuse",
            risk_level="critical",
            reasons=[poly_reason],
            explanation=f"Refused {path.name}: {poly_reason} Polyglot files are commonly used to smuggle hidden executables.",
            is_polyglot=True,
        )

    # 2. Mislabeled executable check (e.g. PE masquerading as .pdf / .jpg / .txt)
    if raw.startswith(b"MZ") and (ext in _IMAGE_EXTS or ext in _DOC_EXTS):
        return SafetyVerdict(
            action="refuse",
            risk_level="critical",
            reasons=[f"Mislabeled executable: '{path.name}' claims to be '{ext}' but its magic bytes are a Windows PE executable."],
            explanation=f"Refused {path.name}: it is actually a Windows program disguised with a '{ext}' extension.",
            is_mislabeled=True,
        )

    # Double-extension masquerading (e.g. invoice.pdf.exe)
    if re.search(r"\.(?:pdf|docx?|xlsx?|jpg|png|txt)\.(?:exe|scr|bat|cmd|ps1|vbs|lnk)$", path.name, re.I):
        return SafetyVerdict(
            action="refuse",
            risk_level="critical",
            reasons=[f"Double-extension masquerading detected in '{path.name}'."],
            explanation=f"Refused {path.name}: double extensions like '.pdf.exe' are a classic malware trick.",
            is_mislabeled=True,
        )

    # 3. Archive safety (zip bomb + ZipSlip path traversal + nested archives)
    if detected_kind in ("archive", "android_apk", "java_jar") or raw.startswith(b"PK\x03\x04") or ext in {".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz"}:
        ok_arch, arch_reasons, nested = inspect_archive_safety(path)
        if not ok_arch:
            return SafetyVerdict(
                action="refuse",
                risk_level="critical",
                reasons=arch_reasons,
                explanation=f"Refused {path.name}: {arch_reasons[0]}",
                nested_archives=nested,
            )
    else:
        nested = []

    # 4. Malicious .lnk / .bat / .cmd / .ps1 / .vbs dropper heuristics
    is_lnk = raw.startswith(b"\x4c\x00\x00\x00\x01\x14\x02\x00") or ext == ".lnk"
    is_win_script = ext in {".bat", ".cmd", ".ps1", ".vbs"}
    if is_lnk or is_win_script or detected_kind == "windows_script":
        text_ascii = raw.decode("latin-1", errors="ignore")
        text_utf16 = raw.decode("utf-16le", errors="ignore")
        blob = text_ascii + "\n" + text_utf16
        for tag, pat in _DROPPER_PATTERNS:
            if pat.search(blob):
                return SafetyVerdict(
                    action="refuse",
                    risk_level="critical",
                    reasons=[f"Dropper heuristic matched ({tag})."],
                    explanation=f"Refused {path.name}: this {'shortcut (.lnk)' if is_lnk else 'script'} tries to run an obfuscated or remote downloader command ({tag}).",
                )
        return SafetyVerdict(
            action="sandbox",
            risk_level="high",
            reasons=["Windows shortcut/script requires explicit confirmation and isolated sandbox."],
            explanation=f"{path.name} is a Windows {'shortcut' if is_lnk else 'script'}; SiOS will ask first and inspect or sandbox it safely.",
            network_on_ask=True,
        )

    # 5. Windows PE executable: check Authenticode signature & enforce sandbox + network-on-ask
    if detected_kind in ("windows_exe", "windows_msi") or raw.startswith(b"MZ"):
        signed, publisher = inspect_pe_authenticode(path.read_bytes())
        return SafetyVerdict(
            action="sandbox",
            risk_level="medium" if signed else "high",
            reasons=[] if signed else ["Unsigned or unknown Windows publisher: running in isolated sandbox with network off until approved."],
            explanation=(
                f"{path.name} is signed by {publisher} and will run in an isolated per-app Wine prefix."
                if signed
                else f"{path.name} is from an unknown/unsigned publisher; SiOS runs it in a locked-down sandbox (no access to your home folder, network off unless you allow it)."
            ),
            signed=signed,
            publisher=publisher,
            network_on_ask=not signed,
        )

    # 6. Risky-by-nature formats that always ask first
    if detected_kind in ("torrent", "android_apk"):
        return SafetyVerdict(
            action="ask",
            risk_level="medium",
            reasons=[f"{detected_kind} requires user confirmation before launching."],
            explanation=f"{path.name} will ask for confirmation before starting.",
            network_on_ask=True,
        )

    return SafetyVerdict(action="allow", risk_level="low", nested_archives=nested)


def build_sandbox_command(
    argv: list[str],
    *,
    allowed_dir: Path,
    prefix_dir: Path | None = None,
    allow_network: bool = False,
    memory_max_mb: int = 2048,
    cpu_quota_pct: int = 80,
    use_bwrap: bool | None = None,
    use_cgroups: bool | None = None,
) -> list[str]:
    """Wrap an untrusted executable command in bubblewrap + systemd-run cgroups v2 limits."""
    cmd = list(argv)
    want_bwrap = shutil.which("bwrap") is not None if use_bwrap is None else use_bwrap
    want_cgroups = shutil.which("systemd-run") is not None if use_cgroups is None else use_cgroups

    if want_bwrap:
        bwrap_cmd = [
            "bwrap",
            "--die-with-parent",
            "--new-session",
            "--ro-bind", "/usr", "/usr",
            "--ro-bind", "/lib", "/lib",
            "--ro-bind", "/bin", "/bin",
            "--ro-bind", "/etc", "/etc",
            "--proc", "/proc",
            "--dev", "/dev",
            "--tmpfs", "/tmp",
            "--tmpfs", str(Path.home()),  # Hide real $HOME completely!
            "--bind", str(allowed_dir), str(allowed_dir),
        ]
        if prefix_dir is not None:
            bwrap_cmd += ["--bind", str(prefix_dir), str(prefix_dir)]
        if not allow_network:
            bwrap_cmd.append("--unshare-net")
        bwrap_cmd += ["--", *cmd]
        cmd = bwrap_cmd

    if want_cgroups:
        cmd = [
            "systemd-run",
            "--user",
            "--scope",
            "-p", f"MemoryMax={int(memory_max_mb)}M",
            "-p", f"CPUQuota={int(cpu_quota_pct)}%",
            "--",
            *cmd,
        ]

    return cmd
