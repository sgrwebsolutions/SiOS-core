"""Download Guardian — plain-English file safety inspector & reversible quarantine (ADR 0111).

Inspects downloaded files strictly inside the 6 Audit 4 allowlisted user folders
(Downloads, Desktop, Documents, Pictures, Music, Videos) using bounded magic-byte
reads, streamed SHA-256 hashing, and read-only zip header inspection.

Security invariants:
- Zero sudo, zero archive extraction, zero executing inspected files.
- Refuses symlinks (file or ancestor inside home), hidden files/segments ('.' prefix),
  secret paths (~/.ssh, ~/.gnupg, ~/.aws, .env, etc.), and any path outside the
  6 allowlisted user folders.
- Quarantine requires a single-use confirm_token bound to (path, sha256), strips
  execute bits (0o600), and is 100% reversible via collision-safe restore.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.security.guard import (
    ALLOWED_USER_HOME_DIRS,
    check_user_file_access,
    has_hidden_component,
    is_secret_path,
)

_SHELL_META_RE = re.compile(r"(?:[;|\x60]|&&|\|\||\$\(|\n|\r)")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")

_HEADER_READ_BYTES = 4096
_HASH_CHUNK_BYTES = 65536
_MAX_ZIP_ENTRIES = 500
_TOKEN_TTL_SECONDS = 1800
_MAX_PENDING_TOKENS = 64

_EXEC_KINDS = frozenset(
    {"elf_executable", "pe_windows_executable", "macho_executable", "shell_script"}
)
_BENIGN_EXTS = frozenset(
    {
        ".pdf",
        ".doc",
        ".docx",
        ".odt",
        ".rtf",
        ".txt",
        ".md",
        ".csv",
        ".xlsx",
        ".xls",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".mp3",
        ".wav",
        ".flac",
        ".mp4",
        ".mkv",
        ".mov",
        ".zip",
    }
)
_DANGEROUS_EXTS = frozenset(
    {
        ".exe",
        ".msi",
        ".bat",
        ".cmd",
        ".sh",
        ".appimage",
        ".com",
        ".scr",
        ".ps1",
        ".vbs",
        ".jar",
        ".deb",
        ".rpm",
        ".dmg",
        ".pkg",
    }
)
_ZIP_NESTED_EXEC_EXTS = frozenset(
    {".exe", ".sh", ".bat", ".cmd", ".appimage", ".msi", ".ps1", ".com", ".scr", ".vbs"}
)

_KIND_LABELS: dict[str, str] = {
    "elf_executable": "Linux executable program (ELF)",
    "pe_windows_executable": "Windows executable program (PE/EXE)",
    "macho_executable": "macOS executable program (Mach-O)",
    "shell_script": "Shell script",
    "pdf": "PDF document",
    "zip_archive": "ZIP archive",
    "png_image": "PNG image",
    "jpeg_image": "JPEG image",
    "plain_text": "Plain text file",
    "unknown": "Unknown binary data",
}

_MACHO_MAGICS = (
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_base_dir(base_dir: Path | str | None = None) -> Path:
    if base_dir is not None:
        return Path(base_dir)
    env = os.environ.get("SIOS_HOME")
    if env:
        return Path(env)
    return Path.home() / ".sios"


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{secrets.token_hex(4)}.tmp")
    data = json.dumps(payload, indent=2, sort_keys=True)
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(path))
    os.chmod(str(path), 0o600)


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _has_symlink_component(path: Path, stop_at: Path) -> bool:
    """Return True if path or any parent down to stop_at is a symlink."""
    cur = path
    stop_real = os.path.realpath(str(stop_at))
    for _ in range(64):
        try:
            st = os.lstat(str(cur))
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            return True
        if os.path.realpath(str(cur)) == stop_real:
            return False
        parent = cur.parent
        if parent == cur:
            return False
        cur = parent
    return True


def _validate_allowlisted_path(
    raw_path: str,
    *,
    home_dir: Path,
    require_existing_file: bool = True,
) -> tuple[bool, str, Path | None]:
    """Validate that raw_path is strictly inside the 6 Audit 4 allowlisted user folders."""
    clean = str(raw_path or "").strip()
    if not clean:
        return False, "Please provide a file path inside your standard user folders.", None
    if _SHELL_META_RE.search(clean):
        return False, "Refused: file paths cannot contain shell operators.", None

    home_real = Path(os.path.realpath(str(home_dir)))
    expanded = os.path.expanduser(clean)
    p_raw = Path(expanded)
    if not p_raw.is_absolute():
        p_raw = home_real / p_raw

    blocked, why = is_secret_path(p_raw)
    if blocked:
        return False, f"Refused: {why}.", None

    # Refuse symlinks explicitly before resolving
    if p_raw.is_symlink() or _has_symlink_component(p_raw, home_real):
        return False, "Refused: Download Guardian does not inspect or move symlinks.", None

    allowed, req_confirm, access_why = check_user_file_access(
        p_raw,
        operation="read",
        confirmed=False,
        home_dir=home_real,
    )
    if not allowed or req_confirm:
        return False, f"Refused: {access_why}", None

    try:
        real = Path(os.path.realpath(str(p_raw)))
    except OSError:
        return False, "Refused: path could not be resolved safely.", None

    b2, w2 = is_secret_path(real)
    if b2:
        return False, f"Refused: {w2}.", None

    try:
        rel = real.relative_to(home_real)
    except ValueError:
        return (
            False,
            "Refused: Download Guardian only works inside Downloads, Desktop, Documents, Pictures, Music, or Videos.",
            None,
        )

    if not rel.parts or rel.parts[0] not in ALLOWED_USER_HOME_DIRS:
        return (
            False,
            "Refused: Download Guardian only works inside Downloads, Desktop, Documents, Pictures, Music, or Videos.",
            None,
        )

    if has_hidden_component(rel):
        return False, "Refused: hidden files and dot-folders are off-limits.", None

    if require_existing_file:
        try:
            st = os.lstat(str(real))
        except OSError:
            return False, "File not found inside your allowed folders.", None
        if stat.S_ISLNK(st.st_mode):
            return False, "Refused: Download Guardian does not inspect symlinks.", None
        if not stat.S_ISREG(st.st_mode):
            return False, "Refused: path must be a regular file, not a folder or device.", None

    return True, "ok", real


def _detect_magic_kind(header: bytes) -> str:
    if header.startswith(b"\x7fELF"):
        return "elf_executable"
    if header.startswith(b"MZ"):
        return "pe_windows_executable"
    for magic in _MACHO_MAGICS:
        if header.startswith(magic):
            return "macho_executable"
    if header.startswith(b"#!"):
        return "shell_script"
    if header.startswith(b"%PDF-"):
        return "pdf"
    if header.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return "zip_archive"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png_image"
    if header.startswith(b"\xff\xd8\xff"):
        return "jpeg_image"
    if not header:
        return "plain_text"
    if b"\x00" not in header:
        try:
            text = header.decode("utf-8")
            printable = sum(1 for ch in text if ch.isprintable() or ch in "\r\n\t")
            if text and (printable / len(text)) >= 0.90:
                return "plain_text"
        except UnicodeDecodeError:
            pass
    return "unknown"


def _stream_sha256_and_header(path: Path) -> tuple[str, bytes]:
    h = hashlib.sha256()
    header = b""
    with path.open("rb") as fh:
        first = fh.read(_HASH_CHUNK_BYTES)
        header = first[:_HEADER_READ_BYTES]
        if first:
            h.update(first)
        for chunk in iter(lambda: fh.read(_HASH_CHUNK_BYTES), b""):
            h.update(chunk)
    return h.hexdigest(), header


def _inspect_zip_readonly(path: Path) -> dict[str, Any]:
    """Bounded read-only zip central directory peek. NEVER extracts anything."""
    report: dict[str, Any] = {
        "inspected": False,
        "entry_count": 0,
        "truncated": False,
        "zip_slip_entries": [],
        "nested_executables": [],
        "error": "",
    }
    try:
        with zipfile.ZipFile(path, "r") as zf:
            infos = zf.infolist()
            report["inspected"] = True
            report["entry_count"] = len(infos)
            if len(infos) > _MAX_ZIP_ENTRIES:
                report["truncated"] = True
                infos = infos[:_MAX_ZIP_ENTRIES]
            for info in infos:
                name = info.filename
                norm_parts = re.split(r"[/\\]", name)
                is_slip = (
                    name.startswith("/")
                    or name.startswith("\\")
                    or bool(_WIN_DRIVE_RE.match(name))
                    or ".." in norm_parts
                )
                if is_slip and len(report["zip_slip_entries"]) < 20:
                    report["zip_slip_entries"].append(name)
                leaf = norm_parts[-1] if norm_parts else ""
                ext = Path(leaf).suffix.lower()
                if ext in _ZIP_NESTED_EXEC_EXTS and len(report["nested_executables"]) < 20:
                    report["nested_executables"].append(name)
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        report["error"] = f"Could not read ZIP header: {exc}"
    return report


def _analyze_extensions(path: Path, detected_kind: str) -> tuple[bool, bool, str]:
    """Return (double_extension, extension_spoofed, mismatch_detail)."""
    suffixes = [s.lower() for s in path.suffixes]
    final_ext = suffixes[-1] if suffixes else ""
    double_ext = False
    spoofed = False
    detail = ""

    if len(suffixes) >= 2:
        prev_ext = suffixes[-2]
        if final_ext in _DANGEROUS_EXTS and prev_ext in _BENIGN_EXTS:
            double_ext = True
            detail = (
                f"Double extension detected ({''.join(suffixes[-2:])}): "
                f"disguised as {prev_ext} but ends with {final_ext}."
            )

    if detected_kind in _EXEC_KINDS and final_ext in _BENIGN_EXTS:
        spoofed = True
        detail = (
            f"File extension says '{final_ext}', but its real content is a "
            f"{_KIND_LABELS.get(detected_kind, detected_kind)}."
        )
    elif final_ext == ".pdf" and detected_kind not in ("pdf", "unknown"):
        spoofed = True
        detail = (
            f"File is named '.pdf', but its real content is a "
            f"{_KIND_LABELS.get(detected_kind, detected_kind)}."
        )
    elif final_ext in (".png", ".jpg", ".jpeg") and detected_kind in _EXEC_KINDS:
        spoofed = True
        detail = (
            f"File is named '{final_ext}', but its real content is a "
            f"{_KIND_LABELS.get(detected_kind, detected_kind)}."
        )

    return double_ext, spoofed, detail


def _mint_quarantine_token(base_dir: Path, file_path: Path, sha256: str) -> str:
    pending_path = base_dir / "guardian_pending.json"
    now = time.time()
    raw = _load_json(pending_path, {})
    pending: dict[str, Any] = raw if isinstance(raw, dict) else {}
    # Prune expired tokens
    pruned = {
        tok: meta
        for tok, meta in pending.items()
        if isinstance(meta, dict) and (now - float(meta.get("ts", 0))) < _TOKEN_TTL_SECONDS
    }
    if len(pruned) >= _MAX_PENDING_TOKENS:
        oldest = sorted(pruned.items(), key=lambda kv: float(kv[1].get("ts", 0)))
        for tok, _ in oldest[: len(pruned) - _MAX_PENDING_TOKENS + 1]:
            pruned.pop(tok, None)

    token = f"gq_{secrets.token_urlsafe(18)}"
    pruned[token] = {
        "path": str(file_path),
        "sha256": sha256,
        "ts": now,
        "created_at": _utc_now(),
    }
    _atomic_write_json(pending_path, pruned)
    return token


def _build_next_steps(
    verdict: str,
    target: Path,
    detected_kind: str,
    zip_report: dict[str, Any] | None,
) -> list[str]:
    steps: list[str] = []
    if verdict == "warning_mismatch":
        steps.append("Do not open or run this file until you verify who sent it.")
        steps.append("Use 'Quarantine File' to move it safely out of your folder (100% reversible).")
        if zip_report and zip_report.get("zip_slip_entries"):
            steps.append("Do not extract this archive — it contains paths that try to escape the folder.")
        return steps

    if verdict == "caution_installer":
        steps.append("Only run installers or scripts from sources you trust.")
        if target.suffix.lower() in (".exe", ".msi", ".appimage", ".deb", ".dmg"):
            steps.append("Use SiOS Compatibility Runner / Drop Anything to inspect how it runs safely.")
        steps.append("If unsure, quarantine it now — you can restore it in one click later.")
        return steps

    steps.append(f"Looks like a normal {_KIND_LABELS.get(detected_kind, 'file')}.")
    steps.append("Safe to open with your usual viewer or inspect with Drop Anything.")
    return steps


def inspect_download(
    path: str | Path,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Inspect a file inside the 6 Audit 4 allowlisted folders without executing or extracting it."""
    home = Path(home_dir) if home_dir is not None else Path.home()
    base = _resolve_base_dir(base_dir)

    ok, msg, target = _validate_allowlisted_path(str(path), home_dir=home, require_existing_file=True)
    if not ok or target is None:
        return {
            "ok": False,
            "refused": True,
            "verdict": "refused",
            "error": msg,
            "path": str(path),
        }

    st = os.lstat(str(target))
    sha256, header = _stream_sha256_and_header(target)
    detected_kind = _detect_magic_kind(header)
    executable_bit = bool(st.st_mode & 0o111)
    double_ext, spoofed, mismatch_detail = _analyze_extensions(target, detected_kind)

    zip_report: dict[str, Any] | None = None
    if target.suffix.lower() == ".zip" or detected_kind == "zip_archive":
        zip_report = _inspect_zip_readonly(target)

    reasons: list[str] = []
    if double_ext or spoofed:
        reasons.append(mismatch_detail)
    if zip_report and zip_report.get("zip_slip_entries"):
        reasons.append(
            f"Archive contains {len(zip_report['zip_slip_entries'])} path-traversal (zip-slip) entry(s)."
        )
    if zip_report and zip_report.get("nested_executables"):
        reasons.append(
            f"Archive contains {len(zip_report['nested_executables'])} nested executable file(s)."
        )
    if detected_kind in _EXEC_KINDS:
        reasons.append(f"Real file content is a {_KIND_LABELS.get(detected_kind, detected_kind)}.")
    if executable_bit:
        reasons.append("File has executable permission bits set.")

    if double_ext or spoofed or (zip_report and zip_report.get("zip_slip_entries")):
        verdict = "warning_mismatch"
        explanation = (
            "Warning: this file does not match what it claims to be or tries to escape its folder. "
            + " ".join(reasons)
        )
    elif (
        detected_kind in _EXEC_KINDS
        or executable_bit
        or target.suffix.lower() in _DANGEROUS_EXTS
        or (zip_report and zip_report.get("nested_executables"))
    ):
        verdict = "caution_installer"
        explanation = (
            "Caution: this looks like an installer, script, or archive with runnable files. "
            + (" ".join(reasons) if reasons else "Verify the source before running.")
        )
    else:
        verdict = "safe_document"
        explanation = (
            f"No disguises or traversal tricks found. This matches a normal "
            f"{_KIND_LABELS.get(detected_kind, detected_kind)}."
        )

    confirm_token = _mint_quarantine_token(base, target, sha256)
    next_steps = _build_next_steps(verdict, target, detected_kind, zip_report)

    return {
        "ok": True,
        "refused": False,
        "path": str(target),
        "filename": target.name,
        "size_bytes": int(st.st_size),
        "detected_kind": detected_kind,
        "detected_label": _KIND_LABELS.get(detected_kind, detected_kind),
        "extension": target.suffix.lower(),
        "double_extension": double_ext,
        "extension_spoofed": spoofed,
        "executable_bit": executable_bit,
        "sha256": sha256,
        "zip_report": zip_report,
        "verdict": verdict,
        "explanation": explanation,
        "reasons": reasons,
        "next_steps": next_steps,
        "confirm_token": confirm_token,
    }


