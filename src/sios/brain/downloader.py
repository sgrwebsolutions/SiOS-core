"""Sandboxed resumable model downloader with SHA-256 verification, disk budget & pacing (ADR 0064)."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import ipaddress
import urllib.parse
import urllib.request


def validate_download_url(url: str, *, allow_local_http: bool = False) -> tuple[bool, str]:
    parsed = urllib.parse.urlparse(url or "")
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("https", "http"):
        return False, f"Blocked disallowed URL scheme: {scheme}"
    if not host:
        return False, "Missing host in download URL"
    from sios.security.guard import validate_safe_url
    ok_u, why_u = validate_safe_url(url, allow_private=allow_local_http)
    if not ok_u:
        return False, why_u
    if host in ("169.254.169.254", "metadata.google.internal"):
        return False, "Blocked cloud metadata SSRF host"
    if scheme == "http" and not (allow_local_http and host in ("127.0.0.1", "localhost")):
        return False, "Plain HTTP blocked (HTTPS required)"
    try:
        ip = ipaddress.ip_address(host)
        if (ip.is_private or ip.is_link_local or ip.is_loopback) and not (allow_local_http and ip.is_loopback):
            return False, f"Blocked private/loopback SSRF IP: {host}"
    except ValueError:
        pass
    return True, "ok"
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from sios.brain.catalog import ModelCandidate
from sios.config import load_config

ROLLBACK_DISK_HEADROOM_GB = 1.5
LOW_BATTERY_PCT = 30


@dataclass
class DownloadResult:
    ok: bool
    status: str  # downloaded | resumed | already_present | deferred_pacing | disk_budget_exceeded | checksum_mismatch | error
    path: str = ""
    bytes_downloaded: int = 0
    resumed_from_bytes: int = 0
    sha256: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def check_download_pacing(
    *,
    metered: bool | None = None,
    on_ac: bool = True,
    battery_pct: int = 100,
    background: bool = True,
    force: bool = False,
) -> tuple[bool, str]:
    """Enforce metered-network and battery pacing for background model downloads."""
    if force or not background:
        return True, "user-requested download allowed"
    if metered is None:
        cfg = load_config()
        metered = bool(cfg.get("metered_network") or os.environ.get("SIOS_METERED_NETWORK") == "1")
    if metered:
        return False, "Deferred background model download: metered network detected."
    if (not on_ac) and battery_pct < LOW_BATTERY_PCT:
        return False, f"Deferred background model download: on battery at {battery_pct}% (< {LOW_BATTERY_PCT}%)."
    return True, "pacing ok"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _http_fetch_range(url: str, start_offset: int, timeout_s: int = 60) -> tuple[bytes, bool]:
    """Fetch bytes from url starting at start_offset. Returns (data, server_honored_range)."""
    headers = {"User-Agent": "SiOS-ModelScout/1.0"}
    if start_offset > 0:
        headers["Range"] = f"bytes={start_offset}-"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        status = getattr(resp, "status", 200)
        data = resp.read()
        return data, (start_offset > 0 and status == 206)


def download_candidate_resumable(
    candidate: ModelCandidate,
    dest_dir: Path,
    *,
    max_disk_budget_gb: float | None = None,
    free_disk_gb: float | None = None,
    background: bool = True,
    force: bool = False,
    on_ac: bool = True,
    battery_pct: int = 100,
    metered: bool | None = None,
    fetch_range: Callable[[str, int], tuple[bytes, bool]] | None = None,
) -> DownloadResult:
    """Download a candidate into a sandboxed .staging dir with resume, disk budget, and SHA-256 check."""
    ok_pace, pace_msg = check_download_pacing(
        metered=metered,
        on_ac=on_ac,
        battery_pct=battery_pct,
        background=background,
        force=force,
    )
    if not ok_pace:
        return DownloadResult(ok=False, status="deferred_pacing", reason=pace_msg)

    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", candidate.filename or f"{candidate.id}.gguf")
    final_path = dest_dir / safe_name

    # Fast path: already downloaded and checksum-verified
    if final_path.is_file() and candidate.sha256:
        existing_hash = _sha256_file(final_path)
        if existing_hash.lower() == candidate.sha256.lower():
            return DownloadResult(
                ok=True,
                status="already_present",
                path=str(final_path),
                bytes_downloaded=0,
                sha256=existing_hash,
                reason="Verified existing model file.",
            )

    # Disk budget & free space check (preserving rollback headroom)
    size_gb = (candidate.size_bytes / (1024 ** 3)) if candidate.size_bytes > 0 else 0.5
    if max_disk_budget_gb is not None and size_gb > max_disk_budget_gb:
        return DownloadResult(
            ok=False,
            status="disk_budget_exceeded",
            reason=f"Candidate ({size_gb:.2f} GB) exceeds disk budget ({max_disk_budget_gb:.2f} GB).",
        )
    if free_disk_gb is None:
        try:
            free_disk_gb = shutil.disk_usage(dest_dir).free / (1024 ** 3)
        except OSError:
            free_disk_gb = 10.0
    needed_gb = size_gb + ROLLBACK_DISK_HEADROOM_GB
    if free_disk_gb < needed_gb:
        return DownloadResult(
            ok=False,
            status="disk_budget_exceeded",
            reason=f"Insufficient free disk ({free_disk_gb:.2f} GB free < {needed_gb:.2f} GB needed with rollback headroom).",
        )

    # Sandboxed staging dir (0700)
    staging = dest_dir / ".staging"
    staging.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(staging, 0o700)
    except OSError:
        pass
    part_path = staging / f"{safe_name}.part"
    if part_path.is_symlink():
        raise ValueError(f"Refused symlinked staging file: {part_path}")
    resumed_from = part_path.stat().st_size if part_path.is_file() else 0

    fetcher = fetch_range or (lambda u, off: _http_fetch_range(u, off))
    try:
        chunk, honored_range = fetcher(candidate.url, resumed_from)
    except Exception as exc:
        return DownloadResult(ok=False, status="error", resumed_from_bytes=resumed_from, reason=f"Download error: {exc}")

    mode = "ab" if (resumed_from > 0 and honored_range) else "wb"
    if mode == "wb":
        resumed_from = 0
    with part_path.open(mode) as fh:
        fh.write(chunk)

    actual_hash = _sha256_file(part_path)
    if candidate.sha256 and actual_hash.lower() != candidate.sha256.lower():
        part_path.unlink(missing_ok=True)
        return DownloadResult(
            ok=False,
            status="checksum_mismatch",
            bytes_downloaded=len(chunk),
            resumed_from_bytes=resumed_from,
            sha256=actual_hash,
            reason=f"SHA-256 mismatch: expected {candidate.sha256[:12]}..., got {actual_hash[:12]}...",
        )

    os.replace(part_path, final_path)
    return DownloadResult(
        ok=True,
        status="resumed" if resumed_from > 0 else "downloaded",
        path=str(final_path),
        bytes_downloaded=len(chunk),
        resumed_from_bytes=resumed_from,
        sha256=actual_hash,
        reason="Downloaded and SHA-256 verified.",
    )
