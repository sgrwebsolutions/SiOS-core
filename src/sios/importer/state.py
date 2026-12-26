"""First-boot offer state for Optional Old-OS File Import (ADR 0027)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from sios.paths import ensure_home, sios_home

FIRST_BOOT_OPTIONS: tuple[str, ...] = ("Yes", "Not now", "Never")


@dataclass
class ImportOffer:
    should_show: bool
    old_os_label: str
    question: str
    options: list[str]
    state: str  # pending | not_now | never | accepted | completed

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _state_path() -> Path:
    ensure_home()
    return sios_home() / "old_os_import_state.json"


def load_offer_state() -> dict[str, Any]:
    p = _state_path()
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"state": "pending", "old_os_label": ""}


def save_offer_state(data: dict[str, Any]) -> None:
    p = _state_path()
    p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def get_first_boot_offer(old_os_label: str | None) -> ImportOffer:
    """Return the one-time first-boot offer when installed alongside another OS."""
    st = load_offer_state()
    cur = str(st.get("state") or "pending")
    label = (old_os_label or st.get("old_os_label") or "").strip()
    if not label:
        return ImportOffer(False, "", "", list(FIRST_BOOT_OPTIONS), cur)
    # Offer at most once at first boot; never nag after Not now / Never / Completed
    should_show = cur == "pending"
    return ImportOffer(
        should_show=should_show,
        old_os_label=label,
        question=f"Want me to bring over your files from {label}?",
        options=list(FIRST_BOOT_OPTIONS),
        state=cur,
    )


def record_offer_response(choice: str, old_os_label: str = "") -> ImportOffer:
    """Persist user's choice: 'Yes', 'Not now', or 'Never'."""
    norm = choice.strip().lower()
    if norm in ("yes", "y", "accept"):
        new_state = "accepted"
    elif norm in ("never", "no", "n", "don't ask again"):
        new_state = "never"
    else:
        new_state = "not_now"
    data = {"state": new_state, "old_os_label": old_os_label}
    save_offer_state(data)
    return ImportOffer(
        should_show=False,
        old_os_label=old_os_label,
        question=f"Want me to bring over your files from {old_os_label}?" if old_os_label else "",
        options=list(FIRST_BOOT_OPTIONS),
        state=new_state,
    )


# ------------------------------------------------------------------ receipts (ADR 0093)

_RECEIPTS_FILE = "old_os_import_receipts.json"


def _receipts_path(base_dir: Path | None = None) -> Path:
    if base_dir is None:
        ensure_home()
        return sios_home() / _RECEIPTS_FILE
    return Path(base_dir) / _RECEIPTS_FILE


def load_import_receipts(base_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return previously recorded copy-only old-OS import receipts (oldest first)."""
    p = _receipts_path(base_dir)
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    items = data.get("receipts") if isinstance(data, dict) else None
    return [r for r in items if isinstance(r, dict)] if isinstance(items, list) else []


def record_import_receipt(receipt: dict[str, Any], base_dir: Path | None = None) -> None:
    """Append one import receipt atomically (keeps the latest 100)."""
    import os
    import tempfile

    p = _receipts_path(base_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    items = load_import_receipts(base_dir)
    items.append(dict(receipt))
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"receipts": items[-100:]}, indent=2) + "\n")
        os.replace(tmp, str(p))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
