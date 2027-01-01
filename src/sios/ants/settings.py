"""Hive participation levels, consent records, mirrors, and local sharing log.

Three levels:
  - off (default): fully private and offline; nothing pulled, nothing shared.
  - receive: pull sealed recipes and improvements only; share and publish
    nothing (not even verifications or acknowledgements).
  - full: receive, verify others' improvements, and share tested fixes.

Local mode always forces the Hive offline, regardless of level.
State lives in $SIOS_HOME/hive/.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sios.config import load_config
from sios.ants import TIER_FOR_PROFILE
# signing (and the cryptography package) loads only when identity() is called (ADR 0202).
if TYPE_CHECKING:
    from sios.ants.signing import Signer
from sios.paths import ensure_home, sios_home

LEVELS = ("off", "receive", "full")
CONSENT_VERSION = "v1"

CONSENT_TEXT = (
    "Join the Ants? 🐜 Every SiOS learns from the others, like ants building one colony. "
    "Only tested fixes are shared, never your files, chats or anything personal. "
    "Every fix is checked by many computers before anyone uses it, which we call proof of verification. "
    "You can change this anytime."
)

JOIN_EXPLANATION = (
    "Joining the Hive lets this SiOS share small, tested improvements (skills, prompts, recipes) "
    "with other SiOS computers, and try improvements they share. It never shares your files, "
    "chats, memory or personal data. Every improvement from others is tested on this computer "
    "before it is used, and can be undone. You can leave any time with: sios hive level off"
)


def consent_text_hash() -> str:
    return hashlib.sha256(CONSENT_TEXT.encode("utf-8")).hexdigest()[:16]


def hive_dir() -> Path:
    ensure_home()
    d = sios_home() / "hive"
    d.mkdir(parents=True, exist_ok=True)
    return d


def settings_path() -> Path:
    return hive_dir() / "settings.json"


DEFAULTS: dict[str, Any] = {
    "level": "off",
    "joined": False,
    "joined_at": "",
    "consent": {},
    "decide_later_at": "",
    "intro_shown_count": 0,
    "mirrors": [],
    "submit_url": "",
    "tier_override": "",  # simulation / testing only
    "known_size": 0,
    "known_head": "",
    "known_heads": {},
    "seen_entries": 0,
}


def load_settings() -> dict[str, Any]:
    data = dict(DEFAULTS)
    path = settings_path()
    migrated = False
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data.update(loaded)
                # Migrate v0 settings (joined: bool) -> v1 (level: off|receive|full).
                if "level" not in loaded and "joined" in loaded:
                    data["level"] = "full" if loaded.get("joined") else "off"
                    migrated = True
        except (OSError, json.JSONDecodeError):
            pass
    if data.get("level") not in LEVELS:
        data["level"] = "off"
    data["joined"] = data["level"] != "off"
    if migrated:
        save_settings(data)
    return data


def save_settings(data: dict[str, Any]) -> None:
    data = dict(data)
    if data.get("level") not in LEVELS:
        data["level"] = "off"
    data["joined"] = data["level"] != "off"
    path = settings_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def update_settings(**changes: Any) -> dict[str, Any]:
    data = load_settings()
    data.update(changes)
    save_settings(data)
    return data


def get_level() -> str:
    return str(load_settings().get("level", "off"))


def is_joined() -> bool:
    return get_level() != "off"


def mode() -> str:
    return str(load_config().get("mode", "local"))


def can_pull() -> bool:
    return get_level() in {"receive", "full"} and mode() != "local"


def can_publish() -> bool:
    return get_level() == "full" and mode() != "local"


def set_level(
    level: str,
    *,
    confirm: bool = True,
    now: datetime | None = None,
) -> tuple[bool, str]:
    target = (level or "").strip().lower()
    if target not in LEVELS:
        return False, "Choose a Hive level: full, receive, or off."
    if target == "full" and not confirm:
        return False, JOIN_EXPLANATION + "\nTo join, confirm with: sios hive level full"
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    consent = {
        "level": target,
        "at": ts,
        "version": CONSENT_VERSION,
        "text_hash": consent_text_hash(),
    }
    updates: dict[str, Any] = {
        "level": target,
        "joined": target != "off",
        "consent": consent,
        "decide_later_at": "",
    }
    if target != "off":
        updates["joined_at"] = ts
    update_settings(**updates)
    if target == "full":
        identity()
        sharing_log("level", "Switched Ants level to full (receive, verify, and share).", level=target, consent=consent)
        note = ""
        if mode() == "local":
            note = " You are in local mode, so nothing is shared until you switch to connected mode."
        return True, "Ants is set to full (receive, verify, and share). Turn it off anytime with: sios ants level off." + note
    if target == "receive":
        sharing_log("level", "Switched Ants level to receive (pull sealed fixes only; publish nothing).", level=target, consent=consent)
        note = ""
        if mode() == "local":
            note = " You are in local mode, so nothing is pulled until you switch to connected mode."
        return True, "Ants is set to receive (pull tested fixes only; nothing is shared or published)." + note
    sharing_log("level", "Switched Ants level to off. Fully private and offline.", level=target, consent=consent)
    return True, "Ants is off. Nothing is shared or pulled."


def record_decide_later(now: datetime | None = None) -> str:
    data = load_settings()
    count = int(data.get("intro_shown_count", 0)) + 1
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    update_settings(decide_later_at=ts, intro_shown_count=count)
    if count >= 2:
        return "Okay, keeping Ants off. I will not ask again. You can change it anytime with: sios ants level full|receive|off."
    return "Okay, keeping Ants off for now. I will ask once more in a week, then never again."


def should_prompt_consent(now: datetime | None = None) -> bool:
    """True on first run, or at most once after 7 days if user picked 'decide later'."""
    data = load_settings()
    if data.get("consent") and data["consent"].get("level"):
        return False
    if data.get("level") != "off":
        return False
    count = int(data.get("intro_shown_count", 0))
    if count >= 2:
        return False
    if count == 0:
        return True
    later = str(data.get("decide_later_at") or "")
    if not later:
        return False
    try:
        asked = datetime.fromisoformat(later)
    except ValueError:
        return False
    return (now or datetime.now()) - asked >= timedelta(days=7)


def join(confirm: bool) -> tuple[bool, str]:
    """Compatibility wrapper for v0 'join' -> level full."""
    if get_level() == "full":
        return True, "This SiOS is already in the Hive."
    if not confirm:
        return False, JOIN_EXPLANATION + "\nTo join, confirm with: sios hive join --yes"
    ok, msg = set_level("full", confirm=True)
    if ok:
        note = ""
        if mode() == "local":
            note = " You are in local mode, so nothing is shared until you switch to connected mode."
        return True, "Joined the Hive. You can leave any time with: sios hive leave." + note
    return ok, msg


def leave() -> str:
    """Compatibility wrapper for v0 'leave' -> level off."""
    set_level("off")
    return "Left the Hive. Nothing is shared or pulled any more."


def has_identity() -> bool:
    p = hive_dir() / "identity.json"
    if p.is_file():
        return True
    try:
        from sios.security.key_sealing import KeySealManager

        seal_base = p.parent.parent if p.parent.name in ("ants", "hive", "keys", "phone", "backup", "privacy") else p.parent
        return f"ants_{p.stem}" in KeySealManager(base_dir=seal_base).list_sealed_keys()
    except (OSError, ValueError, RuntimeError, ImportError):
        return False


def identity() -> Signer:
    from sios.ants.signing import load_or_create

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


def configured_mirrors() -> list[str]:
    env = os.environ.get("SIOS_HIVE_MIRRORS", "").strip()
    if env:
        return [m.strip() for m in env.split(",") if m.strip()]
    mirrors = load_settings().get("mirrors") or []
    return [str(m).strip() for m in mirrors if str(m).strip()]


def submit_url() -> str:
    env = os.environ.get("SIOS_HIVE_SUBMIT", "").strip()
    if env:
        return env
    return str(load_settings().get("submit_url") or "").strip()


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
    lines = path.read_text(encoding="utf-8").splitlines()
    if limit > 0:
        lines = lines[-limit:]
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


# Canonical Ants alias (hive_dir kept for backwards compatibility)
ants_dir = hive_dir
