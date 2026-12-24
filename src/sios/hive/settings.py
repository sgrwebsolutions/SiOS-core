"""Hive opt-in settings and the local sharing log.

The Hive is off by default. Joining needs an explicit confirmation, leaving
is one switch. State lives in $SIOS_HOME/hive/.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from sios.config import load_config
from sios.hive import TIER_FOR_PROFILE
from sios.hive.signing import Signer, load_or_create
from sios.paths import ensure_home, sios_home

JOIN_EXPLANATION = (
    "Joining the Hive lets this SiOS share small, tested improvements (skills, prompts, recipes) "
    "with other SiOS computers, and try improvements they share. It never shares your files, "
    "chats, memory or personal data. Every improvement from others is tested on this computer "
    "before it is used, and can be undone. You can leave any time with: sios hive leave"
)


def hive_dir() -> Path:
    ensure_home()
    d = sios_home() / "hive"
    d.mkdir(parents=True, exist_ok=True)
    return d


def settings_path() -> Path:
    return hive_dir() / "settings.json"


DEFAULTS: dict[str, Any] = {
    "joined": False,
    "joined_at": "",
    "tier_override": "",  # simulation / testing only
    "known_size": 0,
    "known_head": "",
    "seen_entries": 0,
}


def load_settings() -> dict[str, Any]:
    data = dict(DEFAULTS)
    path = settings_path()
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data.update(loaded)
        except (OSError, json.JSONDecodeError):
            pass
    return data


def save_settings(data: dict[str, Any]) -> None:
    path = settings_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def update_settings(**changes: Any) -> dict[str, Any]:
    data = load_settings()
    data.update(changes)
    save_settings(data)
    return data


def is_joined() -> bool:
    return bool(load_settings().get("joined"))


def mode() -> str:
    return str(load_config().get("mode", "local"))


def join(confirm: bool) -> tuple[bool, str]:
    if is_joined():
        return True, "This SiOS is already in the Hive."
    if not confirm:
        return False, JOIN_EXPLANATION + "\nTo join, confirm with: sios hive join --yes"
    update_settings(joined=True, joined_at=datetime.now().isoformat(timespec="seconds"))
    identity()
    sharing_log("join", "Joined the Hive (opt-in confirmed).")
    note = ""
    if mode() == "local":
        note = " You are in local mode, so nothing is shared until you switch to connected mode."
    return True, "Joined the Hive. You can leave any time with: sios hive leave." + note


def leave() -> str:
    update_settings(joined=False)
    sharing_log("leave", "Left the Hive. Nothing is shared or pulled any more.")
    return "Left the Hive. Nothing is shared or pulled any more."


def identity() -> Signer:
    return load_or_create(hive_dir() / "identity.json")


def hardware_class() -> str:
    override = str(load_settings().get("tier_override") or "")
    if override in {"weak", "mid", "strong"}:
        return override
    cfg = load_config()
    tier = (cfg.get("adaptive") or {}).get("tier")
    if not tier:
        from sios.hardware import classify_tier, detect_hardware

        tier = classify_tier(detect_hardware())
    return TIER_FOR_PROFILE.get(str(tier), "weak")


def sharing_log_path() -> Path:
    return hive_dir() / "sharing-log.jsonl"


def sharing_log(event: str, message: str, **extra: Any) -> None:
    entry = {"time": datetime.now().isoformat(timespec="seconds"), "event": event, "message": message, **extra}
    with sharing_log_path().open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n")


def read_sharing_log(limit: int = 50) -> list[dict[str, Any]]:
    path = sharing_log_path()
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines()[-limit:]:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out
