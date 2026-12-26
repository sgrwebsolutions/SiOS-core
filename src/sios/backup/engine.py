"""Encrypted, deduplicated, resumable backup engine for SiOS (ADR 0061).

Design rationale (why native CDC + ChaCha20-Poly1305 instead of restic/borg):
- Neither restic nor borg is preinstalled on minimal Debian 13 SiOS images, and
  bundling a ~30 MB external binary complicates offline builds, weak-PC RAM
  budgets, and native erasure-coded Ants peer sharding.
- SiOS already ships cryptography (ChaCha20-Poly1305, HKDF, Ed25519) and
  reuses Rewind's EN/FR/RU timeline parser, Ants signing, Perf tiers, Resume,
  and the PrivacyLedger directly in-process.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import shutil
import tempfile
import time
import zlib
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from sios.backup._crypto_compat import InvalidTag, aead_decrypt, aead_encrypt

from sios.ants.signing import Signer, load_or_create, verify_signature
from sios.backup.erasure import Shard, decode_shards, encode_shards
from sios.backup.keys import (
    BackupKeyMaterial,
    decode_recovery_phrase,
    derive_subkeys,
    encode_recovery_phrase,
    format_recovery_card,
    generate_master_key,
    load_vault_key,
    save_vault_key,
)
from sios.privacy.ledger import record_egress
from sios.rewind.timeline import parse_rewind_request

# Content-Defined Chunking (CDC) parameters: fast Gear hash, 16KB..256KB, avg ~64KB
CDC_MIN = 16 * 1024
CDC_AVG_MASK = (1 << 16) - 1  # ~64 KB average
CDC_MAX = 256 * 1024

_GEAR_TABLE: tuple[int, ...] = tuple(
    int.from_bytes(hashlib.sha256(f"sios-cdc-{i}".encode()).digest()[:8], "big")
    for i in range(256)
)

PERF_PROFILES: dict[str, dict[str, Any]] = {
    "weak": {"zlib_level": 1, "max_mb_s": 5.0, "workers": 1},
    "balanced": {"zlib_level": 3, "max_mb_s": 25.0, "workers": 2},
    "strong": {"zlib_level": 6, "max_mb_s": 0.0, "workers": 4},
}


def backup_root(base_dir: Path | None = None) -> Path:
    if base_dir is not None:
        d = Path(base_dir)
    else:
        home = Path(os.environ.get("SIOS_HOME") or (Path.home() / ".sios"))
        d = home / "backup"
    d.mkdir(parents=True, exist_ok=True)
    return d



_CDC_LIB = None
_CDC_TRIED = False


def _load_cdc_lib():
    global _CDC_LIB, _CDC_TRIED
    if _CDC_TRIED:
        return _CDC_LIB
    _CDC_TRIED = True
    import ctypes
    import platform
    here = Path(__file__).resolve().parent
    machine = platform.machine().lower()
    import shutil
    import subprocess
    import tempfile

    cache_dir = Path(tempfile.gettempdir()) / f"sios-cdc-{machine}"
    cached_so = cache_dir / f"_cdc_{machine}.so"
    src_c = here / "_cdc.c"
    if not cached_so.is_file() and src_c.is_file():
        cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        if cc:
            try:
                cache_dir.mkdir(parents=True, exist_ok=True)
                subprocess.run(
                    [cc, "-O3", "-shared", "-fPIC", str(src_c), "-o", str(cached_so)],
                    check=True,
                    capture_output=True,
                    timeout=15,
                )
            except Exception:
                pass
    candidates = [cached_so, here / "_cdc.so"]
    for cand in candidates:
        if cand.is_file():
            try:
                lib = ctypes.CDLL(str(cand))
                lib.sios_cdc_cuts.restype = ctypes.c_size_t
                lib.sios_cdc_cuts.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_size_t,
                    ctypes.c_void_p,
                    ctypes.c_uint64,
                    ctypes.c_size_t,
                    ctypes.c_size_t,
                    ctypes.c_void_p,
                    ctypes.c_size_t,
                ]
                _CDC_LIB = lib
                return lib
            except OSError:
                continue
    return None


def cdc_backend() -> str:
    return "c-gear" if _load_cdc_lib() is not None else "python-gear"


def iter_cdc_chunks(data: bytes) -> list[bytes]:
    """Split bytes into content-defined chunks using a fast gear rolling hash."""
    lib = _load_cdc_lib()
    if lib is not None and data:
        import ctypes
        n = len(data)
        table = (ctypes.c_uint64 * 256)(*_GEAR_TABLE)
        cap = n // CDC_MIN + 4
        cuts = (ctypes.c_size_t * cap)()
        buf = (ctypes.c_char * n).from_buffer_copy(data)
        count = int(lib.sios_cdc_cuts(buf, n, table, CDC_AVG_MASK, CDC_MIN, CDC_MAX, cuts, cap))
        chunks = []
        start = 0
        for i in range(count):
            end = int(cuts[i])
            chunks.append(data[start:end])
            start = end
        return chunks or [data]
    n = len(data)
    if n == 0:
        return [b""]
    if n <= CDC_MIN:
        return [data]
    chunks: list[bytes] = []
    start = 0
    table = _GEAR_TABLE
    mask = CDC_AVG_MASK
    while start < n:
        rem = n - start
        if rem <= CDC_MIN:
            chunks.append(data[start:])
            break
        end_limit = min(n, start + CDC_MAX)
        fp = 0
        cut = end_limit
        pos = start + CDC_MIN
        # Scan in 1-byte steps with local table reference
        while pos < end_limit:
            fp = ((fp << 1) + table[data[pos]]) & 0xFFFFFFFFFFFFFFFF
            if (fp & mask) == 0:
                cut = pos + 1
                break
            pos += 1
        chunks.append(data[start:cut])
        start = cut
    return chunks


@dataclass
class BackupReport:
    ok: bool
    snapshot_id: str
    target: str
    files_backed_up: int
    bytes_in: int
    bytes_stored_new: int
    bytes_deduped: int
    dedup_ratio: float
    duration_s: float
    speed_mb_s: float
    resumed: bool = False
    ants_shards_sent: int = 0
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RestoreReport:
    ok: bool
    snapshot_id: str
    files_restored: int
    bytes_restored: int
    duration_s: float
    speed_mb_s: float
    dest_dir: str
    corrupted: list[str] = field(default_factory=list)
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RestoreDrillReport:
    ok: bool
    snapshot_id: str
    files_checked: int
    chunks_checked: int
    signature_ok: bool
    duration_s: float
    errors: list[str] = field(default_factory=list)
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    from sios.core.atomic import write_atomic_bytes

    write_atomic_bytes(path, data, keep_backup=True)


def _atomic_write_json(path: Path, obj: Any) -> None:
    _atomic_write_bytes(path, (json.dumps(obj, indent=2, sort_keys=True) + "\n").encode("utf-8"))


class BackupEngine:
    """Client-side encrypted, deduplicated, resumable backup manager."""

    def __init__(self, base_dir: Path | None = None, *, perf_tier: str = "balanced") -> None:
        self.root = backup_root(base_dir)
        self.vault_path = self.root / "vault.json"
        self.config_path = self.root / "config.json"
        self.checkpoint_path = self.root / "in_progress.json"
        self.signer_path = self.root / "backup_signer.json"
        self.perf_tier = perf_tier if perf_tier in PERF_PROFILES else "balanced"
        self._signer: Signer | None = None
        self._keys: BackupKeyMaterial | None = None

    def signer(self) -> Signer:
        if self._signer is None:
            self._signer = load_or_create(self.signer_path)
        return self._signer

    def load_config(self) -> dict[str, Any]:
        default = {
            "version": 1,
            "default_target": str(self.root / "repo"),
            "usb_targets": {},  # label -> path
            "device_targets": {},  # device_id -> path
            "ants_peers_enabled": False,  # OFF by default, explicit opt-in only
            "ants_peer_dirs": [],
            "ants_k": 3,
            "ants_n": 5,
            "last_snapshot_id": "",
            "last_backup_at": "",
            "last_drill_ok": None,
            "last_drill_at": "",
            "ants_shards_stored": 0,
        }
        if not self.config_path.is_file():
            return default
        try:
            loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
            default.update(loaded)
        except (OSError, json.JSONDecodeError):
            pass
        return default

    def save_config(self, cfg: dict[str, Any]) -> None:
        _atomic_write_json(self.config_path, cfg)

    # ------------------------------------------------------------------ keys
    def init_vault(self, *, master_key: bytes | None = None) -> tuple[BackupKeyMaterial, str]:
        mk = master_key or load_vault_key(self.vault_path) or generate_master_key()
        save_vault_key(self.vault_path, mk)
        self._keys = derive_subkeys(mk)
        return self._keys, encode_recovery_phrase(mk)

    def keys(self) -> BackupKeyMaterial:
        if self._keys is not None:
            return self._keys
        mk = load_vault_key(self.vault_path)
        if mk is None:
            km, _ = self.init_vault()
            return km
        self._keys = derive_subkeys(mk)
        return self._keys

    def recover_from_phrase(self, phrase: str) -> BackupKeyMaterial:
        mk = decode_recovery_phrase(phrase)
        save_vault_key(self.vault_path, mk)
        self._keys = derive_subkeys(mk)
        return self._keys

    def recovery_card(self) -> str:
        km = self.keys()
        return format_recovery_card(km.master_key)

    # --------------------------------------------------------------- targets
    def register_usb_target(self, mountpoint: Path, label: str = "SiOS-USB") -> dict[str, Any]:
        cfg = self.load_config()
        target_dir = Path(mountpoint) / "SiOS-Backups"
        target_dir.mkdir(parents=True, exist_ok=True)
        cfg["usb_targets"][label] = str(target_dir)
        cfg["default_target"] = str(target_dir)
        self.save_config(cfg)
        return {"label": label, "path": str(target_dir)}

    def on_usb_plugged(self, mountpoint: Path, source_dirs: list[Path]) -> BackupReport | None:
        """Auto-backup ONLY if this USB mountpoint was explicitly chosen."""
        cfg = self.load_config()
        mp = str(Path(mountpoint).resolve())
        for label, target in cfg.get("usb_targets", {}).items():
            if str(Path(target).parent.resolve()) == mp:
                return self.backup(source_dirs, target_dir=Path(target), label=f"usb:{label}")
        return None

    def register_device_target(self, device_id: str, target_dir: Path) -> dict[str, Any]:
        cfg = self.load_config()
        Path(target_dir).mkdir(parents=True, exist_ok=True)
        cfg["device_targets"][device_id] = str(target_dir)
        self.save_config(cfg)
        return {"device_id": device_id, "path": str(target_dir)}

    def enable_ants_peers(
        self,
        *,
        confirm: bool,
        peer_dirs: list[Path],
        k: int = 3,
        n: int = 5,
    ) -> dict[str, Any]:
        if not confirm:
            raise PermissionError("Explicit opt-in confirmation required to store encrypted shards on Ants peers.")
        if len(peer_dirs) < n:
            raise ValueError(f"Need at least {n} peer directories for {k}-of-{n} erasure coding.")
        cfg = self.load_config()
        for d in peer_dirs:
            Path(d).mkdir(parents=True, exist_ok=True)
        cfg["ants_peers_enabled"] = True
        cfg["ants_peer_dirs"] = [str(d) for d in peer_dirs]
        cfg["ants_k"] = k
        cfg["ants_n"] = n
        self.save_config(cfg)
        return {"enabled": True, "k": k, "n": n, "peers": len(peer_dirs)}

    def disable_ants_peers(self) -> None:
        cfg = self.load_config()
        cfg["ants_peers_enabled"] = False
        self.save_config(cfg)

    # ----------------------------------------------------------- chunk crypto
    def _chunk_id(self, plaintext: bytes) -> str:
        km = self.keys()
        return hmac.new(km.index_key, plaintext, hashlib.sha256).hexdigest()

    def _encrypt_chunk(self, chunk_id: str, plaintext: bytes, zlib_level: int) -> bytes:
        km = self.keys()
        compressed = zlib.compress(plaintext, level=zlib_level)
        nonce = os.urandom(12)
        ct = aead_encrypt(km.chunk_key, nonce, compressed, chunk_id.encode("ascii"), alg="chacha20")
        return b"SBC1" + nonce + ct

    def _decrypt_chunk(self, chunk_id: str, blob: bytes) -> bytes:
        if len(blob) < 16 + 16 or blob[:4] != b"SBC1":
            raise ValueError(f"Corrupt chunk header for {chunk_id}")
        km = self.keys()
        nonce = blob[4:16]
        ct = blob[16:]
        try:
            compressed = aead_decrypt(km.chunk_key, nonce, ct, chunk_id.encode("ascii"), alg="chacha20")
        except InvalidTag as exc:
            raise ValueError(f"AEAD authentication failed for chunk {chunk_id} (tampered or wrong key)") from exc
        decompressor = zlib.decompressobj()
        plaintext = decompressor.decompress(compressed, 8 * 1024 * 1024)
        if decompressor.unconsumed_tail or not decompressor.eof:
            raise ValueError(f"Decompressed chunk {chunk_id} exceeds the 8 MiB limit")
        if not hmac.compare_digest(self._chunk_id(plaintext), chunk_id):
            raise ValueError(f"Chunk ID mismatch for {chunk_id}")
        return plaintext

    def _chunk_path(self, repo: Path, chunk_id: str) -> Path:
        return repo / "chunks" / chunk_id[:2] / chunk_id

    def _store_ants_shards(self, chunk_id: str, blob: bytes, cfg: dict[str, Any]) -> int:
        if not cfg.get("ants_peers_enabled"):
            return 0
        peer_dirs = [Path(d) for d in cfg.get("ants_peer_dirs", [])]
        k = int(cfg.get("ants_k", 3))
        n = int(cfg.get("ants_n", 5))
        if len(peer_dirs) < n:
            return 0
        shards = encode_shards(blob, k=k, n=n)
        sent_bytes = 0
        for s, pdir in zip(shards, peer_dirs[:n]):
            sdir = pdir / "shards" / chunk_id[:2]
            sdir.mkdir(parents=True, exist_ok=True)
            meta = {"index": s.index, "k": s.k, "n": s.n, "original_len": s.original_len, "sha256": s.sha256}
            _atomic_write_bytes(sdir / f"{chunk_id}.{s.index}.shard", s.data)
            _atomic_write_json(sdir / f"{chunk_id}.{s.index}.meta.json", meta)
            sent_bytes += len(s.data)
        record_egress(
            feature="backup_ants_shards",
            destination=f"ants://peers/{n}-shards",
            bytes_sent=sent_bytes,
            bytes_received=0,
            encrypted=True,
            reason=f"erasure-coded encrypted backup chunk ({k}-of-{n})",
        )
        return len(shards)

    def _load_chunk_from_ants_peers(self, chunk_id: str, cfg: dict[str, Any]) -> bytes | None:
        peer_dirs = [Path(d) for d in cfg.get("ants_peer_dirs", [])]
        shards: list[Shard] = []
        for idx, pdir in enumerate(peer_dirs):
            sdir = pdir / "shards" / chunk_id[:2]
            sp = sdir / f"{chunk_id}.{idx}.shard"
            mp = sdir / f"{chunk_id}.{idx}.meta.json"
            if sp.is_file() and mp.is_file():
                try:
                    m = json.loads(mp.read_text(encoding="utf-8"))
                    shards.append(
                        Shard(
                            index=int(m["index"]),
                            k=int(m["k"]),
                            n=int(m["n"]),
                            original_len=int(m["original_len"]),
                            data=sp.read_bytes(),
                            sha256=str(m["sha256"]),
                        )
                    )
                except Exception:
                    continue
        if not shards:
            return None
        try:
            return decode_shards(shards)
        except (ValueError, KeyError, OSError):
            return None

    # ---------------------------------------------------------------- backup
    def backup(
        self,
        source_dirs: list[Path],
        *,
        target_dir: Path | None = None,
        label: str = "manual",
        epoch: float | None = None,
        on_file_done: Callable[[str, int], None] | None = None,
        throttle: bool = True,
    ) -> BackupReport:
        t0 = time.monotonic()
        cfg = self.load_config()
        repo = Path(target_dir) if target_dir is not None else Path(cfg["default_target"])
        (repo / "chunks").mkdir(parents=True, exist_ok=True)
        (repo / "snapshots").mkdir(parents=True, exist_ok=True)
        self.keys()  # ensure vault key exists
        prof = PERF_PROFILES[self.perf_tier]
        zlib_level = int(prof["zlib_level"])
        max_bps = float(prof["max_mb_s"]) * 1024 * 1024 if (throttle and prof["max_mb_s"] > 0) else 0.0

        # Gather all source files deterministically
        all_files: list[tuple[str, Path]] = []
        for sdir in source_dirs:
            sp = Path(sdir).expanduser().resolve()
            if sp.is_file():
                all_files.append((sp.name, sp))
            elif sp.is_dir():
                for item in sorted(sp.rglob("*")):
                    if item.is_file() and not item.is_symlink():
                        rel = f"{sp.name}/{item.relative_to(sp).as_posix()}"
                        all_files.append((rel, item))

        # Check for an existing incomplete checkpoint for this target
        resumed = False
        completed_files: dict[str, dict[str, Any]] = {}
        snap_id = ""
        if self.checkpoint_path.is_file():
            try:
                cp = json.loads(self.checkpoint_path.read_text(encoding="utf-8"))
                if cp.get("target") == str(repo):
                    resumed = True
                    snap_id = str(cp.get("snapshot_id") or "")
                    completed_files = dict(cp.get("completed_files") or {})
            except (OSError, json.JSONDecodeError):
                pass

        now_epoch = epoch if epoch is not None else time.time()
        if not snap_id:
            ts = datetime.fromtimestamp(now_epoch, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            snap_id = f"bkp-{ts}-{os.urandom(3).hex()}"

        bytes_in = 0
        bytes_new = 0
        bytes_deduped = 0
        shards_sent = 0
        manifest_files: list[dict[str, Any]] = []

        for idx, (rel, fpath) in enumerate(all_files):
            if rel in completed_files:
                entry = completed_files[rel]
                manifest_files.append(entry)
                bytes_in += int(entry.get("size", 0))
                bytes_deduped += int(entry.get("size", 0))
                continue

            raw = fpath.read_bytes()
            file_sha = hashlib.sha256(raw).hexdigest()
            chunk_ids: list[str] = []
            pending: list[tuple[str, bytes, Path]] = []
            for chunk in iter_cdc_chunks(raw):
                cid = self._chunk_id(chunk)
                chunk_ids.append(cid)
                cpath = self._chunk_path(repo, cid)
                if cpath.is_file():
                    bytes_deduped += len(chunk)
                else:
                    pending.append((cid, chunk, cpath))
                bytes_in += len(chunk)
            workers = int(prof.get("workers", 1))
            if pending:
                if workers > 1 and len(pending) > 1:
                    from concurrent.futures import ThreadPoolExecutor
                    with ThreadPoolExecutor(max_workers=workers) as pool:
                        blobs = list(pool.map(lambda item: self._encrypt_chunk(item[0], item[1], zlib_level), pending))
                else:
                    blobs = [self._encrypt_chunk(cid, chunk, zlib_level) for cid, chunk, _ in pending]
                for (cid, _chunk, cpath), blob in zip(pending, blobs):
                    if cpath.is_file():
                        bytes_deduped += len(_chunk)
                        continue
                    _atomic_write_bytes(cpath, blob)
                    bytes_new += len(blob)
                    shards_sent += self._store_ants_shards(cid, blob, cfg)
                    if max_bps > 0 and bytes_new > 0:
                        elapsed = max(1e-6, time.monotonic() - t0)
                        expected = bytes_new / max_bps
                        if expected > elapsed:
                            time.sleep(min(0.05, expected - elapsed))

            st = fpath.stat()
            entry = {
                "path": rel,
                "size": len(raw),
                "mtime": st.st_mtime,
                "sha256": file_sha,
                "chunks": chunk_ids,
            }
            manifest_files.append(entry)
            completed_files[rel] = entry
            # Persist resumable checkpoint after every file
            _atomic_write_json(
                self.checkpoint_path,
                {
                    "snapshot_id": snap_id,
                    "target": str(repo),
                    "label": label,
                    "completed_files": completed_files,
                },
            )
            if on_file_done is not None:
                on_file_done(rel, idx + 1)

        dt = max(1e-6, time.monotonic() - t0)
        dedup_ratio = (bytes_in / max(1, bytes_new)) if bytes_in else 1.0
        speed_mb_s = (bytes_in / (1024 * 1024)) / dt

        manifest_plain = {
            "version": 1,
            "snapshot_id": snap_id,
            "label": label,
            "epoch": now_epoch,
            "timestamp": datetime.fromtimestamp(now_epoch, tz=timezone.utc).isoformat(timespec="seconds"),
            "key_id": self.keys().key_id,
            "perf_tier": self.perf_tier,
            "files": manifest_files,
            "stats": {
                "files": len(manifest_files),
                "bytes_in": bytes_in,
                "bytes_new": bytes_new,
                "bytes_deduped": bytes_deduped,
                "dedup_ratio": round(dedup_ratio, 2),
            },
        }
        manifest_bytes = json.dumps(manifest_plain, sort_keys=True, separators=(",", ":")).encode("utf-8")
        nonce = os.urandom(12)
        enc_manifest = aead_encrypt(self.keys().manifest_key, nonce, manifest_bytes, snap_id.encode("ascii"), alg="chacha20")
        signer = self.signer()
        sig = signer.sign(nonce + enc_manifest)
        envelope = {
            "version": 1,
            "snapshot_id": snap_id,
            "epoch": now_epoch,
            "timestamp": manifest_plain["timestamp"],
            "label": label,
            "key_id": self.keys().key_id,
            "nonce_b64": base64.b64encode(nonce).decode("ascii"),
            "ciphertext_b64": base64.b64encode(enc_manifest).decode("ascii"),
            "signature": {"alg": signer.alg, "node_id": signer.node_id, "public": signer.public, "sig": sig},
        }
        _atomic_write_json(repo / "snapshots" / f"{snap_id}.json", envelope)
        # Clear checkpoint only after signed manifest is atomically committed
        self.checkpoint_path.unlink(missing_ok=True)

        cfg["last_snapshot_id"] = snap_id
        cfg["last_backup_at"] = manifest_plain["timestamp"]
        cfg["ants_shards_stored"] = int(cfg.get("ants_shards_stored", 0)) + shards_sent
        self.save_config(cfg)

        return BackupReport(
            ok=True,
            snapshot_id=snap_id,
            target=str(repo),
            files_backed_up=len(manifest_files),
            bytes_in=bytes_in,
            bytes_stored_new=bytes_new,
            bytes_deduped=bytes_deduped,
            dedup_ratio=round(dedup_ratio, 2),
            duration_s=round(dt, 4),
            speed_mb_s=round(speed_mb_s, 2),
            resumed=resumed,
            ants_shards_sent=shards_sent,
            message=f"Backed up {len(manifest_files)} file(s) ({bytes_in} B -> {bytes_new} B new, {dedup_ratio:.2f}x dedup) to {snap_id}.",
        )

    # ------------------------------------------------------------ snapshots
    def list_snapshots(self, *, target_dir: Path | None = None) -> list[dict[str, Any]]:
        cfg = self.load_config()
        repo = Path(target_dir) if target_dir is not None else Path(cfg["default_target"])
        sdir = repo / "snapshots"
        if not sdir.is_dir():
            return []
        snaps: list[dict[str, Any]] = []
        for p in sorted(sdir.glob("*.json")):
            try:
                env = json.loads(p.read_text(encoding="utf-8"))
                snaps.append(
                    {
                        "snapshot_id": env["snapshot_id"],
                        "epoch": float(env.get("epoch", 0)),
                        "timestamp": env.get("timestamp", ""),
                        "label": env.get("label", ""),
                        "key_id": env.get("key_id", ""),
                    }
                )
            except Exception:
                continue
        return sorted(snaps, key=lambda x: x["epoch"])

    def _load_and_verify_manifest(self, repo: Path, snapshot_id: str) -> dict[str, Any]:
        env_path = repo / "snapshots" / f"{snapshot_id}.json"
        if not env_path.is_file():
            raise FileNotFoundError(f"Snapshot {snapshot_id} not found")
        env = json.loads(env_path.read_text(encoding="utf-8"))
        nonce = base64.b64decode(env["nonce_b64"])
        ct = base64.b64decode(env["ciphertext_b64"])
        sig = env.get("signature") or {}
        sig_alg = str(sig.get("alg", ""))
        sig_val = str(sig.get("sig", ""))
        if sig_alg == "hmac-sha256":
            sig_ok = hmac.compare_digest(self.signer().sign(nonce + ct), sig_val)
        else:
            sig_ok = verify_signature(str(sig.get("public", "")), nonce + ct, sig_val, sig_alg)
        if not sig_ok:
            raise ValueError(f"Manifest signature verification failed for {snapshot_id}")
        try:
            plain = aead_decrypt(self.keys().manifest_key, nonce, ct, snapshot_id.encode("ascii"), alg="chacha20")
        except InvalidTag as exc:
            raise ValueError(f"Manifest AEAD verification failed for {snapshot_id}") from exc
        return json.loads(plain.decode("utf-8"))

    # --------------------------------------------------------------- restore
    def restore(
        self,
        dest_dir: Path,
        *,
        snapshot_id: str | None = None,
        target_dir: Path | None = None,
        file_filter: str | None = None,
        allow_ants_fallback: bool = True,
    ) -> RestoreReport:
        t0 = time.monotonic()
        cfg = self.load_config()
        repo = Path(target_dir) if target_dir is not None else Path(cfg["default_target"])
        snaps = self.list_snapshots(target_dir=repo)
        if not snaps:
            return RestoreReport(False, "", 0, 0, 0.0, 0.0, str(dest_dir), message="No backups found.")
        sid = snapshot_id or snaps[-1]["snapshot_id"]
        if snapshot_id is None:
            trusted = str(cfg.get("last_snapshot_id") or "")
            if trusted and sid != trusted and any(s.get("snapshot_id") == trusted for s in snaps):
                sid = trusted
            elif trusted and sid != trusted and not any(s.get("snapshot_id") == trusted for s in snaps):
                return RestoreReport(False, sid, 0, 0, round(time.monotonic() - t0, 4), 0.0, str(dest_dir), corrupted=["Latest snapshot was removed or rolled back"], message="Restore refused: the latest known snapshot is missing.")
        try:
            manifest = self._load_and_verify_manifest(repo, sid)
        except Exception as exc:
            return RestoreReport(False, sid, 0, 0, round(time.monotonic() - t0, 4), 0.0, str(dest_dir), corrupted=[str(exc)], message=str(exc))

        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        files_restored = 0
        bytes_restored = 0
        corrupted: list[str] = []
        needle = (file_filter or "").strip().lower()

        for fentry in manifest.get("files", []):
            rel = str(fentry["path"])
            if needle and needle not in rel.lower():
                continue
            # Path traversal guard
            rel_path = Path(rel)
            if rel_path.is_absolute() or ".." in rel_path.parts:
                corrupted.append(f"Unsafe path rejected: {rel}")
                continue
            out_path = dest / rel_path
            dest_root = dest.resolve()
            probe = out_path
            unsafe = False
            while True:
                if probe.is_symlink():
                    unsafe = True
                    break
                if probe == dest or probe.parent == probe:
                    break
                probe = probe.parent
            try:
                resolved = out_path.resolve()
                resolved.relative_to(dest_root)
            except (ValueError, OSError):
                unsafe = True
            if unsafe:
                corrupted.append(f"Unsafe path rejected: {rel}")
                continue
            buf = bytearray()
            file_ok = True
            for cid in fentry.get("chunks", []):
                cpath = self._chunk_path(repo, cid)
                blob: bytes | None = cpath.read_bytes() if cpath.is_file() else None
                plain: bytes | None = None
                if blob is not None:
                    try:
                        plain = self._decrypt_chunk(cid, blob)
                    except (InvalidTag, ValueError, OSError):
                        plain = None
                if plain is None and allow_ants_fallback and cfg.get("ants_peers_enabled"):
                    recovered_blob = self._load_chunk_from_ants_peers(cid, cfg)
                    if recovered_blob is not None:
                        try:
                            plain = self._decrypt_chunk(cid, recovered_blob)
                        except Exception:
                            plain = None
                if plain is None:
                    corrupted.append(f"{rel}: chunk {cid[:12]} missing or tampered")
                    file_ok = False
                    break
                buf.extend(plain)
            if not file_ok:
                continue
            if hashlib.sha256(buf).hexdigest() != fentry.get("sha256"):
                corrupted.append(f"{rel}: SHA-256 mismatch after restore")
                continue
            _atomic_write_bytes(out_path, bytes(buf))
            files_restored += 1
            bytes_restored += len(buf)

        dt = max(1e-6, time.monotonic() - t0)
        speed = (bytes_restored / (1024 * 1024)) / dt
        ok = (len(corrupted) == 0) and (files_restored > 0 or not needle)
        msg = (
            f"Restored {files_restored} file(s) ({bytes_restored} B) from {sid} to {dest}."
            if ok
            else f"Restore failed for {sid}: {'; '.join(corrupted[:3]) or 'no matching files'}"
        )
        return RestoreReport(ok, sid, files_restored, bytes_restored, round(dt, 4), round(speed, 2), str(dest), corrupted, msg)

    def restore_by_chat_query(
        self,
        query: str,
        dest_dir: Path,
        *,
        target_dir: Path | None = None,
        now_epoch: float | None = None,
    ) -> RestoreReport:
        """Resolve natural-language time + file query using Rewind's timeline parser."""
        cfg = self.load_config()
        repo = Path(target_dir) if target_dir is not None else Path(cfg["default_target"])
        snaps = self.list_snapshots(target_dir=repo)
        if not snaps:
            return RestoreReport(False, "", 0, 0, 0.0, 0.0, str(dest_dir), message="No backups exist yet.")
        now_dt = datetime.fromtimestamp(now_epoch, tz=timezone.utc) if now_epoch is not None else None
        parsed = parse_rewind_request(query, now=now_dt)
        target_epoch = parsed.target_epoch
        chosen = snaps[-1]
        if target_epoch is not None:
            # Pick closest snapshot at or before target_epoch (or overall closest)
            before = [s for s in snaps if s["epoch"] <= target_epoch + 43200]
            pool = before or snaps
            chosen = min(pool, key=lambda s: abs(s["epoch"] - target_epoch))
        # Extract file hint from query (e.g. "thesis", "invoice.pdf")
        file_hint = getattr(parsed, "scope_target", "") or ""
        if not file_hint:
            import re
            m = re.search(r"(?:my|the|mon|ma|le|la|мою|мой|файл)s+([a-zA-Z0-9_.-а-яА-ЯёЁ]{3,40})", query, re.I)
            if m and m.group(1).lower() not in {"stuff", "files", "backup", "backups", "data", "system"}:
                file_hint = m.group(1)
        return self.restore(dest_dir, snapshot_id=chosen["snapshot_id"], target_dir=repo, file_filter=file_hint or None)

    def run_restore_drill(self, *, snapshot_id: str | None = None, target_dir: Path | None = None) -> RestoreDrillReport:
        """Restore latest snapshot into an isolated temp dir and verify every signature, AEAD tag, and SHA-256."""
        t0 = time.monotonic()
        cfg = self.load_config()
        repo = Path(target_dir) if target_dir is not None else Path(cfg["default_target"])
        snaps = self.list_snapshots(target_dir=repo)
        if not snaps:
            return RestoreDrillReport(False, "", 0, 0, False, 0.0, ["No snapshots found"], "Restore drill failed: no backups found.")
        sid = snapshot_id or snaps[-1]["snapshot_id"]
        errors: list[str] = []
        sig_ok = False
        chunks_checked = 0
        files_checked = 0
        try:
            manifest = self._load_and_verify_manifest(repo, sid)
            sig_ok = True
            with tempfile.TemporaryDirectory(prefix="sios-bkp-drill-") as td:
                rep = self.restore(Path(td), snapshot_id=sid, target_dir=repo)
                files_checked = rep.files_restored
                chunks_checked = sum(len(f.get("chunks", [])) for f in manifest.get("files", []))
                if not rep.ok:
                    errors.extend(rep.corrupted or [rep.message])
        except Exception as exc:
            errors.append(str(exc))

        dt = round(time.monotonic() - t0, 4)
        ok = sig_ok and len(errors) == 0
        cfg["last_drill_ok"] = ok
        cfg["last_drill_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.save_config(cfg)
        msg = (
            f"Restore drill PASSED for {sid}: {files_checked} file(s), {chunks_checked} chunk(s), Ed25519 + ChaCha20-Poly1305 verified in {dt}s."
            if ok
            else f"Restore drill FAILED for {sid}: {'; '.join(errors[:3])}"
        )
        return RestoreDrillReport(ok, sid, files_checked, chunks_checked, sig_ok, dt, errors, msg)


def backup_privacy_receipt_section(base_dir: Path | None = None) -> dict[str, Any]:
    """Summary embedded in Weekly Privacy Receipt (ADR 0051 / ADR 0061)."""
    eng = BackupEngine(base_dir=base_dir)
    cfg = eng.load_config()
    return {
        "encrypted_client_side": True,
        "cipher": "ChaCha20-Poly1305 + HKDF-SHA256 + Ed25519",
        "ants_peer_shards_enabled": bool(cfg.get("ants_peers_enabled", False)),
        "ants_shards_stored": int(cfg.get("ants_shards_stored", 0)),
        "last_snapshot_id": str(cfg.get("last_snapshot_id", "")),
        "last_backup_at": str(cfg.get("last_backup_at", "")),
        "last_drill_ok": cfg.get("last_drill_ok"),
        "last_drill_at": str(cfg.get("last_drill_at", "")),
    }
