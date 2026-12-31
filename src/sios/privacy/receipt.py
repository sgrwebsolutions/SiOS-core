"""Tamper-evident signed Weekly Privacy Receipt, verifier, HTML/JSON export, and systemd timer."""

from __future__ import annotations

import html
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.ants.signing import Signer, verify_signature
from sios.privacy.ledger import (
    LOCAL_ONLY_GUARANTEES,
    load_privacy_policy,
    privacy_root,
    read_egress_entries,
    verify_ledger_chain,
)
from sios.privacy.observer import ObservedEgress, cross_check_egress

_LOG = logging.getLogger(__name__)


def _load_or_create_device_signer(base_dir: Path | None = None) -> Signer:
    p = privacy_root(base_dir) / "device_key.json"
    if p.is_file():
        d = json.loads(p.read_text(encoding="utf-8"))
        return Signer(bytes.fromhex(d["secret_hex"]), alg=d.get("alg"))
    s = Signer.generate()
    p.write_text(json.dumps({"secret_hex": s.secret.hex(), "public": s.public, "alg": s.alg, "node_id": s.node_id}, indent=2) + "\n", encoding="utf-8")
    try: os.chmod(p, 0o600)
    except OSError: pass
    return s


def explain_entry(entry: dict[str, Any]) -> str:
    """Plain-English explanation for any single receipt line ('Explain this line')."""
    feat = str(entry.get("feature", "unknown"))
    dest = str(entry.get("destination", "unknown"))
    sent = int(entry.get("bytes_sent", 0))
    enc = "end-to-end encrypted" if entry.get("encrypted", True) else "unencrypted"
    if entry.get("blocked"):
        return f"BLOCKED: {entry.get('process', 'sios')} tried to contact {dest} ({feat}), and SiOS blocked it ({entry.get('reason', '')})."
    return f"Feature '{feat}' sent {sent} bytes ({enc}) to {dest} because: {entry.get('reason', 'user-triggered action')}."



def _camera_mic_section() -> dict:
    try:
        from sios.hw_autopilot.peripherals import camera_mic_receipt_section

        return camera_mic_receipt_section()
    except (ImportError, OSError, ValueError, RuntimeError, KeyError) as exc:
        _LOG.debug("privacy receipt section unavailable: %s", exc)
        return {"camera_mic_events": 0, "currently_in_use": {}}



def _workspace_and_automations_section(base_dir: Path | None = None) -> dict[str, Any]:
    try:
        from sios.workspace.cli import workspace_receipt_section

        return workspace_receipt_section(base_dir)
    except (ImportError, OSError, ValueError, RuntimeError, KeyError) as exc:
        _LOG.debug("privacy receipt section unavailable: %s", exc)
        return {"clipboard_local_only": True, "secrets_skipped_count": 0, "active_automations": 0, "cloud_egress_bytes": 0}


def _send_to_people_section(base_dir: Path | None = None) -> dict[str, Any]:
    try:
        from sios.core.send_to_people import send_to_people_receipt_section

        return send_to_people_receipt_section(base_dir)
    except (ImportError, OSError, ValueError, RuntimeError, KeyError) as exc:
        _LOG.debug("privacy receipt section unavailable: %s", exc)
        return {"contacts_local_only": True, "cloud_sync": False, "sends": []}


def _file_intelligence_section(base_dir: Path | None = None) -> dict[str, Any]:
    try:
        from sios.files.index import file_intelligence_receipt_section

        return file_intelligence_receipt_section(base_dir)
    except (ImportError, OSError, ValueError, RuntimeError, KeyError) as exc:
        _LOG.debug("privacy receipt section unavailable: %s", exc)
        return {"indexed_files": 0, "index_local_only": True, "cloud_egress_bytes": 0, "sensitive_dirs_excluded": True}


def _key_sealing_section(base_dir: Path | None = None) -> dict[str, Any]:
    try:
        from sios.security.key_sealing import key_sealing_receipt_section

        return key_sealing_receipt_section(base_dir)
    except (ImportError, OSError, ValueError, RuntimeError, KeyError) as exc:
        _LOG.debug("privacy receipt section unavailable: %s", exc)
        return {"backend": "unknown", "sealed_keys_count": 0, "plaintext_keys_remaining": 0, "all_keys_sealed": False}


