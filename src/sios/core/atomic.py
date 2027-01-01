"""Unified crash-safe atomic persistence, backup recovery, ENOSPC handling & stale-lock cleanup (ADR 0069).

Reliability invariant: power loss (SIGKILL), truncated writes, or disk-full (ENOSPC)
must NEVER corrupt user state, break boot/chat, or leave partial temp files behind.
"""

from __future__ import annotations

import errno
import json
import os
import time
from pathlib import Path
from typing import Any


_DISK_FULL_COPY: dict[str, str] = {
    "en": "Your disk is full — SiOS kept your existing files safe and did not write partial data. Free a little space and try again.",
    "fr": "Ton disque est plein — SiOS a protégé tes fichiers existants sans écrire de données partielles. Libère un peu d'espace et réessaie.",
    "ru": "На диске закончилось место — SiOS сохранил твои данные в целости и не записал повреждённые файлы. Освободи немного места и попробуй снова.",
}


def disk_full_message(lang: str = "en", path: Path | str | None = None) -> str:
    code = (lang or "en").strip().lower()[:2]
    base = _DISK_FULL_COPY.get(code, _DISK_FULL_COPY["en"])
    if path:
        return f"{base} ({Path(path).name})"
    return base


class DiskFullError(OSError):
    """Raised on ENOSPC/EDQUOT after cleaning up partial temp files and preserving prior state."""

    def __init__(self, path: Path | str, lang: str = "en") -> None:
        self.target_path = Path(path)
        self.user_message = disk_full_message(lang=lang, path=self.target_path)
        super().__init__(errno.ENOSPC, self.user_message, str(self.target_path))


def fsync_dir(directory: Path) -> None:
    """Fsync a directory fd so atomic rename survives sudden power loss."""
    try:
        fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def backup_path_for(path: Path) -> Path:
    return path.with_name(path.name + ".bak")


