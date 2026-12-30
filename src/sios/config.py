"""Persistent SiOS configuration and first-boot setup."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

from sios.hardware import adapt, detect_hardware, first_boot_profile
from sios.paths import ensure_home, sios_home

DEFAULTS: dict[str, Any] = {
    "mode": "local",  # local | connected
    "allow_contribute": False,
    "mother_remote": "",
    "mother_branch": "main",
    "llm_backend": "auto",  # auto | mock | openai | ollama
    "llm_base_url": "",
    "llm_model": "",
    "confirm_risky": True,
    "allow_auto_app_installs": True,
    "first_boot_done": False,
    "first_boot_onboarding_done": False,
    "language": "en",
    "hardware": {},
    "adaptive": {},
}


def config_path() -> Path:
    return sios_home() / "config.json"


def load_config() -> dict[str, Any]:
    ensure_home()
    path = config_path()
    data = deepcopy(DEFAULTS)
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = {}
        if isinstance(loaded, dict):
            data.update(loaded)
    return data


def save_config(data: dict[str, Any]) -> Path:
    ensure_home()
    path = config_path()
    merged = deepcopy(DEFAULTS)
    merged.update(data)
    path.write_text(json.dumps(merged, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def update_config(**changes: Any) -> dict[str, Any]:
    data = load_config()
    data.update(changes)
    save_config(data)
    return data


def run_first_boot(force: bool = False) -> dict[str, Any]:
    data = load_config()
    if data.get("first_boot_done") and data.get("hardware") and not force:
        return data
    profile = first_boot_profile()
    data["hardware"] = profile["hardware"]
    data["adaptive"] = profile["adaptive"]
    data["first_boot_done"] = True
    save_config(data)
    return data


def refresh_hardware() -> dict[str, Any]:
    hardware = detect_hardware()
    adaptive = adapt(hardware)
    return update_config(hardware=hardware.to_dict(), adaptive=adaptive.to_dict())