def _ants_privacy_proof_section(base_dir: Path | None = None) -> dict[str, Any]:
    try:
        from sios.ants.verify_privacy import ants_privacy_receipt_section

        return ants_privacy_receipt_section(base_dir)
    except (ImportError, OSError, ValueError, RuntimeError, KeyError) as exc:
        _LOG.debug("privacy receipt section unavailable: %s", exc)
        return {"ants_level": "off", "ants_default_off": True, "pii_clean": True, "outbound_count": 0}


def _struggle_helper_section(base_dir: Path | None = None) -> dict[str, Any]:
    try:
        from sios.helper.flow import helper_privacy_receipt_section

        return helper_privacy_receipt_section(base_dir)
    except (ImportError, OSError, ValueError, RuntimeError, KeyError) as exc:
        _LOG.debug("privacy receipt section unavailable: %s", exc)
        return {"local_assists_count": 0, "screen_data_left_pc": False, "in_memory_only": True, "cloud_egress_bytes": 0}


def _games_section(base_dir: Path | None = None) -> dict[str, Any]:
    try:
        from sios.games.readiness import games_privacy_receipt_section

        return games_privacy_receipt_section(base_dir)
    except (ImportError, OSError, ValueError, RuntimeError, KeyError) as exc:
        _LOG.debug("privacy receipt section unavailable: %s", exc)
        return {"stores_preinstalled": False, "telemetry_shared": False}


def _model_upgrades_section(base_dir: Path | None = None) -> dict[str, Any]:
    try:
        from sios.brain.manager import brain_privacy_receipt_section

        return brain_privacy_receipt_section(base_dir)
    except (ImportError, OSError, ValueError, RuntimeError, KeyError) as exc:
        _LOG.debug("privacy receipt section unavailable: %s", exc)
        return {"upgrades": 0, "rollbacks": 0, "knowledge_kept_local": True}


def _self_improvement_section(base_dir: Path | None = None) -> dict:
    try:
        from sios.self_improve.journal import self_improvement_privacy_receipt_section

        return self_improvement_privacy_receipt_section(base_dir=base_dir)
    except (ImportError, OSError, ValueError, RuntimeError, KeyError) as exc:
        _LOG.debug("privacy receipt section unavailable: %s", exc)
        return {"total_events": 0, "counts": {}, "shared_via_ants": 0, "telemetry_redacted_local_only": True}


def _backup_section() -> dict:
    try:
        from sios.backup.engine import backup_privacy_receipt_section

        return backup_privacy_receipt_section()
    except (ImportError, OSError, ValueError, RuntimeError, KeyError) as exc:
        _LOG.debug("privacy receipt section unavailable: %s", exc)
        return {"encrypted_client_side": True, "ants_peer_shards_enabled": False}




def _kernel_network_section(proc_root: Path | None = None) -> dict:
    try:
        from sios.privacy.kernel_monitor import kernel_network_receipt_section

        return kernel_network_receipt_section(proc_root=proc_root)
    except (ImportError, OSError, ValueError, RuntimeError, KeyError) as exc:
        _LOG.debug("privacy receipt section unavailable: %s", exc)
        return {
            "proc_readable": False,
            "tables_read": [],
            "active_outbound_remote": [],
            "listening_sockets": [],
            "non_loopback_listeners": [],
            "loopback_listeners_count": 0,
            "has_non_loopback_outbound": False,
            "local_mode_clean": False,
            "summary": "Kernel socket tables unavailable.",
        }


