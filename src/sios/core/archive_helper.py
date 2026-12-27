"""Safe Archive & Zip Helper (ADR 0118).

Stdlib-only (.zip, .tar, .tar.gz, .tgz, .tar.bz2, .tar.xz) archive inspector,
extractor, and zip creator with strict Audit 4 user-folder allowlist
enforcement, zip-slip / tar-slip / zip-bomb protection, single-use confirmation
tokens, and reversible undo (moves newly created archives or extracted folders
to SIOS_HOME/trash/archive-<id>/ without ever deleting originals).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
import tarfile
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
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

MAX_ARCHIVE_COMPRESSED_BYTES = 100 * 1024 * 1024  # 100 MiB
MAX_ARCHIVE_MEMBERS = 1000
MAX_UNCOMPRESSED_BYTES = 256 * 1024 * 1024  # 256 MiB
STREAM_CHUNK_BYTES = 64 * 1024  # 64 KiB
SAMPLE_ENTRIES_LIMIT = 50
_TOKEN_TTL_SECONDS = 1800
_MAX_PENDING_TOKENS = 64
_MAX_HISTORY_ENTRIES = 50

SUPPORTED_EXTENSIONS = (".tar.gz", ".tar.bz2", ".tar.xz", ".tgz", ".tar", ".zip")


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


def _resolve_sios_home(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home).expanduser().resolve()
    env = os.environ.get("SIOS_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".sios").resolve()


def _resolve_home_dir(home_dir: Path | str | None = None) -> Path:
    if home_dir is not None:
        return Path(home_dir).expanduser().resolve()
    return Path.home().resolve()


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _has_symlink_component(raw_path: Path, stop_at: Path) -> bool:
    cur = raw_path
    stop_real = Path(os.path.realpath(str(stop_at)))
    seen: set[str] = set()
    while True:
        key = str(cur)
        if key in seen:
            break
        seen.add(key)
        try:
            if cur.is_symlink():
                return True
        except OSError:
            return True
        try:
            if Path(os.path.realpath(str(cur))) == stop_real:
                break
        except OSError:
            pass
        if cur.parent == cur:
            break
        cur = cur.parent
    return False


def _trash_root(sios_home: Path) -> Path:
    return sios_home / "trash"


def _history_path(sios_home: Path) -> Path:
    return sios_home / "archive_history.json"


def _tokens_path(sios_home: Path) -> Path:
    return sios_home / "archive_tokens.json"


def _write_json_0600(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    raw = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
        os.chmod(str(tmp), 0o600)
        os.replace(str(tmp), str(path))
        os.chmod(str(path), 0o600)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return dict(default)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else dict(default)
    except Exception:
        return dict(default)


def _validate_allowlisted_path(
    raw: str | Path,
    *,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
    require_existing_file: bool = False,
    require_existing_dir: bool = False,
    max_file_bytes: int | None = None,
) -> tuple[bool, str, Path | None]:
    raw_str = str(raw or "").strip()
    if not raw_str:
        return False, "Please provide a file or folder path inside your user folders.", None
    if "\x00" in raw_str or _SHELL_META_RE.search(raw_str):
        return False, "Refused: path contains unsafe control or shell characters.", None

    p_raw = Path(raw_str).expanduser()
    if ".." in p_raw.parts:
        return False, "Refused: path traversal ('..') is not allowed.", None

    home_real = Path(os.path.realpath(str(_resolve_home_dir(home_dir))))
    sios_real = Path(os.path.realpath(str(_resolve_sios_home(sios_home))))

    if not p_raw.is_absolute():
        p_raw = home_real / p_raw

    if is_secret_path(p_raw)[0]:
        return False, "Refused: secret or credential paths cannot be accessed.", None

    real = Path(os.path.realpath(str(p_raw)))
    if is_secret_path(real)[0]:
        return False, "Refused: secret or credential paths cannot be accessed.", None

    in_sios_home = _is_within(real, sios_real)
    if in_sios_home:
        if _has_symlink_component(p_raw, sios_real):
            return False, "Refused: symlinks are not allowed.", None
        rel_sios = real.relative_to(sios_real)
        if has_hidden_component(rel_sios):
            return False, "Refused: hidden files and hidden folders cannot be accessed.", None
        trash_real = Path(os.path.realpath(str(_trash_root(sios_real))))
        if _is_within(real, trash_real):
            return False, "Refused: internal trash folder cannot be targeted.", None
    else:
        if _has_symlink_component(p_raw, home_real):
            return False, "Refused: symlinks are not allowed.", None
        allowed, req_confirm, access_why = check_user_file_access(
            p_raw,
            operation="read",
            confirmed=False,
            home_dir=home_real,
        )
        if not allowed or req_confirm:
            return False, f"Refused: {access_why}", None
        try:
            rel_home = real.relative_to(home_real)
        except ValueError:
            return (
                False,
                "Refused: Archive Helper only works inside Desktop, Documents, Downloads, Pictures, Music, Videos, or SIOS_HOME.",
                None,
            )
        if not rel_home.parts or rel_home.parts[0] not in ALLOWED_USER_HOME_DIRS:
            return (
                False,
                "Refused: Archive Helper only works inside Desktop, Documents, Downloads, Pictures, Music, Videos, or SIOS_HOME.",
                None,
            )
        if has_hidden_component(rel_home):
            return False, "Refused: hidden files and hidden folders cannot be accessed.", None

    if require_existing_dir:
        if not real.exists() or not real.is_dir() or real.is_symlink():
            return False, "Refused: output folder must be an existing allowlisted directory.", None
        return True, "ok", real

    if require_existing_file:
        if not real.exists():
            return False, "File not found inside your allowed user folders.", None
        try:
            st = os.lstat(str(real))
        except OSError:
            return False, "Refused: could not inspect file safely.", None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return False, "Refused: Archive Helper only operates on regular files.", None
        if max_file_bytes is not None and st.st_size > max_file_bytes:
            return (
                False,
                f"Refused: archive exceeds the {_human_size(max_file_bytes)} safety limit.",
                None,
            )
        return True, "ok", real

    return True, "ok", real


def _detect_archive_format(path: Path) -> str | None:
    low = path.name.lower()
    if low.endswith(".tar.gz") or low.endswith(".tgz"):
        return "tar.gz"
    if low.endswith(".tar.bz2"):
        return "tar.bz2"
    if low.endswith(".tar.xz"):
        return "tar.xz"
    if low.endswith(".tar"):
        return "tar"
    if low.endswith(".zip"):
        return "zip"
    return None


def _archive_stem(path: Path) -> str:
    name = path.name
    low = name.lower()
    for ext in SUPPORTED_EXTENSIONS:
        if low.endswith(ext):
            stem = name[: -len(ext)]
            break
    else:
        stem = path.stem
    cleaned = _SAFE_NAME_RE.sub("_", stem).strip("._")
    return cleaned or "extracted_archive"


def _collision_safe_dir(parent: Path, base_name: str) -> Path:
    cand = parent / base_name
    if not cand.exists():
        return cand
    for idx in range(2, 1000):
        cand = parent / f"{base_name}-{idx}"
        if not cand.exists():
            return cand
    return parent / f"{base_name}-{secrets.token_hex(4)}"


def _collision_safe_zip(parent: Path, base_name: str) -> Path:
    clean = _SAFE_NAME_RE.sub("_", base_name).strip("._")
    if clean.lower().endswith(".zip"):
        clean = clean[:-4]
    clean = clean or "archive"
    cand = parent / f"{clean}.zip"
    if not cand.exists():
        return cand
    for idx in range(2, 1000):
        cand = parent / f"{clean}-{idx}.zip"
        if not cand.exists():
            return cand
    return parent / f"{clean}-{secrets.token_hex(4)}.zip"


def _validate_member_relpath(member_name: str) -> tuple[bool, str, Path | None]:
    if not member_name or "\x00" in member_name:
        return False, "empty or null-byte member name", None
    norm = member_name.replace("\\", "/")
    if norm.startswith("/") or _WIN_DRIVE_RE.match(norm):
        return False, f"absolute path or drive prefix in member '{member_name}'", None
    parts = [p for p in norm.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        return False, f"path traversal ('..') in member '{member_name}'", None
    if not parts:
        return True, "ok", Path(".")
    rel = Path(*parts)
    if rel.is_absolute():
        return False, f"absolute member path '{member_name}'", None
    return True, "ok", rel


def _zip_member_is_special(info: zipfile.ZipInfo) -> str | None:
    mode = (info.external_attr >> 16) & 0o170000
    if not mode:
        return None
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISFIFO(mode):
        return "fifo"
    if stat.S_ISBLK(mode) or stat.S_ISCHR(mode):
        return "device"
    if stat.S_ISSOCK(mode):
        return "socket"
    return None


def _inspect_zip(path: Path) -> dict[str, Any]:
    warnings: list[str] = []
    entries: list[dict[str, Any]] = []
    total_uncompressed = 0
    file_count = 0
    dir_count = 0
    member_count = 0

    with zipfile.ZipFile(path, "r") as zf:
        infos = zf.infolist()
        member_count = len(infos)
        if member_count > MAX_ARCHIVE_MEMBERS:
            warnings.append(
                f"Archive has {member_count} entries, exceeding the safety cap of {MAX_ARCHIVE_MEMBERS}."
            )
        for info in infos:
            is_dir = info.is_dir()
            if is_dir:
                dir_count += 1
            else:
                file_count += 1
            size = max(0, int(info.file_size))
            total_uncompressed += size
            special = _zip_member_is_special(info)
            if special:
                warnings.append(f"Unsafe {special} member refused: {info.filename}")
            ok_rel, why_rel, _ = _validate_member_relpath(info.filename)
            if not ok_rel:
                warnings.append(f"Unsafe member path refused: {why_rel}")
            if len(entries) < SAMPLE_ENTRIES_LIMIT:
                entries.append(
                    {
                        "name": info.filename,
                        "is_dir": is_dir,
                        "size_bytes": size,
                        "size_human": _human_size(size),
                    }
                )

    if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
        warnings.append(
            f"Uncompressed size ({_human_size(total_uncompressed)}) exceeds the {_human_size(MAX_UNCOMPRESSED_BYTES)} zip-bomb safety cap."
        )

    return {
        "member_count": member_count,
        "file_count": file_count,
        "dir_count": dir_count,
        "total_uncompressed_bytes": total_uncompressed,
        "entries": entries,
        "warnings": warnings,
    }


def _inspect_tar(path: Path) -> dict[str, Any]:
    warnings: list[str] = []
    entries: list[dict[str, Any]] = []
    total_uncompressed = 0
    file_count = 0
    dir_count = 0
    member_count = 0

    with tarfile.open(path, "r:*") as tf:
        members = tf.getmembers()
        member_count = len(members)
        if member_count > MAX_ARCHIVE_MEMBERS:
            warnings.append(
                f"Archive has {member_count} entries, exceeding the safety cap of {MAX_ARCHIVE_MEMBERS}."
            )
        for info in members:
            if info.issym():
                warnings.append(f"Unsafe symlink member refused: {info.name}")
            elif info.islnk():
                warnings.append(f"Unsafe hardlink member refused: {info.name}")
            elif info.isfifo() or info.isdev() or info.ischr() or info.isblk():
                warnings.append(f"Unsafe special device/FIFO member refused: {info.name}")
            elif not (info.isfile() or info.isdir()):
                warnings.append(f"Unsupported non-regular member refused: {info.name}")

            if info.isdir():
                dir_count += 1
            elif info.isfile():
                file_count += 1

            size = max(0, int(info.size))
            total_uncompressed += size

            ok_rel, why_rel, _ = _validate_member_relpath(info.name)
            if not ok_rel:
                warnings.append(f"Unsafe member path refused: {why_rel}")

            if len(entries) < SAMPLE_ENTRIES_LIMIT:
                entries.append(
                    {
                        "name": info.name,
                        "is_dir": info.isdir(),
                        "size_bytes": size,
                        "size_human": _human_size(size),
                    }
                )

    if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
        warnings.append(
            f"Uncompressed size ({_human_size(total_uncompressed)}) exceeds the {_human_size(MAX_UNCOMPRESSED_BYTES)} zip-bomb safety cap."
        )

    return {
        "member_count": member_count,
        "file_count": file_count,
        "dir_count": dir_count,
        "total_uncompressed_bytes": total_uncompressed,
        "entries": entries,
        "warnings": warnings,
    }


def _issue_token(sios_home: Path, payload: dict[str, Any]) -> str:
    store = _read_json(_tokens_path(sios_home), {"tokens": {}})
    tokens = store.get("tokens")
    if not isinstance(tokens, dict):
        tokens = {}
    now = time.time()
    fresh = {
        k: v
        for k, v in tokens.items()
        if isinstance(v, dict) and float(v.get("expires_at", 0)) > now
    }
    if len(fresh) >= _MAX_PENDING_TOKENS:
        oldest = sorted(fresh.items(), key=lambda kv: float(kv[1].get("expires_at", 0)))
        for k, _ in oldest[: len(fresh) - _MAX_PENDING_TOKENS + 1]:
            fresh.pop(k, None)
    tok = f"arc_{secrets.token_urlsafe(18)}"
    fresh[tok] = {**payload, "created_at": _utc_now(), "expires_at": now + _TOKEN_TTL_SECONDS}
    _write_json_0600(_tokens_path(sios_home), {"tokens": fresh})
    return tok


def _consume_token(sios_home: Path, confirm_token: str, expected_kind: str) -> tuple[bool, str, dict[str, Any] | None]:
    tok = str(confirm_token or "").strip()
    if not tok:
        return False, "Missing confirmation token. Please run preview first.", None
    store = _read_json(_tokens_path(sios_home), {"tokens": {}})
    tokens = store.get("tokens")
    if not isinstance(tokens, dict) or tok not in tokens:
        return False, "Confirmation token is invalid or already used. Please preview again.", None
    entry = tokens.pop(tok)
    _write_json_0600(_tokens_path(sios_home), {"tokens": tokens})
    if not isinstance(entry, dict):
        return False, "Confirmation token is corrupted. Please preview again.", None
    if float(entry.get("expires_at", 0)) <= time.time():
        return False, "Confirmation token expired. Please preview again.", None
    if entry.get("kind") != expected_kind:
        return False, "Confirmation token does not match this archive action.", None
    return True, "ok", entry


def _append_history(sios_home: Path, entry: dict[str, Any]) -> None:
    store = _read_json(_history_path(sios_home), {"entries": []})
    items = store.get("entries")
    if not isinstance(items, list):
        items = []
    items.append(entry)
    if len(items) > _MAX_HISTORY_ENTRIES:
        items = items[-_MAX_HISTORY_ENTRIES:]
    _write_json_0600(_history_path(sios_home), {"entries": items})


def inspect_archive(
    archive_path: str | Path,
    *,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Read-only safety inspection of a .zip or .tar* archive."""
    ok, why, real_path = _validate_allowlisted_path(
        archive_path,
        sios_home=sios_home,
        home_dir=home_dir,
        require_existing_file=True,
        max_file_bytes=MAX_ARCHIVE_COMPRESSED_BYTES,
    )
    if not ok or real_path is None:
        return {"ok": False, "safe": False, "error": why}

    fmt = _detect_archive_format(real_path)
    if fmt is None:
        return {
            "ok": False,
            "safe": False,
            "error": "Unsupported archive format. Supported: .zip, .tar, .tar.gz, .tgz, .tar.bz2, .tar.xz.",
        }

    compressed_bytes = int(real_path.stat().st_size)
    try:
        details = _inspect_zip(real_path) if fmt == "zip" else _inspect_tar(real_path)
    except (zipfile.BadZipFile, tarfile.TarError, OSError) as exc:
        return {
            "ok": False,
            "safe": False,
            "error": f"Could not read archive safely: {exc}",
        }

    warnings: list[str] = details["warnings"]
    safe = len(warnings) == 0
    total_uncomp = int(details["total_uncompressed_bytes"])
    if safe:
        summary = (
            f"Safe {fmt} archive ({details['file_count']} file(s), "
            f"{_human_size(total_uncomp)} uncompressed, {_human_size(compressed_bytes)} compressed)."
        )
    else:
        summary = (
            f"Blocked unsafe {fmt} archive: {len(warnings)} safety issue(s) found "
            f"(first: {warnings[0]})."
        )

    return {
        "ok": True,
        "safe": safe,
        "format": fmt,
        "archive_path": str(real_path),
        "compressed_bytes": compressed_bytes,
        "compressed_human": _human_size(compressed_bytes),
        "member_count": details["member_count"],
        "file_count": details["file_count"],
        "dir_count": details["dir_count"],
        "total_uncompressed_bytes": total_uncomp,
        "uncompressed_human": _human_size(total_uncomp),
        "entries": details["entries"],
        "warnings": warnings,
        "summary": summary,
    }