def quarantine_download(
    confirm_token: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Move an inspected file into SIOS_HOME/quarantine/<batch_id>/ with 0o600 permissions."""
    token = str(confirm_token or "").strip()
    if not token:
        return {"ok": False, "error": "A single-use confirm_token is required to quarantine a file."}

    home = Path(home_dir) if home_dir is not None else Path.home()
    base = _resolve_base_dir(base_dir)
    pending_path = base / "guardian_pending.json"
    raw = _load_json(pending_path, {})
    pending: dict[str, Any] = raw if isinstance(raw, dict) else {}

    meta = pending.pop(token, None)
    # Persist consumption immediately so token is strictly single-use
    _atomic_write_json(pending_path, pending)

    if not isinstance(meta, dict):
        return {"ok": False, "error": "Invalid or already-used quarantine confirm_token."}
    if (time.time() - float(meta.get("ts", 0))) >= _TOKEN_TTL_SECONDS:
        return {"ok": False, "error": "Quarantine confirm_token has expired. Inspect the file again."}

    orig_str = str(meta.get("path") or "")
    ok, msg, target = _validate_allowlisted_path(orig_str, home_dir=home, require_existing_file=True)
    if not ok or target is None:
        return {"ok": False, "error": msg}

    st = os.lstat(str(target))
    orig_mode = stat.S_IMODE(st.st_mode)
    batch_id = f"q_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(4)}"
    q_root = base / "quarantine"
    q_dir = q_root / batch_id
    q_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(str(q_root), 0o700)
    os.chmod(str(q_dir), 0o700)

    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", target.name) or "quarantined_file"
    dest = q_dir / safe_name
    shutil.move(str(target), str(dest))
    os.chmod(str(dest), 0o600)

    history_path = base / "quarantine_history.json"
    hist_raw = _load_json(history_path, [])
    history: list[dict[str, Any]] = hist_raw if isinstance(hist_raw, list) else []
    receipt = {
        "batch_id": batch_id,
        "original_path": str(target),
        "quarantined_path": str(dest),
        "original_mode": orig_mode,
        "sha256": str(meta.get("sha256") or ""),
        "created_at": _utc_now(),
        "restored": False,
    }
    history.append(receipt)
    _atomic_write_json(history_path, history)

    return {
        "ok": True,
        "batch_id": batch_id,
        "original_path": str(target),
        "quarantined_path": str(dest),
        "mode": "0o600",
        "message": f"Quarantined '{target.name}' safely with execute permissions stripped (batch {batch_id}).",
    }


def _collision_safe_path(desired: Path) -> Path:
    if not desired.exists():
        return desired
    stem = desired.stem
    suffix = desired.suffix
    parent = desired.parent
    cand = parent / f"{stem} (restored){suffix}"
    if not cand.exists():
        return cand
    for idx in range(2, 1000):
        cand = parent / f"{stem} (restored {idx}){suffix}"
        if not cand.exists():
            return cand
    return parent / f"{stem} (restored {secrets.token_hex(3)}){suffix}"


def restore_quarantined(
    batch_id: str | None = None,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Restore a quarantined file back to its original allowlisted folder without overwriting."""
    home = Path(home_dir) if home_dir is not None else Path.home()
    base = _resolve_base_dir(base_dir)
    history_path = base / "quarantine_history.json"
    hist_raw = _load_json(history_path, [])
    history: list[dict[str, Any]] = hist_raw if isinstance(hist_raw, list) else []

    wanted = str(batch_id).strip() if batch_id else ""
    entry: dict[str, Any] | None = None
    for item in reversed(history):
        if not isinstance(item, dict) or item.get("restored"):
            continue
        if wanted and item.get("batch_id") != wanted:
            continue
        entry = item
        break

    if entry is None:
        return {
            "ok": False,
            "error": (
                f"No active quarantined item found for batch '{wanted}'."
                if wanted
                else "No quarantined files to restore."
            ),
        }

    q_path = Path(str(entry.get("quarantined_path") or ""))
    if not q_path.exists() or q_path.is_symlink():
        return {"ok": False, "error": "Quarantined file is missing or invalid."}

    orig_path = Path(str(entry.get("original_path") or ""))
    ok, msg, valid_orig = _validate_allowlisted_path(
        str(orig_path), home_dir=home, require_existing_file=False
    )
    if not ok or valid_orig is None:
        return {"ok": False, "error": f"Cannot restore: {msg}"}

    valid_orig.parent.mkdir(parents=True, exist_ok=True)
    dest = _collision_safe_path(valid_orig)
    shutil.move(str(q_path), str(dest))
    os.chmod(str(dest), 0o600)

    entry["restored"] = True
    entry["restored_at"] = _utc_now()
    entry["restored_path"] = str(dest)
    _atomic_write_json(history_path, history)

    return {
        "ok": True,
        "batch_id": str(entry["batch_id"]),
        "original_path": str(valid_orig),
        "restored_path": str(dest),
        "message": f"Restored '{dest.name}' back to {dest.parent}.",
    }