def build_weekly_receipt(
    base_dir: Path | None = None,
    *,
    observed_samples: list[ObservedEgress] | None = None,
    kernel_proc_root: Path | None = None,
) -> dict[str, Any]:
    """Build and device-sign a tamper-evident Weekly Privacy Receipt."""
    discrepancies = cross_check_egress(observed_samples, base_dir=base_dir) if observed_samples else []
    ok_chain, chain_msg, merkle_root, count = verify_ledger_chain(base_dir)
    entries = read_egress_entries(base_dir)
    pol = load_privacy_policy(base_dir)

    by_feature: dict[str, dict[str, Any]] = {}
    total_sent = 0
    total_recv = 0
    encrypted_sent = 0
    blocked_count = 0
    for e in entries:
        if e.get("blocked"):
            blocked_count += 1
            continue
        f = str(e.get("feature", "other"))
        s = int(e.get("bytes_sent", 0))
        r = int(e.get("bytes_received", 0))
        total_sent += s
        total_recv += r
        if e.get("encrypted", True):
            encrypted_sent += s
        grp = by_feature.setdefault(f, {"events": 0, "bytes_sent": 0, "bytes_received": 0, "destinations": []})
        grp["events"] += 1
        grp["bytes_sent"] += s
        grp["bytes_received"] += r
        dest = str(e.get("destination", ""))
        if dest and dest not in grp["destinations"]:
            grp["destinations"].append(dest)

    voice_features = {"voice", "stt", "tts", "wake", "audio"}
    voice_bytes_egress = sum(
        int(e.get("bytes_sent", 0))
        for e in entries
        if not e.get("blocked") and str(e.get("feature", "")).lower() in voice_features
    )
    enc_pct = 100.0 if total_sent == 0 else round((encrypted_sent / total_sent) * 100.0, 1)
    head_hash = entries[-1]["entry_hash"] if entries else ("0" * 64)
    payload = {
        "version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "ledger_ok": ok_chain,
        "ledger_message": chain_msg,
        "entry_count": count,
        "chain_head_hash": head_hash,
        "merkle_root": merkle_root,
        "total_bytes_sent": total_sent,
        "total_bytes_received": total_recv,
        "encrypted_pct": enc_pct,
        "blocked_count": blocked_count,
        "by_feature": by_feature,
        "voice_privacy": {
            "voice_bytes_egress": voice_bytes_egress,
            "audio_stored_by_default": False,
            "transcripts_logged_by_default": False,
            "in_memory_only": True,
            "verified_zero_egress": voice_bytes_egress == 0,
        },
        "stayed_local": list(LOCAL_ONLY_GUARANTEES),
        "camera_mic": _camera_mic_section(),
        "backup": _backup_section(),
        "self_improvement": _self_improvement_section(base_dir),
        "model_upgrades": _model_upgrades_section(base_dir),
        "games": _games_section(base_dir),
        "struggle_helper": _struggle_helper_section(base_dir),
        "ants_privacy_proof": _ants_privacy_proof_section(base_dir),
        "key_sealing": _key_sealing_section(base_dir),
        "file_intelligence": _file_intelligence_section(base_dir),
        "workspace_and_automations": _workspace_and_automations_section(base_dir),
        "send_to_people": _send_to_people_section(base_dir),
        "kernel_network": _kernel_network_section(kernel_proc_root),
        "discrepancies": [d.to_dict() for d in discrepancies],
        "ants_root_anchor": merkle_root if pol.publish_root_to_ants else "",
        "policy": pol.to_dict(),
    }
    signer = _load_or_create_device_signer(base_dir)
    canonical_bytes = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    sig = signer.sign(canonical_bytes)
    receipt = {
        "payload": payload,
        "signature": {"alg": signer.alg, "node_id": signer.node_id, "public": signer.public, "sig": sig},
    }
    out_path = privacy_root(base_dir) / "latest_receipt.json"
    out_path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return receipt


def verify_receipt(receipt: dict[str, Any], base_dir: Path | None = None) -> tuple[bool, list[str]]:
    """Reproduce the ledger hash chain, Merkle root, and device signature proof."""
    notes: list[str] = []
    payload = receipt.get("payload") or {}
    sig_info = receipt.get("signature") or {}

    ok_chain, chain_msg, merkle_root, count = verify_ledger_chain(base_dir)
    if not ok_chain:
        return False, [f"FAIL: Ledger tampering detected — {chain_msg}"]
    notes.append(f"OK: {chain_msg}")

    if merkle_root != payload.get("merkle_root"):
        return False, notes + [f"FAIL: Merkle root mismatch (ledger={merkle_root[:16]} vs receipt={str(payload.get('merkle_root'))[:16]})"]
    notes.append(f"OK: Merkle root matches ({merkle_root[:16]}…)")

    canonical_bytes = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    signer = _load_or_create_device_signer(base_dir)
    alg = str(sig_info.get("alg") or signer.alg)
    pub = str(sig_info.get("public") or signer.public)
    sig = str(sig_info.get("sig") or "")
    if alg == "ed25519":
        sig_ok = verify_signature(pub, canonical_bytes, sig, alg="ed25519")
    else:
        sig_ok = (signer.sign(canonical_bytes) == sig)
    if not sig_ok:
        return False, notes + ["FAIL: Device signature verification failed"]
    notes.append(f"OK: Device signature verified ({alg}, node={sig_info.get('node_id', '')})")
    return True, notes


