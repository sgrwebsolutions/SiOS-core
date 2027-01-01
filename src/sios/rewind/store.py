"""Filesystem-adaptive snapshot layer for SiOS Rewind Anything.

Automatically selects:
- BtrfsBackend when the target root is on btrfs and the `btrfs` CLI is available
  (instant CoW subvolume snapshots via `btrfs subvolume snapshot -r`).
- CasExt4Backend otherwise (ext4, overlay, tmpfs, etc.): a content-addressed,
  deduplicated incremental snapshot store with stat-caching so unchanged files
  are never re-hashed and identical blobs take zero extra space.

Encrypted and private folders (~/.gnupg, ~/.ssh, *.ecryptfs, .Private,
.sios-no-rewind, etc.) are never read, copied, or overwritten.
"""

from __future__ import annotations


class _LazySubprocess:
    """Load subprocess on first attribute access (ADR 0202)."""

    def __getattr__(self, name: str):
        import subprocess as _mod

        return getattr(_mod, name)


subprocess = _LazySubprocess()

import fnmatch
import hashlib
import os
import shutil
import stat
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.paths import ensure_home, sios_home
from sios.protected import is_core_path


DEFAULT_PRIVATE_PATTERNS: tuple[str, ...] = (
    ".gnupg",
    ".ssh",
    ".Private",
    ".ecryptfs",
    "*.ecryptfs",
    ".vault",
    "gocryptfs.conf",
    ".encfs*",
    ".sios-private",
)

DEFAULT_SKIP_NAMES: tuple[str, ...] = (
    ".cache",
    "__pycache__",
    ".Trash",
    "Trash",
    "node_modules",
    ".git",
    "rewind",
)

PRIVATE_MARKER_FILE = ".sios-no-rewind"


@dataclass
class SnapshotMeta:
    id: str
    timestamp: str  # UTC ISO8601
    epoch: float
    trigger: str  # pre_action, pre_install, pre_update, pre_self_improve, pre_driver, hourly, idle, manual, pre_rewind
    label: str
    backend: str  # "btrfs" or "cas_ext4"
    roots: dict[str, str] = field(default_factory=dict)  # scope_name -> abs path
    file_count: int = 0
    bytes_logical: int = 0
    bytes_added: int = 0
    skipped_private: list[str] = field(default_factory=list)
    journal_head_id: str = ""
    settings_hash: str = ""
    protected_core_ok: bool = True
    pinned: bool = False
    btrfs_paths: dict[str, str] = field(default_factory=dict)
    duration_ms: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "SnapshotMeta":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


def rewind_root(base_dir: Path | None = None) -> Path:
    if base_dir is not None:
        base_dir.mkdir(parents=True, exist_ok=True)
        return base_dir
    ensure_home()
    root = sios_home() / "rewind"
    root.mkdir(parents=True, exist_ok=True)
    return root


