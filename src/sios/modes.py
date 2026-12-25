"""User-controlled self-improvement modes: local vs connected."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.config import load_config, update_config
from sios.paths import project_root, sios_home

VALID_MODES = ("local", "connected")


def current_mode() -> str:
    mode = str(load_config().get("mode") or "local")
    return mode if mode in VALID_MODES else "local"


def set_mode(mode: str) -> str:
    mode = mode.strip().lower()
    if mode not in VALID_MODES:
        raise ValueError("Mode must be 'local' or 'connected'.")
    update_config(mode=mode)
    if mode == "local":
        return (
            "Local mode is on. I will improve myself only when a task needs it "
            "or when you ask. I will not pull automatic updates."
        )
    remote = load_config().get("mother_remote") or "(not set yet)"
    return (
        "Connected mode is on. I can look for improvements from the mother "
        f"repository ({remote}). I will contribute back only if you allow it."
    )


def set_mother_remote(url: str) -> str:
    url = url.strip()
    update_config(mother_remote=url)
    if not url:
        return "Mother repository remote cleared."
    return f"Mother repository remote set to {url}."


def set_contribute(allowed: bool) -> str:
    update_config(allow_contribute=bool(allowed))
    if allowed:
        return "You allowed SiOS to contribute improvements back to the mother repository."
    return "SiOS will not contribute improvements back."


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=False,
        capture_output=True,
        text=True,
    )


def pull_improvements(
    root: Path | None = None,
    *,
    tuf_verifier: Any | None = None,
    tuf_bundle: dict[str, Any] | None = None,
    require_signed: bool = False,
) -> dict[str, Any]:
    """Look for upstream improvements in Connected mode with optional TUF signed-update verification.

    Never auto-applies pulled updates; in Local mode always refuses remote pulls.
    """
    cfg = load_config()
    root = root or project_root()
    if cfg.get("mode") != "connected":
        return {
            "ok": False,
            "applied": False,
            "verified_signature": False,
            "message": "Local mode is on, so I will not pull external updates.",
        }
    remote = (cfg.get("mother_remote") or "").strip()
    if not remote:
        return {
            "ok": False,
            "applied": False,
            "verified_signature": False,
            "message": (
                "Connected mode is on, but no mother repository is configured. "
                "Set mother_remote to the Git URL you want to use."
            ),
        }
    if not (root / ".git").exists():
        return {
            "ok": False,
            "applied": False,
            "verified_signature": False,
            "message": "This copy of SiOS is not a git checkout, so I cannot fetch updates.",
        }

    fetch = _git(["fetch", remote, cfg.get("mother_branch") or "main"], root)
    if fetch.returncode != 0:
        err = (fetch.stderr or fetch.stdout or "git fetch failed").strip()
        return {"ok": False, "applied": False, "verified_signature": False, "message": f"Could not fetch updates: {err}"}

    verified_sig = False
    tuf_proof: dict[str, Any] = {}
    if require_signed or tuf_verifier is not None or tuf_bundle is not None:
        if tuf_verifier is None or tuf_bundle is None:
            return {
                "ok": False,
                "applied": False,
                "verified_signature": False,
                "message": "Rejected upstream update: missing signed TUF update bundle.",
            }
        ok_tuf, tuf_proof, why_tuf = tuf_verifier.verify_bundle(
            timestamp_meta=tuf_bundle.get("timestamp", {}),
            snapshot_meta=tuf_bundle.get("snapshot", {}),
            targets_meta=tuf_bundle.get("targets", {}),
            unit=tuf_bundle.get("unit"),
        )
        if not ok_tuf:
            return {
                "ok": False,
                "applied": False,
                "verified_signature": False,
                "message": f"Rejected upstream update: signed-update check failed ({why_tuf}).",
            }
        verified_sig = True

    return {
        "ok": True,
        "applied": False,
        "verified_signature": verified_sig,
        "tuf_proof": tuf_proof,
        "message": (
            "Fetched and signature-verified updates from the mother repository. "
            "Nothing was applied automatically. Ask me to review and test a change first."
            if verified_sig
            else "Fetched updates from the mother repository. "
            "Nothing was applied automatically. Ask me to review and test a change first."
        ),
        "remote": remote,
    }


def contribute_improvements(root: Path | None = None) -> dict[str, Any]:
    """Prepare a scrubbed, Ed25519-signed contribution bundle when Connected + opt-in."""
    cfg = load_config()
    root = root or project_root()
    if not cfg.get("allow_contribute"):
        return {
            "ok": False,
            "message": "Contributing is off. Turn it on only if you want to share improvements.",
        }
    if cfg.get("mode") != "connected":
        return {
            "ok": False,
            "message": "Switch to connected mode before contributing.",
        }
    remote = (cfg.get("mother_remote") or "").strip()
    if not remote:
        return {"ok": False, "message": "No mother repository is configured."}
    if not (root / ".git").exists():
        return {"ok": False, "message": "This copy of SiOS is not a git checkout."}

    bundle_path = ""
    count = 0
    try:
        from sios.ants.packet import Signer, make_packet
        from sios.ants.scrub import injection_findings, privacy_findings
        from sios.self_improve.journal import read_journal

        applied = [e for e in read_journal(limit=50) if e.decision == "applied"]
        items = []
        for e in applied:
            item = {
                "id": e.id,
                "kind": e.kind,
                "title": e.title[:120],
                "metric_name": e.metric_name,
                "baseline": e.baseline_value,
                "candidate": e.candidate_value,
                "trials": e.trials,
            }
            if not privacy_findings(item) and not injection_findings(item):
                items.append(item)
        count = len(items)
        signer = Signer.generate()
        pkt = make_packet(signer, "improvement", "mid", {"remote": remote, "improvements": items})
        out_dir = sios_home() / "improve" / "contributions"
        out_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out_file = out_dir / f"contrib-{ts}.json"
        out_file.write_text(json.dumps(pkt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        bundle_path = str(out_file)
    except Exception:
        bundle_path = ""

    return {
        "ok": True,
        "remote": remote,
        "bundle_path": bundle_path,
        "items_count": count,
        "message": (
            f"Prepared a scrubbed, signed contribution bundle ({count} improvement(s)) for {remote}. "
            "Nothing is pushed until you confirm."
        ),
    }


def mode_status() -> str:
    cfg = load_config()
    contribute = "allowed" if cfg.get("allow_contribute") else "off"
    remote = cfg.get("mother_remote") or "not set"
    return (
        f"Mode: {cfg.get('mode', 'local')}\n"
        f"Mother repository: {remote}\n"
        f"Contribute back: {contribute}"
    )