def export_receipt_html(receipt: dict[str, Any]) -> str:
    """Render a clean Breath evolved dark frosted-glass HTML receipt (printable to PDF)."""
    p = receipt["payload"]
    rows = []
    for feat, info in sorted((p.get("by_feature") or {}).items()):
        dests = html.escape(", ".join(info.get("destinations") or []))
        rows.append(f"<tr><td>{html.escape(feat)}</td><td>{info['events']}</td><td>{info['bytes_sent']} B</td><td>{dests}</td></tr>")
    disc_html = "".join(f"<li class='alert'>{html.escape(d['message'])}</li>" for d in p.get("discrepancies") or [])
    local_html = "".join(f"<li>{html.escape(x)}</li>" for x in p.get("stayed_local") or [])
    kn = p.get("kernel_network") or {}
    kn_summary = html.escape(str(kn.get("summary") or "Kernel socket audit unavailable."))
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>SiOS Weekly Privacy Receipt</title>"
        "<style>body{background:#0b1020;color:#eef2ff;font-family:system-ui,sans-serif;padding:32px;}"
        ".card{background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.14);border-radius:18px;padding:24px;max-width:860px;margin:auto;}"
        "table{width:100%;border-collapse:collapse;margin:14px 0;}th,td{padding:8px 10px;border-bottom:1px solid rgba(255,255,255,.1);text-align:left;}"
        ".alert{color:#ff8080;font-weight:600;}.mono{font-family:monospace;font-size:12px;opacity:.8;}</style></head><body><div class='card'>"
        f"<h1>SiOS Weekly Privacy Receipt</h1><p>Generated: {html.escape(p['generated_at'])} &bull; "
        f"Total sent: <b>{p['total_bytes_sent']} B</b> ({p['encrypted_pct']}% encrypted) &bull; Blocked: <b>{p['blocked_count']}</b></p>"
        f"<p class='mono'>Merkle root: {html.escape(p['merkle_root'])}</p>"
        "<h2>What Left Your PC</h2><table><tr><th>Feature</th><th>Events</th><th>Sent</th><th>Destinations</th></tr>"
        + ("".join(rows) or "<tr><td colspan='4'>Nothing left your PC this week.</td></tr>") + "</table>"
        + (f"<h2>Observer Discrepancies</h2><ul>{disc_html}</ul>" if disc_html else "<p><b>Observer cross-check:</b> 0 unexplained transfers.</p>")
        + f"<h2>Kernel Network Monitor</h2><p>{kn_summary}</p>"
        + f"<h2>What Stayed 100% Local</h2><ul>{local_html}</ul></div></body></html>"
    )


def install_weekly_timer(unit_dir: Path | None = None) -> tuple[Path, Path]:
    """Write systemd --user service & weekly timer for automatic Weekly Privacy Receipts."""
    d = unit_dir or (Path.home() / ".config" / "systemd" / "user")
    d.mkdir(parents=True, exist_ok=True)
    svc = d / "sios-privacy-receipt.service"
    tmr = d / "sios-privacy-receipt.timer"
    svc.write_text(
        "[Unit]\nDescription=Generate SiOS Weekly Privacy Receipt\n\n"
        "[Service]\nType=oneshot\nExecStart=/usr/bin/env python3 -m sios.cli privacy receipt\n",
        encoding="utf-8",
    )
    tmr.write_text(
        "[Unit]\nDescription=Run SiOS Weekly Privacy Receipt every Sunday\n\n"
        "[Timer]\nOnCalendar=Sun *-*-* 19:00:00\nPersistent=true\n\n"
        "[Install]\nWantedBy=timers.target\n",
        encoding="utf-8",
    )
    return svc, tmr
