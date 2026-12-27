"""Authenticated HTTP API helpers for Trust & Privacy Proof Center (ADR 0128)."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def get_trust_proof_api(base_dir: Path) -> tuple[int, dict[str, Any]]:
    from sios.core.trust_center import build_trust_proof, export_trust_receipt_text

    proof = build_trust_proof(sios_home=base_dir)
    proof["receipt_text"] = export_trust_receipt_text(sios_home=base_dir)
    return 200, proof


def post_trust_lockdown_preview_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.trust_center import preview_lockdown

    enable = bool(data.get("enable", True))
    res = preview_lockdown(enable=enable, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_trust_lockdown_apply_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.trust_center import apply_lockdown

    enable = bool(data.get("enable", True))
    confirm_token = data.get("confirm_token")
    res = apply_lockdown(
        enable=enable,
        confirm_token=str(confirm_token) if confirm_token is not None else None,
        sios_home=base_dir,
    )
    return (200 if res.get("ok") else 400), res


def post_trust_lockdown_undo_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.trust_center import undo_lockdown

    undo_id = data.get("undo_id")
    res = undo_lockdown(
        undo_id=str(undo_id) if undo_id else None,
        sios_home=base_dir,
    )
    return (200 if res.get("ok") else 400), res