def write_atomic_bytes(
    path: Path | str,
    data: bytes,
    *,
    keep_backup: bool = True,
    mode: int | None = None,
    lang: str = "en",
) -> Path:
    """Atomically write bytes with fsync, .bak preservation, dir fsync, and ENOSPC cleanup."""
    dst = Path(path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    import uuid

    tmp = dst.parent / f".{dst.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        if keep_backup and dst.is_file() and not dst.is_symlink() and dst.stat().st_size > 0:
            bak = backup_path_for(dst)
            if bak.is_symlink():
                bak.unlink(missing_ok=True)
            bak_tmp = dst.parent / f".{dst.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.bak.tmp"
            try:
                import shutil

                shutil.copyfile(dst, bak_tmp)
                if mode is not None:
                    os.chmod(bak_tmp, mode)
                with open(bak_tmp, "rb") as bfh:
                    os.fsync(bfh.fileno())
                os.replace(bak_tmp, bak)
            except OSError as exc:
                try:
                    bak_tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                    raise DiskFullError(dst, lang=lang) from exc
        os.replace(tmp, dst)
        fsync_dir(dst.parent)
        return dst
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(exc, DiskFullError):
            raise
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            raise DiskFullError(dst, lang=lang) from exc
        raise


def write_atomic_json(
    path: Path | str,
    obj: Any,
    *,
    keep_backup: bool = True,
    indent: int | None = 2,
    sort_keys: bool = True,
    ensure_ascii: bool = False,
    mode: int | None = None,
    lang: str = "en",
) -> Path:
    text = json.dumps(obj, indent=indent, sort_keys=sort_keys, ensure_ascii=ensure_ascii) + "\n"
    return write_atomic_bytes(path, text.encode("utf-8"), keep_backup=keep_backup, mode=mode, lang=lang)


def read_json_status(
    path: Path | str,
    default: Any = None,
    *,
    auto_heal: bool = True,
    quarantine_corrupt: bool = False,
) -> tuple[Any, str]:
    """Read JSON with .bak recovery and explicit status.

    Returns (data, status) where status is one of:
    'ok', 'missing', 'recovered_from_backup', 'corrupt'.
    """
    dst = Path(path)
    primary_corrupt = False
    if dst.is_file() and not dst.is_symlink():
        try:
            return json.loads(dst.read_text(encoding="utf-8")), "ok"
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            primary_corrupt = True

    bak = backup_path_for(dst)
    if bak.is_file() and not bak.is_symlink():
        try:
            data = json.loads(bak.read_text(encoding="utf-8"))
            if auto_heal:
                try:
                    write_atomic_json(dst, data, keep_backup=False)
                except OSError:
                    pass
            return data, "recovered_from_backup"
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            primary_corrupt = True

    if primary_corrupt:
        if quarantine_corrupt and dst.is_file() and not dst.is_symlink():
            try:
                q_path = dst.with_name(f"{dst.name}.corrupt.{int(time.time())}")
                os.replace(dst, q_path)
                fsync_dir(dst.parent)
            except OSError:
                pass
        return default, "corrupt"
    return default, "missing"


def read_json_with_recovery(
    path: Path | str,
    default: Any = None,
    *,
    auto_heal: bool = True,
) -> tuple[Any, bool]:
    """Read JSON from path; on truncated/corrupt primary, transparently recover from .bak.

    Returns (data, recovered_from_backup).
    """
    data, status = read_json_status(path, default=default, auto_heal=auto_heal)
    return data, status == "recovered_from_backup"


def recover_jsonl_tail(path: Path | str) -> dict[str, Any]:
    """Drop any truncated/corrupt trailing lines in a JSONL log while preserving all valid lines."""
    p = Path(path)
    if not p.is_file():
        return {"ok": True, "kept": 0, "dropped": 0}
    raw_lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    kept: list[str] = []
    dropped = 0
    for ln in raw_lines:
        s = ln.strip()
        if not s:
            continue
        try:
            json.loads(s)
            kept.append(s)
        except json.JSONDecodeError:
            dropped += 1
    if dropped > 0:
        write_atomic_bytes(p, ("\n".join(kept) + ("\n" if kept else "")).encode("utf-8"), keep_backup=True)
    return {"ok": True, "kept": len(kept), "dropped": dropped}


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def cleanup_stale_locks_and_parts(
    root_dir: Path | str,
    *,
    stale_age_s: float = 0.0,
) -> dict[str, Any]:
    """Remove stale .lock files (dead PID or expired) and orphaned .tmp / .part staging files."""
    root = Path(root_dir)
    if not root.exists():
        return {"removed_locks": [], "removed_parts": [], "removed_tmps": []}

    now = time.time()
    removed_locks: list[str] = []
    removed_parts: list[str] = []
    removed_tmps: list[str] = []

    for p in root.rglob("*"):
        if p.is_symlink() or not p.is_file():
            continue
        name = p.name
        try:
            age = now - p.stat().st_mtime
        except OSError:
            continue

        if name.endswith(".lock"):
            dead = True
            try:
                txt = p.read_text(encoding="utf-8", errors="ignore").strip()
                if txt.isdigit() and _pid_alive(int(txt)):
                    dead = False
            except OSError:
                dead = True
            if dead or (stale_age_s > 0 and age >= stale_age_s):
                try:
                    p.unlink(missing_ok=True)
                    removed_locks.append(str(p))
                except OSError:
                    pass
        elif name.endswith(".part"):
            if age >= stale_age_s:
                try:
                    p.unlink(missing_ok=True)
                    removed_parts.append(str(p))
                except OSError:
                    pass
        elif name.endswith(".tmp") and name.startswith("."):
            if age >= stale_age_s:
                try:
                    p.unlink(missing_ok=True)
                    removed_tmps.append(str(p))
                except OSError:
                    pass

    return {
        "removed_locks": removed_locks,
        "removed_parts": removed_parts,
        "removed_tmps": removed_tmps,
    }