def detect_filesystem(path: Path) -> str:
    """Detect the filesystem type hosting `path` (e.g. 'btrfs', 'ext4', 'tmpfs')."""
    target = path
    while not target.exists() and target != target.parent:
        target = target.parent
    try:
        proc = subprocess.run(
            ["stat", "-f", "-c", "%T", str(target)],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode == 0:
            fs = proc.stdout.strip().lower()
            if fs:
                return fs
    except (OSError, ValueError):
        pass
    # Fallback: parse /proc/mounts for longest prefix match
    try:
        real = os.path.realpath(str(target))
        best_len = -1
        best_fs = "unknown"
        for line in Path("/proc/mounts").read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 3:
                mp, fstype = parts[1], parts[2]
                if real == mp or real.startswith(mp.rstrip("/") + "/"):
                    if len(mp) > best_len:
                        best_len = len(mp)
                        best_fs = fstype.lower()
        return best_fs
    except (OSError, ValueError):
        return "unknown"


def has_btrfs_cli() -> bool:
    return shutil.which("btrfs") is not None


def is_private_path(path: Path, rel_parts: tuple[str, ...] = ()) -> bool:
    """Return True if path is an encrypted/private folder that Rewind must never touch."""
    parts = rel_parts or path.parts
    for part in parts:
        for pat in DEFAULT_PRIVATE_PATTERNS:
            if fnmatch.fnmatch(part, pat):
                return True
    try:
        if path.is_dir():
            if (path / PRIVATE_MARKER_FILE).exists() or (path / "gocryptfs.conf").exists():
                return True
    except OSError:
        return True
    return False


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _new_snap_id(trigger: str) -> str:
    now = datetime.now(timezone.utc)
    safe_t = "".join(c if c.isalnum() or c in "-_" else "-" for c in trigger).strip("-") or "snap"
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{time.time_ns() % 1_000_000:06d}-{safe_t}"


class RewindStore:
    """Unified snapshot store supporting Btrfs CoW snapshots and CAS ext4 fallback."""

    def __init__(
        self,
        store_dir: Path | None = None,
        *,
        force_backend: str | None = None,
        btrfs_top: Path | None = None,
    ) -> None:
        self.root = rewind_root(store_dir)
        self.blobs_dir = self.root / "blobs"
        self.manifests_dir = self.root / "manifests"
        self.settings_dir = self.root / "settings"
        self.index_path = self.root / "index.json"
        self.btrfs_top = btrfs_top
        self.force_backend = force_backend
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.manifests_dir.mkdir(parents=True, exist_ok=True)
        self.settings_dir.mkdir(parents=True, exist_ok=True)

    def choose_backend(self, sample_root: Path | None = None) -> str:
        if self.force_backend in ("btrfs", "cas_ext4"):
            return self.force_backend
        target = sample_root or self.btrfs_top or self.root
        fs = detect_filesystem(target)
        if fs == "btrfs" and has_btrfs_cli():
            return "btrfs"
        return "cas_ext4"

    def load_index(self) -> list[SnapshotMeta]:
        from sios.core.atomic import read_json_with_recovery

        raw, _ = read_json_with_recovery(self.index_path, default=[])
        if isinstance(raw, list):
            return [SnapshotMeta.from_dict(x) for x in raw if isinstance(x, dict) and x.get("id")]
        return []

    def save_index(self, snaps: list[SnapshotMeta]) -> None:
        from sios.core.atomic import write_atomic_json

        write_atomic_json(self.index_path, [s.to_dict() for s in snaps], keep_backup=True)

    def get_snapshot(self, snap_id: str) -> SnapshotMeta | None:
        for s in self.load_index():
            if s.id == snap_id:
                return s
        return None

    def latest_snapshot(self) -> SnapshotMeta | None:
        snaps = self.load_index()
        return snaps[-1] if snaps else None

    def manifest_path(self, snap_id: str) -> Path:
        return self.manifests_dir / f"{snap_id}.json"

    def load_manifest(self, snap_id: str) -> dict[str, Any]:
        from sios.core.atomic import read_json_with_recovery

        p = self.manifest_path(snap_id)
        raw, _ = read_json_with_recovery(p, default=None)
        if isinstance(raw, dict):
            return raw
        return {"roots": {}, "files": {}, "skipped_private": []}

    def manifest_status(self, snap_id: str) -> str:
        from sios.core.atomic import read_json_status

        raw, status = read_json_status(self.manifest_path(snap_id), default=None, auto_heal=True)
        if status in ("ok", "recovered_from_backup") and isinstance(raw, dict):
            return status
        return "corrupt" if status == "corrupt" else "missing"

    def blob_path(self, sha256: str) -> Path:
        return self.blobs_dir / sha256[:2] / sha256

    def _store_blob(self, src: Path, sha256: str) -> int:
        from sios.core.atomic import fsync_dir

        dst = self.blob_path(sha256)
        if dst.is_file() and not dst.is_symlink():
            try:
                if _sha256_file(dst) == sha256:
                    return 0
            except OSError:
                pass
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
        try:
            shutil.copy2(src, tmp)
            with open(tmp, "rb") as fh:
                os.fsync(fh.fileno())
            os.replace(tmp, dst)
            pending = getattr(self, "_pending_dir_fsync", None)
            if pending is None:
                fsync_dir(dst.parent)
            else:
                # Inside create_snapshot: the directory entry is synced once,
                # before the manifest that references the blob is written.
                pending.add(dst.parent)
            return dst.stat().st_size
        except Exception:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
            raise

    def _capture_settings(self, snap_id: str, settings_file: Path | None) -> str:
        from sios.core.atomic import write_atomic_bytes

        if settings_file is None or not settings_file.is_file():
            return ""
        data = settings_file.read_bytes()
        h = hashlib.sha256(data).hexdigest()
        dest = self.settings_dir / f"{snap_id}.json"
        write_atomic_bytes(dest, data, keep_backup=True, mode=0o600)
        return h

    def load_settings_snapshot(self, snap_id: str) -> dict[str, Any] | None:
        from sios.core.atomic import read_json_with_recovery

        p = self.settings_dir / f"{snap_id}.json"
        raw, _ = read_json_with_recovery(p, default=None)
        return raw if isinstance(raw, dict) else None

    def create_snapshot(
        self,
        roots: dict[str, Path],
        *,
        trigger: str = "manual",
        label: str = "",
        settings_file: Path | None = None,
        journal_head_id: str = "",
        pinned: bool = False,
        extra: dict[str, Any] | None = None,
        epoch_override: float | None = None,
    ) -> SnapshotMeta:
        """Take an incremental snapshot of `roots` (scope_name -> Path)."""
        t0 = time.monotonic()
        sample = next(iter(roots.values()), self.root)
        backend = self.choose_backend(sample)
        snap_id = _new_snap_id(trigger)
        now_epoch = float(epoch_override) if epoch_override is not None else time.time()
        ts_iso = datetime.fromtimestamp(now_epoch, tz=timezone.utc).isoformat(timespec="seconds")

        # Load previous manifest for stat-cache acceleration (weak-PC friendly)
        prev = self.latest_snapshot()
        prev_files: dict[str, dict[str, Any]] = {}
        if prev is not None:
            prev_files = self.load_manifest(prev.id).get("files", {})

        files_map: dict[str, dict[str, Any]] = {}
        skipped_private: list[str] = []
        bytes_logical = 0
        bytes_added = 0
        btrfs_paths: dict[str, str] = {}

        # If btrfs backend is active and btrfs subvolumes exist, take instant CoW snapshots too
        if backend == "btrfs":
            btrfs_dir = (self.btrfs_top / "@snapshots") if self.btrfs_top else (self.root / "btrfs_snaps")
            btrfs_dir.mkdir(parents=True, exist_ok=True)
            for scope_name, root_path in roots.items():
                if not root_path.is_dir():
                    continue
                dest = btrfs_dir / f"{snap_id}-{scope_name}"
                proc = subprocess.run(
                    ["btrfs", "subvolume", "snapshot", "-r", str(root_path), str(dest)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode == 0:
                    btrfs_paths[scope_name] = str(dest)
                else:
                    # Target path might be a plain directory on a btrfs volume, not a subvolume;
                    # gracefully fall back to CAS manifest so snapshot never fails.
                    backend = "cas_ext4"

        # Always build a compact manifest (fast stat-cached walk) so file-level browsing,
        # diff preview, and merge-mode restore work identically on btrfs and ext4!
        store_real = os.path.realpath(str(self.root))
        self._pending_dir_fsync: set[Path] = set()
        for scope_name, root_path in sorted(roots.items()):
            if not root_path.exists():
                continue
            root_real = os.path.realpath(str(root_path))
            for dirpath, dirnames, filenames in os.walk(root_real, followlinks=False):
                cur = Path(dirpath)
                # Never recurse into our own rewind store
                if cur == self.root or str(cur).startswith(store_real + os.sep):
                    dirnames[:] = []
                    continue

                rel_dir = Path(os.path.relpath(dirpath, root_real))
                rel_parts = () if str(rel_dir) == "." else rel_dir.parts

                if is_private_path(cur, rel_parts):
                    skipped_private.append(f"{scope_name}:/{'/'.join(rel_parts)}")
                    dirnames[:] = []
                    continue

                # Prune private / excluded subdirectories in-place
                kept_dirs = []
                for d in sorted(dirnames):
                    if d in DEFAULT_SKIP_NAMES:
                        continue
                    sub = cur / d
                    sub_parts = rel_parts + (d,)
                    if is_private_path(sub, sub_parts):
                        skipped_private.append(f"{scope_name}:/{'/'.join(sub_parts)}")
                        continue
                    if str(sub) == store_real:
                        continue
                    kept_dirs.append(d)
                dirnames[:] = kept_dirs

                for fname in sorted(filenames):
                    fpath = cur / fname
                    f_parts = rel_parts + (fname,)
                    if is_private_path(fpath, f_parts):
                        skipped_private.append(f"{scope_name}:/{'/'.join(f_parts)}")
                        continue
                    # Never snapshot protected core internals into user rollback manifests
                    if is_core_path(str(fpath)):
                        continue
                    rel_key = f"{scope_name}:{'/'.join(f_parts)}"
                    try:
                        st = os.lstat(fpath)
                    except OSError:
                        continue
                    if stat.S_ISLNK(st.st_mode):
                        try:
                            target = os.readlink(fpath)
                        except OSError:
                            continue
                        files_map[rel_key] = {
                            "scope": scope_name,
                            "rel": "/".join(f_parts),
                            "kind": "symlink",
                            "target": target,
                            "mtime_ns": st.st_mtime_ns,
                            "mode": stat.S_IMODE(st.st_mode),
                            "size": 0,
                        }
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue

                    bytes_logical += st.st_size
                    cached = prev_files.get(rel_key)
                    if (
                        cached
                        and cached.get("kind") == "file"
                        and cached.get("size") == st.st_size
                        and cached.get("mtime_ns") == st.st_mtime_ns
                        and cached.get("sha256")
                        and self.blob_path(cached["sha256"]).is_file()
                    ):
                        sha = cached["sha256"]
                    else:
                        try:
                            sha = _sha256_file(fpath)
                            if backend == "cas_ext4":
                                bytes_added += self._store_blob(fpath, sha)
                            else:
                                # Even on btrfs, store small config/file blobs if needed or rely on btrfs_paths
                                bytes_added += self._store_blob(fpath, sha)
                        except OSError:
                            continue

                    files_map[rel_key] = {
                        "scope": scope_name,
                        "rel": "/".join(f_parts),
                        "kind": "file",
                        "sha256": sha,
                        "size": st.st_size,
                        "mtime_ns": st.st_mtime_ns,
                        "mode": stat.S_IMODE(st.st_mode),
                    }

        manifest = {
            "id": snap_id,
            "timestamp": ts_iso,
            "epoch": now_epoch,
            "backend": backend,
            "roots": {k: str(v) for k, v in roots.items()},
            "files": files_map,
            "skipped_private": skipped_private,
            "btrfs_paths": btrfs_paths,
        }
        from sios.core.atomic import write_atomic_json

        from sios.core.atomic import fsync_dir

        pending_dirs = self._pending_dir_fsync
        self._pending_dir_fsync = None
        for blob_dir in sorted(pending_dirs):
            fsync_dir(blob_dir)
        # New shard directories must be durable in blobs/ as well.
        if pending_dirs:
            fsync_dir(self.blobs_dir)

        mp = self.manifest_path(snap_id)
        write_atomic_json(mp, manifest, keep_backup=True, indent=None, sort_keys=True, mode=0o600)

        settings_hash = self._capture_settings(snap_id, settings_file)
        dur_ms = round((time.monotonic() - t0) * 1000.0, 2)

        meta = SnapshotMeta(
            id=snap_id,
            timestamp=ts_iso,
            epoch=now_epoch,
            trigger=trigger,
            label=label or f"{trigger} snapshot",
            backend=backend,
            roots={k: str(v) for k, v in roots.items()},
            file_count=len(files_map),
            bytes_logical=bytes_logical,
            bytes_added=bytes_added,
            skipped_private=skipped_private,
            journal_head_id=journal_head_id,
            settings_hash=settings_hash,
            protected_core_ok=True,
            pinned=pinned,
            btrfs_paths=btrfs_paths,
            duration_ms=dur_ms,
            extra=dict(extra or {}),
        )
        snaps = self.load_index()
        snaps.append(meta)
        self.save_index(snaps)
        return meta

    def delete_snapshot(self, snap_id: str) -> bool:
        """Delete a single snapshot's metadata, manifest, settings copy, and btrfs subvolume if any."""
        snaps = self.load_index()
        target = next((s for s in snaps if s.id == snap_id), None)
        if target is None:
            return False
        for bp in target.btrfs_paths.values():
            p = Path(bp)
            if p.exists() and has_btrfs_cli():
                subprocess.run(["btrfs", "subvolume", "delete", str(p)], capture_output=True, check=False)
        for p in (self.manifest_path(snap_id), self.settings_dir / f"{snap_id}.json"):
            if p.is_file():
                try:
                    p.unlink()
                except OSError:
                    pass
        self.save_index([s for s in snaps if s.id != snap_id])
        return True

    def garbage_collect(self) -> tuple[int, int]:
        """Remove CAS blobs not referenced by any remaining snapshot. Returns (files_removed, bytes_freed)."""
        referenced: set[str] = set()
        for snap in self.load_index():
            man = self.load_manifest(snap.id)
            for info in man.get("files", {}).values():
                sha = info.get("sha256")
                if sha:
                    referenced.add(sha)
        removed = 0
        freed = 0
        if not self.blobs_dir.is_dir():
            return 0, 0
        for bucket in list(self.blobs_dir.iterdir()):
            if not bucket.is_dir():
                continue
            for blob in list(bucket.iterdir()):
                if not blob.is_file():
                    continue
                if blob.name not in referenced:
                    try:
                        sz = blob.stat().st_size
                        blob.unlink()
                        removed += 1
                        freed += sz
                    except OSError:
                        pass
        return removed, freed

    def store_bytes(self) -> int:
        """Total bytes currently used by the rewind store on disk."""
        total = 0
        for dirpath, _dirnames, filenames in os.walk(self.root):
            for fn in filenames:
                try:
                    total += os.path.getsize(os.path.join(dirpath, fn))
                except OSError:
                    pass
        return total

    def restore_file_from_snapshot(
        self,
        snap_id: str,
        rel_key: str,
        dest_path: Path,
    ) -> bool:
        """Restore a single file/symlink from `snap_id` to `dest_path` with SHA-256 verification and atomic fsync."""
        from sios.core.atomic import fsync_dir, write_atomic_bytes
        from sios.security.guard import is_secret_path

        if is_core_path(str(dest_path)) or is_private_path(dest_path) or is_secret_path(str(dest_path))[0]:
            return False
        man = self.load_manifest(snap_id)
        info = man.get("files", {}).get(rel_key)
        if not info:
            return False
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        kind = info.get("kind")
        if kind == "symlink":
            if dest_path.exists() or dest_path.is_symlink():
                dest_path.unlink()
            os.symlink(info["target"], dest_path)
            fsync_dir(dest_path.parent)
            return True
        sha = info.get("sha256")
        if not sha:
            return False
        blob = self.blob_path(sha)
        if not blob.is_file():
            # Fallback to btrfs snapshot path if present
            scope = info.get("scope", "")
            bp = man.get("btrfs_paths", {}).get(scope)
            if bp:
                alt = Path(bp) / info.get("rel", "")
                if alt.is_file():
                    blob = alt
        if not blob.is_file() or blob.is_symlink():
            return False
        try:
            data = blob.read_bytes()
        except OSError:
            return False
        if hashlib.sha256(data).hexdigest() != sha:
            return False
        mode = int(info.get("mode", 0o644))
        write_atomic_bytes(dest_path, data, keep_backup=False, mode=mode)
        return True
