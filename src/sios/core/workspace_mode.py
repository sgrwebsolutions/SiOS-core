"""First-class 3-mode user interaction model: Talk, Hybrid, and Manual (ADR 0099).

Persists the user's preferred shell experience under SIOS_HOME/ui_mode.json
without touching the network/connectivity mode controlled by `sios mode`
(local vs connected).

Modes:
- talk:   Chat & voice first — central Breath glass bar, zero desktop clutter.
- hybrid: Classic desktop, files and apps visible alongside an always-ready
          floating Breath bar (Ctrl+Space / Super+Space) so you can work
          manually or ask SiOS to take over any step mid-flow.
- manual: Clean classic desktop with optional quiet helper only when you
          struggle or ask.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.atomic import write_atomic_json
from sios.paths import sios_home
from sios.ui.home_scope import HOME_LOCK

VALID_INTERFACE_MODES: tuple[str, ...] = ("talk", "hybrid", "manual")
DEFAULT_INTERFACE_MODE = "talk"
UI_MODE_FILENAME = "ui_mode.json"

INTERFACE_MODE_SPECS: dict[str, dict[str, Any]] = {
    "talk": {
        "id": "talk",
        "label": "Talk",
        "tagline": "Chat & voice first — central Breath glass bar, zero desktop clutter.",
        "description": (
            "Just tell SiOS what you want in plain language or by voice. "
            "The central Breath glass bar stays front and center with no desktop clutter."
        ),
        "floating_bar": False,
        "manual_desktop": False,
        "quiet_helper": False,
        "hotkey": "Space",
    },
    "hybrid": {
        "id": "hybrid",
        "label": "Hybrid",
        "tagline": "Desktop & files alongside an always-ready floating Breath bar (Ctrl+Space / Super+Space).",
        "description": (
            "Use your classic desktop, files, and apps normally while keeping a floating "
            "Breath bar one keystroke away so SiOS can take over any step mid-flow."
        ),
        "floating_bar": True,
        "manual_desktop": True,
        "quiet_helper": True,
        "hotkey": "Ctrl+Space / Super+Space",
    },
    "manual": {
        "id": "manual",
        "label": "Manual",
        "tagline": "Clean classic desktop with optional quiet helper only when you struggle or ask.",
        "description": (
            "Familiar desktop, folders, and apps with zero AI clutter. "
            "SiOS stays quiet in the background unless you ask for help."
        ),
        "floating_bar": False,
        "manual_desktop": True,
        "quiet_helper": True,
        "hotkey": "Ctrl+K",
    },
}


def normalize_interface_mode(value: str | None) -> str:
    """Validate and normalize an interface mode string."""
    raw = str(value or "").strip().lower()
    aliases = {
        "breath": "talk",
        "voice": "talk",
        "chat": "talk",
        "classic": "manual",
        "desktop": "manual",
        "both": "hybrid",
    }
    resolved = aliases.get(raw, raw)
    if resolved not in VALID_INTERFACE_MODES:
        valid = ", ".join(VALID_INTERFACE_MODES)
        raise ValueError(f"Unsupported interface mode {value!r}; choose one of: {valid}")
    return resolved


def _mode_path(base_dir: Path | str | None = None) -> Path:
    root = Path(base_dir) if base_dir is not None else sios_home()
    return root / UI_MODE_FILENAME


def _build_state(mode: str, *, updated_at: str | None = None, source: str = "default") -> dict[str, Any]:
    spec = dict(INTERFACE_MODE_SPECS[mode])
    return {
        "mode": mode,
        "label": spec["label"],
        "tagline": spec["tagline"],
        "spec": spec,
        "available_modes": [dict(INTERFACE_MODE_SPECS[m]) for m in VALID_INTERFACE_MODES],
        "updated_at": updated_at or "",
        "source": source,
    }


def get_interface_mode(base_dir: Path | str | None = None) -> dict[str, Any]:
    """Read the persisted interface mode from SIOS_HOME/ui_mode.json."""
    path = _mode_path(base_dir)
    with HOME_LOCK:
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    mode = normalize_interface_mode(raw.get("mode"))
                    return _build_state(
                        mode,
                        updated_at=str(raw.get("updated_at") or ""),
                        source=str(raw.get("source") or "saved"),
                    )
            except (OSError, ValueError, TypeError):
                pass
    return _build_state(DEFAULT_INTERFACE_MODE, source="default")


def set_interface_mode(
    mode: str,
    base_dir: Path | str | None = None,
    *,
    source: str = "user",
) -> dict[str, Any]:
    """Persist the user's interface mode atomically under SIOS_HOME/ui_mode.json."""
    target = normalize_interface_mode(mode)
    path = _mode_path(base_dir)
    now = datetime.now(timezone.utc).isoformat()
    with HOME_LOCK:
        previous = DEFAULT_INTERFACE_MODE
        if path.is_file():
            try:
                old = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(old, dict) and old.get("mode") in VALID_INTERFACE_MODES:
                    previous = str(old["mode"])
            except (OSError, ValueError, TypeError):
                pass
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "mode": target,
            "updated_at": now,
            "source": str(source or "user")[:40],
        }
        write_atomic_json(path, record)
    state = _build_state(target, updated_at=now, source=str(source or "user")[:40])
    state["ok"] = True
    state["previous_mode"] = previous
    state["changed"] = previous != target
    state["message"] = f"Interface mode set to {state['label']}: {state['tagline']}"
    return state
