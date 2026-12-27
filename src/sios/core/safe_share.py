"""Safe Share Privacy Scrubber & Reversible File Bundler (ADR 0113).

Helps everyday users share photos and files without leaking hidden EXIF/GPS/PNG
metadata or touching terminal zip commands.

Security invariants:
- Operates ONLY on regular files strictly inside the 6 Audit 4 allowlisted user
  folders (Downloads, Desktop, Documents, Pictures, Music, Videos).
- Resolves symlinks via os.path.realpath and refuses symlinks (file or ancestor
  inside home), hidden files/segments ('.' prefix), secret paths (~/.ssh,
  ~/.gnupg, ~/.aws, .env, etc.), and any path outside the allowlist.
- Pure-Python JPEG/PNG metadata inspection & stripping (zero external binaries,
  zero Pillow dependency).
- NEVER modifies or deletes original user files: writes a new collision-safe
  <stem>-clean.<ext> copy or ~/Documents/SiOS-Shared-<slug>.zip bundle.
- Single-use confirm_token required for clean-copy creation and zip bundling.
- One-click Undo removes ONLY the newly created copy or bundle recorded in
  SIOS_HOME/share_history.json (0o600).
- Zero sudo.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import struct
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
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")

_TOKEN_TTL_SECONDS = 1800
_MAX_PENDING_TOKENS = 64
_MAX_HISTORY_ITEMS = 100
_MAX_PHOTO_BYTES = 50 * 1024 * 1024
_MAX_BUNDLE_FILES = 20
_MAX_BUNDLE_TOTAL_BYTES = 100 * 1024 * 1024
_HASH_CHUNK_BYTES = 65536

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_META_CHUNKS: dict[bytes, str] = {
    b"eXIf": "PNG EXIF",
    b"tEXt": "PNG Text (tEXt)",
    b"zTXt": "PNG Compressed Text (zTXt)",
    b"iTXt": "PNG International Text (iTXt)",
}

_JPEG_STANDALONE_MARKERS = frozenset({0x00, 0x01, 0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8, 0xD9})
_JPEG_STRIP_MARKERS = frozenset({0xE1, 0xED, 0xFE})


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _human_size(num_bytes: int) -> str:
    size = float(max(0, int(num_bytes)))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{int(num_bytes)} B"


def _resolve_base_dir(base_dir: Path | str | None = None) -> Path:
    if base_dir is not None:
        return Path(base_dir)
    env = os.environ.get("SIOS_HOME")
    if env:
        return Path(env)
    return Path.home() / ".sios"


def _resolve_home_dir(home_dir: Path | str | None = None) -> Path:
    if home_dir is not None:
        return Path(home_dir)
    return Path.home()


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


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{secrets.token_hex(4)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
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


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _has_symlink_component(path: Path, stop_at: Path) -> bool:
    """Return True if path or any ancestor down to stop_at is a symlink."""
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
    if clean.startswith("~"):
        tail = clean[1:].lstrip("/")
        p_raw = home_real / tail if tail else home_real
    else:
        p_raw = Path(clean)
        if not p_raw.is_absolute():
            p_raw = home_real / p_raw

    blocked, why = is_secret_path(p_raw)
    if blocked:
        return False, f"Refused: {why}.", None

    if p_raw.is_symlink() or _has_symlink_component(p_raw, home_real):
        return False, "Refused: Safe Share does not touch symlinks.", None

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
            "Refused: Safe Share only works inside Downloads, Desktop, Documents, Pictures, Music, or Videos.",
            None,
        )

    if not rel.parts or rel.parts[0] not in ALLOWED_USER_HOME_DIRS:
        return (
            False,
            "Refused: Safe Share only works inside Downloads, Desktop, Documents, Pictures, Music, or Videos.",
            None,
        )

    if has_hidden_component(rel):
        return False, "Refused: hidden files and hidden folders cannot be shared or modified.", None

    if require_existing_file:
        if not real.exists():
            return False, "File not found inside your allowed user folders.", None
        try:
            st = os.lstat(str(real))
        except OSError:
            return False, "Refused: could not inspect that file safely.", None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return False, "Refused: Safe Share only operates on regular files.", None

    return True, "ok", real


def _tokens_path(base_dir: Path) -> Path:
    return base_dir / "share_tokens.json"


def _history_path(base_dir: Path) -> Path:
    return base_dir / "share_history.json"


def _issue_token(base_dir: Path, payload: dict[str, Any]) -> str:
    now = time.time()
    store = _load_json(_tokens_path(base_dir), {})
    if not isinstance(store, dict):
        store = {}
    # Prune expired tokens
    pruned = {
        k: v
        for k, v in store.items()
        if isinstance(v, dict) and float(v.get("expires_at", 0)) > now
    }
    if len(pruned) >= _MAX_PENDING_TOKENS:
        oldest = sorted(pruned.items(), key=lambda kv: float(kv[1].get("expires_at", 0)))
        for k, _ in oldest[: len(pruned) - _MAX_PENDING_TOKENS + 1]:
            pruned.pop(k, None)
    token = f"share_{secrets.token_urlsafe(18)}"
    entry = dict(payload)
    entry["issued_at"] = _utc_now()
    entry["expires_at"] = now + _TOKEN_TTL_SECONDS
    pruned[token] = entry
    _atomic_write_json(_tokens_path(base_dir), pruned)
    return token


def _consume_token(base_dir: Path, token: str, expected_action: str) -> tuple[bool, str, dict[str, Any] | None]:
    clean = str(token or "").strip()
    if not clean:
        return False, "Missing confirm_token. Preview or inspect first to get a single-use token.", None
    now = time.time()
    store = _load_json(_tokens_path(base_dir), {})
    if not isinstance(store, dict):
        return False, "Confirmation token is invalid or already used.", None
    entry = store.get(clean)
    if not isinstance(entry, dict):
        return False, "Confirmation token is invalid or already used.", None
    # Remove immediately (single-use)
    store.pop(clean, None)
    _atomic_write_json(_tokens_path(base_dir), store)
    if float(entry.get("expires_at", 0)) <= now:
        return False, "Confirmation token expired. Please inspect or preview again.", None
    if entry.get("action") != expected_action:
        return False, "Confirmation token does not match this action.", None
    return True, "ok", entry


def _append_history(base_dir: Path, receipt: dict[str, Any]) -> None:
    history = _load_json(_history_path(base_dir), [])
    if not isinstance(history, list):
        history = []
    history.append(receipt)
    if len(history) > _MAX_HISTORY_ITEMS:
        history = history[-_MAX_HISTORY_ITEMS:]
    _atomic_write_json(_history_path(base_dir), history)


def _collision_safe_path(directory: Path, stem: str, suffix: str) -> Path:
    candidate = directory / f"{stem}{suffix}"
    if not candidate.exists():
        return candidate
    for idx in range(2, 1000):
        candidate = directory / f"{stem}-{idx}{suffix}"
        if not candidate.exists():
            return candidate
    return directory / f"{stem}-{secrets.token_hex(3)}{suffix}"


def _parse_jpeg(data: bytes, *, strip: bool = False) -> tuple[bool, str, list[str], bytes]:
    """Parse JPEG marker segments in pure Python, detecting and optionally stripping metadata."""
    if len(data) < 4 or not data.startswith(b"\xff\xd8"):
        return False, "Not a valid JPEG image.", [], b""

    meta_found: list[str] = []
    out_parts: list[bytes] = [b"\xff\xd8"] if strip else []
    pos = 2
    n = len(data)
    saw_eoi = False

    while pos < n:
        if data[pos] != 0xFF:
            return False, "Malformed JPEG marker stream.", [], b""
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1

        if marker == 0xD9:  # EOI
            saw_eoi = True
            if strip:
                out_parts.append(b"\xff\xd9")
            break

        if marker in _JPEG_STANDALONE_MARKERS:
            if strip:
                out_parts.append(bytes([0xFF, marker]))
            continue

        if pos + 2 > n:
            return False, "Truncated JPEG segment header.", [], b""
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        if seg_len < 2 or pos + seg_len > n:
            return False, "Invalid JPEG segment length.", [], b""
        seg_body = data[pos + 2 : pos + seg_len]
        raw_seg = bytes([0xFF, marker]) + data[pos : pos + seg_len]
        pos += seg_len

        if marker == 0xDA:  # SOS — keep header + rest of scan data verbatim
            if strip:
                out_parts.append(raw_seg)
                out_parts.append(data[pos:])
            saw_eoi = data[pos:].endswith(b"\xff\xd9") or b"\xff\xd9" in data[pos:]
            break

        if marker == 0xE1:  # APP1 (EXIF / XMP)
            if seg_body.startswith(b"Exif\x00\x00"):
                if "EXIF" not in meta_found:
                    meta_found.append("EXIF")
                if (
                    b"GPS" in seg_body
                    or b"\x88\x25" in seg_body
                    or b"\x25\x88" in seg_body
                ):
                    if "GPS/Location" not in meta_found:
                        meta_found.append("GPS/Location")
            elif b"http://ns.adobe.com/xap/" in seg_body or b"XMP" in seg_body:
                if "XMP" not in meta_found:
                    meta_found.append("XMP")
            else:
                if "APP1" not in meta_found:
                    meta_found.append("APP1")
        elif marker == 0xED:  # APP13 (IPTC)
            if "IPTC" not in meta_found:
                meta_found.append("IPTC")
        elif marker == 0xFE:  # COM
            if "Comment" not in meta_found:
                meta_found.append("Comment")

        if strip and marker not in _JPEG_STRIP_MARKERS:
            out_parts.append(raw_seg)

    if not saw_eoi and strip:
        out_parts.append(b"\xff\xd9")

    cleaned = b"".join(out_parts) if strip else b""
    return True, "ok", meta_found, cleaned


def _parse_png(data: bytes, *, strip: bool = False) -> tuple[bool, str, list[str], bytes]:
    """Parse PNG chunks in pure Python, detecting and optionally stripping metadata chunks."""
    if len(data) < 8 or not data.startswith(_PNG_SIGNATURE):
        return False, "Not a valid PNG image.", [], b""

    meta_found: list[str] = []
    out_parts: list[bytes] = [_PNG_SIGNATURE] if strip else []
    pos = 8
    n = len(data)
    saw_ihdr = False
    saw_iend = False

    while pos < n:
        if pos + 12 > n:
            return False, "Truncated PNG chunk header.", [], b""
        chunk_len = struct.unpack(">I", data[pos : pos + 4])[0]
        chunk_type = data[pos + 4 : pos + 8]
        chunk_end = pos + 12 + chunk_len
        if chunk_end > n:
            return False, "Invalid PNG chunk length.", [], b""
        raw_chunk = data[pos:chunk_end]
        pos = chunk_end

        if chunk_type == b"IHDR":
            saw_ihdr = True
        if chunk_type == b"IEND":
            saw_iend = True

        if chunk_type in _PNG_META_CHUNKS:
            label = _PNG_META_CHUNKS[chunk_type]
            if label not in meta_found:
                meta_found.append(label)
            if strip:
                continue

        if strip:
            out_parts.append(raw_chunk)

        if chunk_type == b"IEND":
            break

    if not saw_ihdr or not saw_iend:
        return False, "Incomplete PNG structure (missing IHDR or IEND).", [], b""

    cleaned = b"".join(out_parts) if strip else b""
    return True, "ok", meta_found, cleaned


def inspect_share_privacy(
    raw_path: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Inspect a photo or allowlisted file for hidden metadata before sharing."""
    base = _resolve_base_dir(base_dir)
    home = _resolve_home_dir(home_dir)
    ok, msg, real = _validate_allowlisted_path(raw_path, home_dir=home, require_existing_file=True)
    if not ok or real is None:
        return {"ok": False, "refused": True, "error": msg}

    size_bytes = real.stat().st_size
    if size_bytes > _MAX_PHOTO_BYTES:
        return {
            "ok": False,
            "refused": True,
            "error": f"File is too large for Safe Share inspection ({_human_size(size_bytes)} > 50.0 MB).",
        }

    head = real.read_bytes()[:16]
    sha256 = _sha256_file(real)

    if head.startswith(b"\xff\xd8"):
        data = real.read_bytes()
        parsed, err, meta_types, _ = _parse_jpeg(data, strip=False)
        if not parsed:
            return {"ok": False, "refused": False, "error": err, "path": str(real)}
        has_meta = bool(meta_types)
        token = _issue_token(
            base,
            {"action": "clean_copy", "path": str(real), "sha256": sha256, "kind": "jpeg"},
        )
        if has_meta:
            summary = (
                f"Hidden photo metadata found in {real.name}: {', '.join(meta_types)}. "
                "You can make a clean copy without touching your original photo."
            )
        else:
            summary = f"{real.name} looks clean — no hidden EXIF, GPS, IPTC, or comment metadata found."
        return {
            "ok": True,
            "path": str(real),
            "file_name": real.name,
            "kind": "jpeg",
            "size_bytes": size_bytes,
            "size_human": _human_size(size_bytes),
            "sha256": sha256,
            "has_metadata": has_meta,
            "metadata_types": meta_types,
            "plain_summary": summary,
            "confirm_token": token,
        }

    if head.startswith(_PNG_SIGNATURE):
        data = real.read_bytes()
        parsed, err, meta_types, _ = _parse_png(data, strip=False)
        if not parsed:
            return {"ok": False, "refused": False, "error": err, "path": str(real)}
        has_meta = bool(meta_types)
        token = _issue_token(
            base,
            {"action": "clean_copy", "path": str(real), "sha256": sha256, "kind": "png"},
        )
        if has_meta:
            summary = (
                f"Hidden PNG metadata found in {real.name}: {', '.join(meta_types)}. "
                "You can make a clean copy without touching your original image."
            )
        else:
            summary = f"{real.name} looks clean — no hidden PNG text or EXIF chunks found."
        return {
            "ok": True,
            "path": str(real),
            "file_name": real.name,
            "kind": "png",
            "size_bytes": size_bytes,
            "size_human": _human_size(size_bytes),
            "sha256": sha256,
            "has_metadata": has_meta,
            "metadata_types": meta_types,
            "plain_summary": summary,
            "confirm_token": token,
        }

    return {
        "ok": True,
        "path": str(real),
        "file_name": real.name,
        "kind": "other",
        "size_bytes": size_bytes,
        "size_human": _human_size(size_bytes),
        "sha256": sha256,
        "has_metadata": False,
        "metadata_types": [],
        "plain_summary": (
            f"{real.name} ({_human_size(size_bytes)}) is not a JPEG or PNG photo, "
            "so no photo EXIF metadata applies. You can still bundle it safely for sharing."
        ),
        "confirm_token": None,
    }


