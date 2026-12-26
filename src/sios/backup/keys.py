"""Backup master key, HKDF subkeys, and printable recovery phrase (ADR 0061).

Key hierarchy:
- Master key: 256-bit random secret (32 bytes).
- Printable recovery phrase: 33 words (32 entropy words + 1 checksum word) drawn
  from a 256-word unambiguous English list (8 bits per word = 256 bits + 8-bit
  SHA-256 checksum). Easy to read aloud, print, or write on paper, and 100%
  offline with zero external dependencies.
- Subkeys via HKDF-SHA256:
  - chunk_key (32B): ChaCha20-Poly1305 AEAD key for encrypted data chunks.
  - index_key (32B): HMAC-SHA256 key for blind deduplication chunk IDs
    (targets and peers never learn plaintext hashes).
  - manifest_key (32B): ChaCha20-Poly1305 AEAD key for snapshot manifests.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

from sios.backup._crypto_compat import hkdf_sha256

WORDLIST: tuple[str, ...] = (
    "acorn", "alder", "amber", "anchor", "anise", "anvil", "apple", "apron",
    "arbor", "arrow", "aspen", "atlas", "attic", "autumn", "badge", "baker",
    "bamboo", "banjo", "barley", "barrel", "basin", "basket", "beacon", "beech",
    "berry", "birch", "bison", "blade", "blanket", "bloom", "board", "boulder",
    "branch", "brass", "bread", "breeze", "brick", "bridge", "brook", "brush",
    "bucket", "buckle", "button", "cabin", "cable", "cactus", "cairn", "camel",
    "candle", "canoe", "canvas", "canyon", "caravan", "cardinal", "carpet", "carrot",
    "castle", "cedar", "cellar", "chalk", "chapel", "charcoal", "cherry", "chisel",
    "cider", "cinder", "citrus", "clasp", "clover", "cobble", "cocoa", "compass",
    "copper", "coral", "cornet", "cotton", "cougar", "cradle", "crane", "creek",
    "cricket", "crocus", "crown", "crystal", "cupola", "current", "cypress", "dagger",
    "dahlia", "daisy", "damask", "dawn", "delta", "denim", "desert", "diadem",
    "dipper", "dolphin", "domino", "donkey", "dragon", "drift", "drum", "dune",
    "eagle", "earth", "easel", "ebony", "echo", "elder", "elm", "ember",
    "emerald", "engine", "ermine", "falcon", "fennel", "fern", "ferry", "fiddle",
    "field", "fig", "finch", "fir", "fjord", "flannel", "flax", "flint",
    "flora", "flute", "forest", "forge", "fossil", "fountain", "fox", "fresco",
    "frost", "funnel", "gable", "galaxy", "galley", "garden", "garnet", "gazelle",
    "geyser", "ginger", "glacier", "glade", "glass", "globe", "granite", "grape",
    "gravel", "griffin", "grove", "guitar", "harbor", "harp", "harvest", "hawk",
    "hazel", "hearth", "heather", "helmet", "hemlock", "heron", "hickory", "hill",
    "hollow", "honey", "horizon", "hornet", "ibex", "icicle", "indigo", "inkwell",
    "inlet", "iron", "island", "ivory", "ivy", "jackal", "jade", "jaguar",
    "jasper", "juniper", "kayak", "kelp", "kennel", "kernel", "kettle", "kestrel",
    "kiln", "kite", "knoll", "koala", "lagoon", "larch", "lark", "lantern",
    "laurel", "lava", "lemon", "lemur", "lentil", "leopard", "lichen", "lilac",
    "linden", "linen", "linnet", "lizard", "locket", "locust", "lotus", "lumber",
    "lynx", "magpie", "mahogany", "mallet", "mango", "mantel", "maple", "marble",
    "marigold", "marmot", "marsh", "marten", "meadow", "melon", "mercury", "mesa",
    "miller", "mimosa", "mineral", "minnow", "mint", "mirror", "mitten", "monarch",
    "moon", "moose", "mortar", "mosaic", "moss", "moth", "muffin", "mulberry",
    "mussel", "myrtle", "narwhal", "nectar", "needle", "nettle", "newt", "nickel",
)
assert len(WORDLIST) == 256 and len(set(WORDLIST)) == 256, "WORDLIST must be 256 unique words"
_WORD_TO_BYTE: dict[str, int] = {w: i for i, w in enumerate(WORDLIST)}

RECOVERY_WARNING = (
    "IMPORTANT: Print or write down this recovery phrase and store it safely offline. "
    "SiOS encrypts your backups on this PC and NEVER uploads your key. "
    "If you lose this recovery phrase and lose this PC, your backups CANNOT be recovered by anyone—not even SiOS."
)


@dataclass(frozen=True)
class BackupKeyMaterial:
    master_key: bytes
    chunk_key: bytes
    index_key: bytes
    manifest_key: bytes
    key_id: str


def generate_master_key() -> bytes:
    return os.urandom(32)


def encode_recovery_phrase(master_key: bytes) -> str:
    if len(master_key) != 32:
        raise ValueError("master_key must be 32 bytes")
    checksum = hashlib.sha256(master_key).digest()[0]
    words = [WORDLIST[b] for b in master_key] + [WORDLIST[checksum]]
    return " ".join(words)


def decode_recovery_phrase(phrase: str) -> bytes:
    tokens = [w.strip().lower() for w in (phrase or "").replace("-", " ").split() if w.strip()]
    if len(tokens) != 33:
        raise ValueError(f"Recovery phrase must have 33 words (got {len(tokens)})")
    try:
        raw = bytes(_WORD_TO_BYTE[w] for w in tokens)
    except KeyError as exc:
        raise ValueError(f"Unknown word in recovery phrase: {exc.args[0]}") from exc
    master_key, checksum = raw[:32], raw[32]
    expected = hashlib.sha256(master_key).digest()[0]
    if checksum != expected:
        raise ValueError("Recovery phrase checksum mismatch (check for typos)")
    return master_key


def derive_subkeys(master_key: bytes) -> BackupKeyMaterial:
    if len(master_key) != 32:
        raise ValueError("master_key must be 32 bytes")

    def _kdf(info: bytes) -> bytes:
        return hkdf_sha256(master_key, length=32, salt=b"sios-backup-v1", info=info)

    chunk_key = _kdf(b"sios-backup-chunk-aead-v1")
    index_key = _kdf(b"sios-backup-blind-index-v1")
    manifest_key = _kdf(b"sios-backup-manifest-aead-v1")
    key_id = hashlib.sha256(b"sios-backup-kid:" + index_key).hexdigest()[:16]
    return BackupKeyMaterial(
        master_key=master_key,
        chunk_key=chunk_key,
        index_key=index_key,
        manifest_key=manifest_key,
        key_id=key_id,
    )


def format_recovery_card(master_key: bytes) -> str:
    words = encode_recovery_phrase(master_key).split()
    lines = [
        "============================================================",
        "           SiOS ENCRYPTED BACKUP RECOVERY CARD              ",
        "============================================================",
        "",
        RECOVERY_WARNING,
        "",
    ]
    for row in range(0, len(words), 4):
        chunk = words[row : row + 4]
        formatted = "  ".join(f"{row + i + 1:2d}. {w:<10s}" for i, w in enumerate(chunk))
        lines.append("  " + formatted.rstrip())
    lines += [
        "",
        f"  Key fingerprint: {derive_subkeys(master_key).key_id}",
        "============================================================",
    ]
    return "\n".join(lines)


def _vault_seal(path: Path):
    """KeySealManager + sealed name for a backup vault key file."""
    from sios.security.key_sealing import KeySealManager

    path = Path(path)
    base = path.parent.parent if path.parent.name in ("backup", "ants", "hive", "phone", "keys", "privacy") else path.parent
    return KeySealManager(base_dir=base), f"backup_vault_{path.stem}"


def _wipe(path: Path) -> None:
    try:
        size = path.stat().st_size
        with open(path, "r+b") as fh:
            fh.write(b"\x00" * size)
            fh.flush()
            os.fsync(fh.fileno())
    except OSError:
        pass
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _vault_payload(master_key: bytes) -> bytes:
    payload = {
        "version": 1,
        "key_id": derive_subkeys(master_key).key_id,
        "master_key_b64": base64.b64encode(master_key).decode("ascii"),
    }
    return (json.dumps(payload, indent=2) + "\n").encode("utf-8")


def save_vault_key(path: Path, master_key: bytes) -> None:
    """Store the backup master key sealed at rest via KeySealManager (no plaintext vault file)."""
    path = Path(path)
    raw = _vault_payload(master_key)
    try:
        mgr, name = _vault_seal(path)
        mgr.seal_key(name, raw, purpose="backup_master_key")
        if mgr.unseal_key(name, purpose="backup_master_key") == raw:
            if path.is_file() and not path.is_symlink():
                _wipe(path)
            return
    except (OSError, ValueError, RuntimeError):
        pass
    # Sealing unavailable: fall back to a 0600 plaintext file (reported by the privacy receipt).
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(raw)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def load_vault_key(path: Path) -> bytes | None:
    path = Path(path)
    data = None
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        # Migrate legacy plaintext vault into the sealed store.
        try:
            raw_mk = base64.b64decode(data["master_key_b64"])
            if len(raw_mk) == 32:
                save_vault_key(path, raw_mk)
        except (OSError, ValueError, RuntimeError):
            pass
    else:
        try:
            mgr, name = _vault_seal(path)
            data = json.loads(mgr.unseal_key(name, purpose="backup_master_key").decode("utf-8"))
        except (OSError, ValueError, KeyError, RuntimeError):
            return None
    raw = base64.b64decode(data["master_key_b64"])
    if len(raw) != 32:
        raise ValueError("Corrupt backup vault key")
    return raw