def preview_extract_archive(
    archive_path: str | Path,
    output_dir: str | Path | None = None,
    *,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Safety-check an archive and preview extraction into a collision-safe new subfolder."""
    insp = inspect_archive(archive_path, sios_home=sios_home, home_dir=home_dir)
    if not insp.get("ok"):
        return insp
    if not insp.get("safe"):
        return {
            "ok": False,
            "safe": False,
            "warnings": insp.get("warnings", []),
            "error": insp.get("summary") or "Refused: archive failed safety checks.",
        }

    real_archive = Path(str(insp["archive_path"]))
    if output_dir is not None and str(output_dir).strip():
        ok_dir, why_dir, parent_dir = _validate_allowlisted_path(
            output_dir,
            sios_home=sios_home,
            home_dir=home_dir,
            require_existing_dir=True,
        )
        if not ok_dir or parent_dir is None:
            return {"ok": False, "error": why_dir}
    else:
        parent_dir = real_archive.parent

    target_dir = _collision_safe_dir(parent_dir, _archive_stem(real_archive))
    sios_real = _resolve_sios_home(sios_home)
    token = _issue_token(
        sios_real,
        {
            "kind": "extract",
            "archive_path": str(real_archive),
            "target_dir": str(target_dir),
            "format": insp["format"],
        },
    )

    return {
        "ok": True,
        "safe": True,
        "confirm_token": token,
        "archive_path": str(real_archive),
        "target_dir": str(target_dir),
        "format": insp["format"],
        "member_count": insp["member_count"],
        "file_count": insp["file_count"],
        "total_uncompressed_bytes": insp["total_uncompressed_bytes"],
        "uncompressed_human": insp["uncompressed_human"],
        "summary": (
            f"Ready to extract {insp['file_count']} file(s) ({insp['uncompressed_human']}) "
            f"into new folder {target_dir.name}."
        ),
    }


def _stream_copy_limited(src_fh: Any, dst_path: Path, remaining_budget: int) -> int:
    written = 0
    with dst_path.open("wb") as out_fh:
        while True:
            chunk = src_fh.read(STREAM_CHUNK_BYTES)
            if not chunk:
                break
            written += len(chunk)
            if written > remaining_budget:
                raise ValueError(
                    f"Extracted data exceeded the {_human_size(MAX_UNCOMPRESSED_BYTES)} zip-bomb safety cap."
                )
            out_fh.write(chunk)
    return written


def _extract_zip_safe(archive_path: Path, target_dir: Path) -> tuple[int, int]:
    target_real = target_dir.resolve()
    files_extracted = 0
    bytes_written = 0

    with zipfile.ZipFile(archive_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ARCHIVE_MEMBERS:
            raise ValueError(f"Archive exceeds {MAX_ARCHIVE_MEMBERS} members.")
        for info in infos:
            special = _zip_member_is_special(info)
            if special:
                raise ValueError(f"Refused unsafe {special} member: {info.filename}")
            ok_rel, why_rel, rel = _validate_member_relpath(info.filename)
            if not ok_rel or rel is None:
                raise ValueError(f"Refused unsafe member path: {why_rel}")
            if str(rel) == ".":
                continue
            dest = (target_real / rel).resolve()
            if not _is_within(dest, target_real):
                raise ValueError(f"Refused zip-slip path outside target folder: {info.filename}")
            if info.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_fh:
                wrote = _stream_copy_limited(src_fh, dest, MAX_UNCOMPRESSED_BYTES - bytes_written)
            bytes_written += wrote
            files_extracted += 1

    return files_extracted, bytes_written


def _extract_tar_safe(archive_path: Path, target_dir: Path) -> tuple[int, int]:
    target_real = target_dir.resolve()
    files_extracted = 0
    bytes_written = 0

    with tarfile.open(archive_path, "r:*") as tf:
        members = tf.getmembers()
        if len(members) > MAX_ARCHIVE_MEMBERS:
            raise ValueError(f"Archive exceeds {MAX_ARCHIVE_MEMBERS} members.")
        for info in members:
            if info.issym() or info.islnk() or info.isfifo() or info.isdev() or info.ischr() or info.isblk():
                raise ValueError(f"Refused unsafe tar member: {info.name}")
            if not (info.isfile() or info.isdir()):
                raise ValueError(f"Refused unsupported tar member: {info.name}")
            ok_rel, why_rel, rel = _validate_member_relpath(info.name)
            if not ok_rel or rel is None:
                raise ValueError(f"Refused unsafe member path: {why_rel}")
            if str(rel) == ".":
                continue
            dest = (target_real / rel).resolve()
            if not _is_within(dest, target_real):
                raise ValueError(f"Refused tar-slip path outside target folder: {info.name}")
            if info.isdir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            src_fh = tf.extractfile(info)
            if src_fh is None:
                continue
            with src_fh:
                wrote = _stream_copy_limited(src_fh, dest, MAX_UNCOMPRESSED_BYTES - bytes_written)
            bytes_written += wrote
            files_extracted += 1

    return files_extracted, bytes_written


def execute_extract_archive(
    confirm_token: str,
    *,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Consume single-use token and safely extract archive with streaming size-cap enforcement."""
    sios_real = _resolve_sios_home(sios_home)
    ok_tok, why_tok, entry = _consume_token(sios_real, confirm_token, "extract")
    if not ok_tok or entry is None:
        return {"ok": False, "error": why_tok}

    archive_path = Path(str(entry["archive_path"]))
    insp = inspect_archive(archive_path, sios_home=sios_real, home_dir=home_dir)
    if not insp.get("ok") or not insp.get("safe"):
        return {
            "ok": False,
            "error": insp.get("error") or insp.get("summary") or "Archive failed re-validation.",
        }

    planned_target = Path(str(entry["target_dir"]))
    target_dir = _collision_safe_dir(planned_target.parent, planned_target.name)
    target_dir.mkdir(parents=True, exist_ok=False)

    try:
        if insp["format"] == "zip":
            files_extracted, bytes_written = _extract_zip_safe(archive_path, target_dir)
        else:
            files_extracted, bytes_written = _extract_tar_safe(archive_path, target_dir)
    except Exception as exc:
        shutil.rmtree(target_dir, ignore_errors=True)
        return {"ok": False, "error": f"Extraction aborted safely: {exc}"}

    undo_id = f"arc-{secrets.token_hex(6)}"
    _append_history(
        sios_real,
        {
            "undo_id": undo_id,
            "action": "extract",
            "created_path": str(target_dir),
            "source_archive": str(archive_path),
            "files_count": files_extracted,
            "bytes": bytes_written,
            "created_at": _utc_now(),
            "undone": False,
        },
    )

    return {
        "ok": True,
        "undo_id": undo_id,
        "extracted_dir": str(target_dir),
        "files_extracted": files_extracted,
        "bytes_written": bytes_written,
        "bytes_human": _human_size(bytes_written),
        "summary": (
            f"Extracted {files_extracted} file(s) ({_human_size(bytes_written)}) into {target_dir.name}. "
            "You can undo anytime to move the extracted folder to SiOS trash."
        ),
    }


def _collect_zip_sources(
    source_paths: list[str | Path],
    *,
    sios_home: Path,
    home_dir: Path,
) -> tuple[bool, str, list[tuple[Path, str]], int, Path | None]:
    if not source_paths:
        return False, "Please select at least one file or folder to zip.", [], 0, None

    collected: list[tuple[Path, str]] = []
    seen_arcnames: set[str] = set()
    total_bytes = 0
    first_parent: Path | None = None

    for raw in source_paths:
        ok, why, real = _validate_allowlisted_path(raw, sios_home=sios_home, home_dir=home_dir)
        if not ok or real is None:
            return False, why, [], 0, None
        if not real.exists():
            return False, f"Source not found: {raw}", [], 0, None
        if first_parent is None:
            first_parent = real.parent if real.is_file() else real.parent

        if real.is_file():
            st = os.lstat(str(real))
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                return False, f"Refused non-regular source: {real.name}", [], 0, None
            arcname = real.name
            if arcname in seen_arcnames:
                arcname = f"{real.stem}_{len(collected)}{real.suffix}"
            seen_arcnames.add(arcname)
            total_bytes += int(st.st_size)
            collected.append((real, arcname))
        elif real.is_dir():
            base_name = real.name
            for root, dirs, files in os.walk(str(real), followlinks=False):
                root_p = Path(root)
                dirs[:] = [
                    d
                    for d in sorted(dirs)
                    if not d.startswith(".")
                    and not (root_p / d).is_symlink()
                    and not is_secret_path(root_p / d)[0]
                ]
                for fname in sorted(files):
                    if fname.startswith("."):
                        continue
                    fp = root_p / fname
                    if fp.is_symlink() or is_secret_path(fp)[0]:
                        continue
                    try:
                        st = os.lstat(str(fp))
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    rel = fp.relative_to(real)
                    arcname = (Path(base_name) / rel).as_posix()
                    if arcname in seen_arcnames:
                        continue
                    seen_arcnames.add(arcname)
                    total_bytes += int(st.st_size)
                    collected.append((fp, arcname))
                    if len(collected) > MAX_ARCHIVE_MEMBERS:
                        return (
                            False,
                            f"Refused: selection exceeds the {MAX_ARCHIVE_MEMBERS} files safety cap.",
                            [],
                            0,
                            None,
                        )
                    if total_bytes > MAX_UNCOMPRESSED_BYTES:
                        return (
                            False,
                            f"Refused: selection exceeds the {_human_size(MAX_UNCOMPRESSED_BYTES)} safety cap.",
                            [],
                            0,
                            None,
                        )
        else:
            return False, f"Refused unsupported source type: {real.name}", [], 0, None

        if len(collected) > MAX_ARCHIVE_MEMBERS:
            return False, f"Refused: selection exceeds the {MAX_ARCHIVE_MEMBERS} files safety cap.", [], 0, None
        if total_bytes > MAX_UNCOMPRESSED_BYTES:
            return False, f"Refused: selection exceeds the {_human_size(MAX_UNCOMPRESSED_BYTES)} safety cap.", [], 0, None

    if not collected:
        return False, "No regular, non-hidden files found to archive.", [], 0, None
    return True, "ok", collected, total_bytes, first_parent


def preview_create_zip(
    source_paths: list[str | Path],
    zip_name: str | None = None,
    output_dir: str | Path | None = None,
    *,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Validate sources and preview creating a collision-safe .zip archive."""
    sios_real = _resolve_sios_home(sios_home)
    home_real = _resolve_home_dir(home_dir)
    ok, why, collected, total_bytes, first_parent = _collect_zip_sources(
        source_paths,
        sios_home=sios_real,
        home_dir=home_real,
    )
    if not ok:
        return {"ok": False, "error": why}

    if output_dir is not None and str(output_dir).strip():
        ok_dir, why_dir, parent_dir = _validate_allowlisted_path(
            output_dir,
            sios_home=sios_real,
            home_dir=home_real,
            require_existing_dir=True,
        )
        if not ok_dir or parent_dir is None:
            return {"ok": False, "error": why_dir}
    else:
        parent_dir = first_parent or sios_real

    default_name = zip_name or (Path(source_paths[0]).stem if len(source_paths) == 1 else "archive")
    dest_zip = _collision_safe_zip(parent_dir, str(default_name))

    token = _issue_token(
        sios_real,
        {
            "kind": "create_zip",
            "source_paths": [str(p) for p in source_paths],
            "dest_zip": str(dest_zip),
            "zip_name": str(default_name),
            "output_dir": str(parent_dir),
        },
    )

    return {
        "ok": True,
        "confirm_token": token,
        "zip_path": str(dest_zip),
        "file_count": len(collected),
        "total_source_bytes": total_bytes,
        "total_source_human": _human_size(total_bytes),
        "summary": (
            f"Ready to zip {len(collected)} file(s) ({_human_size(total_bytes)}) into {dest_zip.name}."
        ),
    }


def execute_create_zip(
    confirm_token: str,
    *,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Consume single-use token and create a collision-safe .zip archive."""
    sios_real = _resolve_sios_home(sios_home)
    home_real = _resolve_home_dir(home_dir)
    ok_tok, why_tok, entry = _consume_token(sios_real, confirm_token, "create_zip")
    if not ok_tok or entry is None:
        return {"ok": False, "error": why_tok}

    sources = entry.get("source_paths") or []
    ok, why, collected, _total_bytes, _first_parent = _collect_zip_sources(
        sources,
        sios_home=sios_real,
        home_dir=home_real,
    )
    if not ok:
        return {"ok": False, "error": why}

    planned_zip = Path(str(entry["dest_zip"]))
    dest_zip = _collision_safe_zip(planned_zip.parent, planned_zip.stem)

    try:
        with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for src_file, arcname in collected:
                zf.write(src_file, arcname=arcname)
    except Exception as exc:
        dest_zip.unlink(missing_ok=True)
        return {"ok": False, "error": f"Zip creation failed safely: {exc}"}

    zip_bytes = int(dest_zip.stat().st_size)
    undo_id = f"arc-{secrets.token_hex(6)}"
    _append_history(
        sios_real,
        {
            "undo_id": undo_id,
            "action": "create_zip",
            "created_path": str(dest_zip),
            "files_count": len(collected),
            "bytes": zip_bytes,
            "created_at": _utc_now(),
            "undone": False,
        },
    )

    return {
        "ok": True,
        "undo_id": undo_id,
        "zip_path": str(dest_zip),
        "files_archived": len(collected),
        "zip_bytes": zip_bytes,
        "zip_human": _human_size(zip_bytes),
        "summary": (
            f"Created {dest_zip.name} ({len(collected)} file(s), {_human_size(zip_bytes)}). "
            "Originals are untouched; Undo moves the new zip to SiOS trash."
        ),
    }


def undo_archive_action(
    undo_id: str | None = None,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Reversibly move a newly extracted folder or newly created .zip into SIOS_HOME/trash/archive-<id>/."""
    sios_real = _resolve_sios_home(sios_home)
    store = _read_json(_history_path(sios_real), {"entries": []})
    entries = store.get("entries")
    if not isinstance(entries, list) or not entries:
        return {"ok": False, "error": "No recent archive action to undo."}

    target_entry: dict[str, Any] | None = None
    wanted = str(undo_id or "").strip()
    for item in reversed(entries):
        if not isinstance(item, dict) or item.get("undone"):
            continue
        if wanted and str(item.get("undo_id") or "") != wanted:
            continue
        target_entry = item
        break

    if target_entry is None:
        return {"ok": False, "error": "No matching archive action available to undo."}

    created = Path(str(target_entry.get("created_path") or ""))
    if not created.exists():
        return {"ok": False, "error": f"Nothing to undo: {created.name} is already gone."}

    uid = str(target_entry["undo_id"])
    trash_dir = _trash_root(sios_real) / f"archive-{uid}"
    trash_dir.mkdir(parents=True, exist_ok=True)
    dest = trash_dir / created.name
    if dest.exists():
        dest = trash_dir / f"{created.name}-{secrets.token_hex(3)}"

    shutil.move(str(created), str(dest))
    target_entry["undone"] = True
    target_entry["undone_at"] = _utc_now()
    target_entry["trash_path"] = str(dest)
    _write_json_0600(_history_path(sios_real), {"entries": entries})

    return {
        "ok": True,
        "undo_id": uid,
        "action": str(target_entry.get("action") or ""),
        "moved_from": str(created),
        "trash_path": str(dest),
        "summary": f"Undone! Moved {created.name} to SiOS trash ({dest.parent.name}). Originals were never touched.",
    }