def create_clean_copy(
    confirm_token: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Create a collision-safe metadata-stripped copy beside the original photo."""
    base = _resolve_base_dir(base_dir)
    home = _resolve_home_dir(home_dir)
    ok_tok, err_tok, entry = _consume_token(base, confirm_token, "clean_copy")
    if not ok_tok or entry is None:
        return {"ok": False, "refused": True, "error": err_tok}

    src_raw = str(entry.get("path") or "")
    ok, msg, real = _validate_allowlisted_path(src_raw, home_dir=home, require_existing_file=True)
    if not ok or real is None:
        return {"ok": False, "refused": True, "error": msg}

    if _sha256_file(real) != entry.get("sha256"):
        return {
            "ok": False,
            "refused": True,
            "error": "The file changed since inspection. Please inspect it again before creating a clean copy.",
        }

    data = real.read_bytes()
    kind = str(entry.get("kind") or "")
    if kind == "jpeg":
        parsed, err, meta_types, cleaned = _parse_jpeg(data, strip=True)
    elif kind == "png":
        parsed, err, meta_types, cleaned = _parse_png(data, strip=True)
    else:
        return {"ok": False, "refused": True, "error": "Clean copy is only supported for JPEG and PNG photos."}

    if not parsed or not cleaned:
        return {"ok": False, "refused": False, "error": err or "Could not strip metadata safely."}

    out_path = _collision_safe_path(real.parent, f"{real.stem}-clean", real.suffix)
    _atomic_write_bytes(out_path, cleaned)

    batch_id = f"share-clean-{secrets.token_hex(4)}"
    receipt = {
        "batch_id": batch_id,
        "kind": "clean_copy",
        "created_at": _utc_now(),
        "source_path": str(real),
        "output_path": str(out_path),
        "removed_metadata": meta_types,
        "undone": False,
    }
    _append_history(base, receipt)

    return {
        "ok": True,
        "batch_id": batch_id,
        "source_path": str(real),
        "output_path": str(out_path),
        "output_name": out_path.name,
        "original_untouched": True,
        "removed_metadata": meta_types,
        "size_bytes": len(cleaned),
        "size_human": _human_size(len(cleaned)),
        "plain_summary": (
            f"Created clean copy {out_path.name} ({_human_size(len(cleaned))}). "
            "Your original photo was not modified."
        ),
    }


def _safe_bundle_slug(bundle_name: str | None) -> str:
    raw = str(bundle_name or "").strip()
    if raw:
        slug = _SAFE_SLUG_RE.sub("-", raw).strip("-_")[:40]
        if slug:
            return slug
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _build_flat_member_names(paths: list[Path]) -> list[str]:
    used: set[str] = set()
    names: list[str] = []
    for p in paths:
        base_name = p.name.replace("/", "_").replace("\\", "_")
        if base_name in ("", ".", "..") or base_name.startswith("."):
            base_name = f"file-{len(names) + 1}"
        candidate = base_name
        if candidate.lower() in used:
            stem = Path(base_name).stem
            suffix = Path(base_name).suffix
            for idx in range(2, 1000):
                alt = f"{stem}-{idx}{suffix}"
                if alt.lower() not in used:
                    candidate = alt
                    break
        used.add(candidate.lower())
        names.append(candidate)
    return names


def request_bundle(
    paths: list[str],
    *,
    bundle_name: str | None = None,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Validate 1-20 allowlisted files and return a preview + single-use confirm_token."""
    base = _resolve_base_dir(base_dir)
    home = _resolve_home_dir(home_dir)
    if not isinstance(paths, list) or not paths:
        return {"ok": False, "refused": True, "error": "Provide 1 to 20 file paths inside your standard user folders."}
    if len(paths) > _MAX_BUNDLE_FILES:
        return {
            "ok": False,
            "refused": True,
            "error": f"Refused: a Safe Share bundle can include at most {_MAX_BUNDLE_FILES} files at once.",
        }

    resolved: list[Path] = []
    seen_real: set[str] = set()
    total_bytes = 0
    for raw in paths:
        ok, msg, real = _validate_allowlisted_path(str(raw), home_dir=home, require_existing_file=True)
        if not ok or real is None:
            return {"ok": False, "refused": True, "error": msg}
        key = str(real)
        if key in seen_real:
            continue
        seen_real.add(key)
        sz = real.stat().st_size
        total_bytes += sz
        if total_bytes > _MAX_BUNDLE_TOTAL_BYTES:
            return {
                "ok": False,
                "refused": True,
                "error": "Refused: selected files exceed the 100.0 MB Safe Share bundle limit.",
            }
        resolved.append(real)

    if not resolved:
        return {"ok": False, "refused": True, "error": "No valid files selected to bundle."}

    member_names = _build_flat_member_names(resolved)
    slug = _safe_bundle_slug(bundle_name)
    home_real = Path(os.path.realpath(str(home)))
    docs_dir = home_real / "Documents"
    preview_target = _collision_safe_path(docs_dir, f"SiOS-Shared-{slug}", ".zip")

    token = _issue_token(
        base,
        {
            "action": "bundle",
            "paths": [str(p) for p in resolved],
            "member_names": member_names,
            "slug": slug,
        },
    )

    return {
        "ok": True,
        "needs_confirm": True,
        "confirm_token": token,
        "file_count": len(resolved),
        "total_bytes": total_bytes,
        "total_human": _human_size(total_bytes),
        "files": [
            {"path": str(p), "member_name": m, "size_bytes": p.stat().st_size}
            for p, m in zip(resolved, member_names)
        ],
        "target_preview": str(preview_target),
        "plain_summary": (
            f"Ready to bundle {len(resolved)} file(s) ({_human_size(total_bytes)}) into "
            f"{preview_target.name} inside Documents. Confirm to create the zip."
        ),
    }


def apply_bundle(
    confirm_token: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Create the confirmed Safe Share zip bundle inside ~/Documents."""
    base = _resolve_base_dir(base_dir)
    home = _resolve_home_dir(home_dir)
    ok_tok, err_tok, entry = _consume_token(base, confirm_token, "bundle")
    if not ok_tok or entry is None:
        return {"ok": False, "refused": True, "error": err_tok}

    raw_paths = entry.get("paths") or []
    member_names = entry.get("member_names") or []
    if not isinstance(raw_paths, list) or not raw_paths or len(raw_paths) != len(member_names):
        return {"ok": False, "refused": True, "error": "Invalid bundle confirmation payload."}

    resolved: list[Path] = []
    total_bytes = 0
    for raw in raw_paths:
        ok, msg, real = _validate_allowlisted_path(str(raw), home_dir=home, require_existing_file=True)
        if not ok or real is None:
            return {"ok": False, "refused": True, "error": msg}
        total_bytes += real.stat().st_size
        if total_bytes > _MAX_BUNDLE_TOTAL_BYTES:
            return {"ok": False, "refused": True, "error": "Refused: bundle exceeds 100.0 MB limit."}
        resolved.append(real)

    home_real = Path(os.path.realpath(str(home)))
    docs_dir = home_real / "Documents"
    if docs_dir.is_symlink() or _has_symlink_component(docs_dir, home_real):
        return {"ok": False, "refused": True, "error": "Refused: Documents folder cannot be a symlink."}
    docs_dir.mkdir(parents=True, exist_ok=True)

    slug = _safe_bundle_slug(str(entry.get("slug") or ""))
    out_path = _collision_safe_path(docs_dir, f"SiOS-Shared-{slug}", ".zip")
    tmp_zip = out_path.with_suffix(f".{secrets.token_hex(4)}.tmp")

    safe_members: list[str] = []
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for src, mname in zip(resolved, member_names):
                flat = Path(str(mname)).name
                if "/" in flat or "\\" in flat or flat in ("", ".", ".."):
                    flat = src.name
                zf.write(src, arcname=flat)
                safe_members.append(flat)
        os.chmod(str(tmp_zip), 0o600)
        os.replace(str(tmp_zip), str(out_path))
        os.chmod(str(out_path), 0o600)
    except OSError as exc:
        try:
            if tmp_zip.exists():
                tmp_zip.unlink()
        except OSError:
            pass
        return {"ok": False, "refused": False, "error": f"Could not create bundle: {exc}"}

    zip_size = out_path.stat().st_size
    batch_id = f"share-zip-{secrets.token_hex(4)}"
    receipt = {
        "batch_id": batch_id,
        "kind": "bundle",
        "created_at": _utc_now(),
        "source_paths": [str(p) for p in resolved],
        "output_path": str(out_path),
        "member_names": safe_members,
        "undone": False,
    }
    _append_history(base, receipt)

    return {
        "ok": True,
        "batch_id": batch_id,
        "output_path": str(out_path),
        "output_name": out_path.name,
        "file_count": len(resolved),
        "member_names": safe_members,
        "size_bytes": zip_size,
        "size_human": _human_size(zip_size),
        "originals_untouched": True,
        "plain_summary": (
            f"Created {out_path.name} ({_human_size(zip_size)}) with {len(resolved)} file(s). "
            "All original files remain untouched."
        ),
    }


def undo_last_share(
    batch_id: str | None = None,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Remove ONLY the newly created clean copy or zip bundle from share_history.json."""
    base = _resolve_base_dir(base_dir)
    home = _resolve_home_dir(home_dir)
    history = _load_json(_history_path(base), [])
    if not isinstance(history, list) or not history:
        return {"ok": False, "refused": False, "error": "No Safe Share copy or bundle found to undo."}

    target_idx: int | None = None
    want = str(batch_id or "").strip()
    for idx in range(len(history) - 1, -1, -1):
        item = history[idx]
        if not isinstance(item, dict) or item.get("undone"):
            continue
        if want and item.get("batch_id") != want:
            continue
        target_idx = idx
        break

    if target_idx is None:
        return {"ok": False, "refused": False, "error": "No active Safe Share action found to undo."}

    rec = history[target_idx]
    out_raw = str(rec.get("output_path") or "")
    ok, msg, out_real = _validate_allowlisted_path(out_raw, home_dir=home, require_existing_file=False)
    if not ok or out_real is None:
        return {"ok": False, "refused": True, "error": f"Undo refused for safety: {msg}"}

    # Double-check we never delete an original source file
    sources = set()
    if rec.get("source_path"):
        sources.add(os.path.realpath(str(rec["source_path"])))
    for sp in rec.get("source_paths") or []:
        sources.add(os.path.realpath(str(sp)))
    if str(out_real) in sources:
        return {"ok": False, "refused": True, "error": "Undo refused: output path matches an original file."}

    removed = False
    if out_real.exists():
        st = os.lstat(str(out_real))
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return {"ok": False, "refused": True, "error": "Undo refused: target is not a regular file."}
        out_real.unlink()
        removed = True

    rec["undone"] = True
    rec["undone_at"] = _utc_now()
    history[target_idx] = rec
    _atomic_write_json(_history_path(base), history)

    return {
        "ok": True,
        "batch_id": rec.get("batch_id"),
        "kind": rec.get("kind"),
        "removed_path": str(out_real),
        "removed_existed": removed,
        "originals_untouched": True,
        "plain_summary": (
            f"Undid Safe Share ({rec.get('batch_id')}): removed {out_real.name}. "
            "Your original files were never touched."
        ),
    }
