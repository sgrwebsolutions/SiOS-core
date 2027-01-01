"""Optional higher-accuracy STT add-on pack (Upgrade 135, ADR 0207).

The lean ISO ships with the compact base/tiny STT models only (staying under
2 GB). Machines with mid or strong hardware can optionally fetch the larger
multilingual faster-whisper-small model as a SHA-256-verified add-on pack
into $SIOS_HOME/addons/stt-small without root access or ISO bloat.

Weak PCs (< 6 GB RAM or weak hardware class) and Quiet comfort mode never
auto-fetch or activate stt-small.
"""

from __future__ import annotations

import hashlib
import json
import os
import tarfile
from pathlib import Path
from typing import Any

from sios.brain.fit import hardware_class_and_bucket
from sios.hardware import HardwareProfile

STT_SMALL_PACK = "stt-small"
MAX_STT_PACK_BYTES = 600 * 1024 * 1024
MAX_STT_EXTRACT_BYTES = 900 * 1024 * 1024


def _default_sios_home() -> Path:
    env = os.environ.get("SIOS_HOME", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".local" / "share" / "sios"


def stt_addon_dir(home: Path | str | None = None) -> Path:
    base = Path(home) if home is not None else _default_sios_home()
    return base / "addons" / STT_SMALL_PACK


def stt_addon_model_root(home: Path | str | None = None) -> Path | None:
    """Return the local directory containing the installed stt-small model, or None."""
    root = stt_addon_dir(home)
    if not (root / "installed.json").is_file():
        return None
    for cand in (
        root / "models--Systran--faster-whisper-small",
        root / "faster-whisper-small",
    ):
        if cand.is_dir() and any(cand.rglob("model.bin")):
            return root
    if (root / "model.bin").is_file():
        return root
    return None


def stt_addon_installed(home: Path | str | None = None) -> bool:
    return stt_addon_model_root(home) is not None


def can_install_stt_small(
    hw: HardwareProfile | None = None,
    *,
    ram_gb: float | None = None,
    comfort_mode: str = "balanced",
    connected: bool = False,
    on_battery: bool = False,
) -> tuple[bool, str]:
    """Gate optional stt-small add-on downloads so weak PCs and offline runs never suffer."""
    if not connected:
        return False, "Connected mode is off"
    if on_battery:
        return False, "Paused on battery power"
    if comfort_mode == "quiet":
        return False, "Quiet comfort mode keeps compact STT"
    if hw is not None:
        hw_class, _ = hardware_class_and_bucket(hw)
        total_ram = hw.ram_mb / 1024.0
    else:
        total_ram = float(ram_gb if ram_gb is not None else 8.0)
        hw_class = "strong" if total_ram >= 16.0 else ("mid" if total_ram >= 8.0 else "weak")
    if hw_class == "weak" or total_ram < 6.0:
        return False, f"Weak hardware tier ({total_ram:.1f} GB RAM) stays on compact STT"
    return True, f"Eligible for optional {STT_SMALL_PACK} pack ({hw_class}, {total_ram:.1f} GB RAM)"


def verify_and_extract_stt_pack(
    archive_path: Path | str,
    expected_sha256: str,
    *,
    home: Path | str | None = None,
) -> Path:
    """Fail-closed SHA-256 verification and safe extraction of an stt-small tarball."""
    src = Path(archive_path)
    if not src.is_file():
        raise FileNotFoundError(f"STT add-on archive not found: {src}")
    size = src.stat().st_size
    if size <= 0 or size > MAX_STT_PACK_BYTES:
        raise ValueError(f"STT add-on archive size out of bounds: {size}")
    digest = hashlib.sha256()
    with src.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    actual = digest.hexdigest().lower()
    want = (expected_sha256 or "").strip().lower()
    if not want or actual != want:
        raise ValueError(f"SHA-256 mismatch for {STT_SMALL_PACK}: expected {want}, got {actual}")

    dest = stt_addon_dir(home)
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()
    extracted_bytes = 0
    with tarfile.open(src, "r:*") as tf:
        members = tf.getmembers()
        for m in members:
            if m.issym() or m.islnk() or m.isdev():
                raise ValueError(f"Unsafe tar member in {STT_SMALL_PACK}: {m.name}")
            target = (dest / m.name).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise ValueError(f"Path traversal blocked in {STT_SMALL_PACK}: {m.name}")
            extracted_bytes += max(0, int(m.size))
            if extracted_bytes > MAX_STT_EXTRACT_BYTES:
                raise ValueError(f"Extracted size exceeds cap for {STT_SMALL_PACK}")
        try:
            tf.extractall(dest, members=members, filter="data")
        except TypeError:
            tf.extractall(dest, members=members)

    meta = {"pack": STT_SMALL_PACK, "model": "small", "sha256": actual, "bytes": extracted_bytes}
    (dest / "installed.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    if not stt_addon_installed(home):
        raise ValueError(f"Extracted {STT_SMALL_PACK} pack did not contain model.bin")
    return dest


def stt_addon_status(
    home: Path | str | None = None,
    *,
    hw: HardwareProfile | None = None,
    ram_gb: float | None = None,
    comfort_mode: str = "balanced",
) -> dict[str, Any]:
    installed = stt_addon_installed(home)
    eligible, reason = can_install_stt_small(hw, ram_gb=ram_gb, comfort_mode=comfort_mode, connected=True)
    return {
        "pack": STT_SMALL_PACK,
        "model": "small",
        "installed": installed,
        "recommended": eligible and not installed,
        "path": str(stt_addon_dir(home)) if installed else "",
        "reason": "Installed locally" if installed else reason,
    }
