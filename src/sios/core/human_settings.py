"""Zero-Jargon Human Settings & Quick Switches with one-click Undo (ADR 0105).

Lets users control everyday PC and SiOS comfort settings in plain English
without nested menus or technical jargon, and undo any change in one click:
- text_size:      "normal" | "large" | "extra_large"
- high_contrast:  bool
- warm_screen:    bool
- quiet_mode:     bool
- voice_muted:    bool
- voice_speed:    "slower" | "normal" | "faster"
- interface_mode: "talk" | "hybrid" | "manual"  (wired to workspace_mode.py)
- power_profile:  "eco" | "balanced" | "full"   (wired to hardware_tuner.py)

Persisted atomically in SIOS_HOME/human_settings.json (0o600) with a bounded
undo stack in SIOS_HOME/human_settings_history.json (0o600). Zero sudo, zero
arbitrary command execution, zero fabricated state.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.atomic import write_atomic_json
from sios.core.hardware_tuner import (
    VALID_TUNING_PROFILES,
    get_tuning_profile,
    normalize_tuning_profile,
    set_tuning_profile,
)
from sios.core.workspace_mode import (
    VALID_INTERFACE_MODES,
    get_interface_mode,
    normalize_interface_mode,
    set_interface_mode,
)
from sios.paths import sios_home
from sios.ui.home_scope import HOME_LOCK

HUMAN_SETTINGS_FILENAME = "human_settings.json"
HUMAN_SETTINGS_HISTORY_FILENAME = "human_settings_history.json"
MAX_UNDO_HISTORY = 50

VALID_TEXT_SIZES: tuple[str, ...] = ("normal", "large", "extra_large")
VALID_VOICE_SPEEDS: tuple[str, ...] = ("slower", "normal", "faster")
VALID_VOICE_GENDERS: tuple[str, ...] = ("male", "female")

LOCAL_DEFAULTS: dict[str, Any] = {
    "text_size": "normal",
    "high_contrast": False,
    "warm_screen": False,
    "dark_mode": False,
    "quiet_mode": False,
    "voice_muted": False,
    "voice_speed": "normal",
    "voice_gender": "male",
}

ALL_SETTING_KEYS: tuple[str, ...] = (
    "text_size",
    "high_contrast",
    "warm_screen",
    "dark_mode",
    "quiet_mode",
    "voice_muted",
    "voice_speed",
    "voice_gender",
    "interface_mode",
    "power_profile",
)

TEXT_SIZE_LABELS: dict[str, str] = {
    "normal": "Normal",
    "large": "Large",
    "extra_large": "Extra large",
}

VOICE_SPEED_LABELS: dict[str, str] = {
    "slower": "Slower",
    "normal": "Normal",
    "faster": "Faster",
}

VOICE_GENDER_LABELS: dict[str, str] = {
    "male": "Calm Male",
    "female": "Warm Female",
}

SETTING_DISPLAY_NAMES: dict[str, str] = {
    "text_size": "Text size",
    "high_contrast": "High contrast",
    "warm_screen": "Warm screen",
    "dark_mode": "Dark mode",
    "quiet_mode": "Quiet mode",
    "voice_muted": "Voice replies",
    "voice_speed": "Voice speed",
    "voice_gender": "Voice",
    "interface_mode": "Interface mode",
    "power_profile": "Power profile",
}


def _resolve_root(base_dir: Path | str | None = None) -> Path:
    return Path(base_dir).resolve() if base_dir is not None else sios_home()


def _settings_path(base_dir: Path | str | None = None) -> Path:
    return _resolve_root(base_dir) / HUMAN_SETTINGS_FILENAME


def _history_path(base_dir: Path | str | None = None) -> Path:
    return _resolve_root(base_dir) / HUMAN_SETTINGS_HISTORY_FILENAME


def _write_private_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic_json(path, payload)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _read_local_settings(base_dir: Path | str | None = None) -> dict[str, Any]:
    data = dict(LOCAL_DEFAULTS)
    path = _settings_path(base_dir)
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if raw.get("text_size") in VALID_TEXT_SIZES:
                    data["text_size"] = str(raw["text_size"])
                if isinstance(raw.get("high_contrast"), bool):
                    data["high_contrast"] = raw["high_contrast"]
                if isinstance(raw.get("warm_screen"), bool):
                    data["warm_screen"] = raw["warm_screen"]
                if isinstance(raw.get("dark_mode"), bool):
                    data["dark_mode"] = raw["dark_mode"]
                if isinstance(raw.get("quiet_mode"), bool):
                    data["quiet_mode"] = raw["quiet_mode"]
                if isinstance(raw.get("voice_muted"), bool):
                    data["voice_muted"] = raw["voice_muted"]
                if raw.get("voice_speed") in VALID_VOICE_SPEEDS:
                    data["voice_speed"] = str(raw["voice_speed"])
                if raw.get("voice_gender") in VALID_VOICE_GENDERS:
                    data["voice_gender"] = str(raw["voice_gender"])
        except (OSError, ValueError, TypeError):
            pass
    return data


def _read_history(base_dir: Path | str | None = None) -> list[dict[str, Any]]:
    path = _history_path(base_dir)
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return [entry for entry in raw if isinstance(entry, dict)][-MAX_UNDO_HISTORY:]
    except (OSError, ValueError, TypeError):
        pass
    return []


def _coerce_bool(value: Any, key: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "on", "yes", "1", "enable", "enabled"):
            return True
        if low in ("false", "off", "no", "0", "disable", "disabled"):
            return False
    raise ValueError(f"{key} must be a boolean (true or false).")


def validate_setting(key: str, value: Any) -> tuple[str, Any]:
    """Validate and normalize a single human setting key/value pair."""
    norm_key = str(key or "").strip().lower()
    if norm_key not in ALL_SETTING_KEYS:
        valid = ", ".join(ALL_SETTING_KEYS)
        raise ValueError(f"Unknown setting '{key}'. Supported settings: {valid}.")

    if norm_key == "text_size":
        raw = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
        aliases = {
            "normal": "normal",
            "default": "normal",
            "medium": "normal",
            "standard": "normal",
            "large": "large",
            "big": "large",
            "bigger": "large",
            "extra_large": "extra_large",
            "xlarge": "extra_large",
            "huge": "extra_large",
            "largest": "extra_large",
        }
        resolved = aliases.get(raw)
        if resolved not in VALID_TEXT_SIZES:
            raise ValueError("text_size must be one of: normal, large, extra_large.")
        return norm_key, resolved

    if norm_key in ("high_contrast", "warm_screen", "dark_mode", "quiet_mode", "voice_muted"):
        return norm_key, _coerce_bool(value, norm_key)

    if norm_key == "voice_speed":
        raw = str(value or "").strip().lower()
        aliases = {
            "slow": "slower",
            "slower": "slower",
            "normal": "normal",
            "default": "normal",
            "medium": "normal",
            "fast": "faster",
            "faster": "faster",
            "quick": "faster",
        }
        resolved = aliases.get(raw)
        if resolved not in VALID_VOICE_SPEEDS:
            raise ValueError("voice_speed must be one of: slower, normal, faster.")
        return norm_key, resolved

    if norm_key == "voice_gender":
        raw = str(value or "").strip().lower()
        aliases = {
            "male": "male",
            "calm male": "male",
            "calm_male": "male",
            "man": "male",
            "female": "female",
            "warm female": "female",
            "warm_female": "female",
            "woman": "female",
        }
        resolved = aliases.get(raw)
        if resolved not in VALID_VOICE_GENDERS:
            raise ValueError("voice_gender must be one of: male, female.")
        return norm_key, resolved

    if norm_key == "interface_mode":
        return norm_key, normalize_interface_mode(str(value or ""))

    if norm_key == "power_profile":
        return norm_key, normalize_tuning_profile(str(value or ""))

    raise ValueError(f"Unsupported setting '{key}'.")


def _format_value_human(key: str, value: Any) -> str:
    if key == "text_size":
        return TEXT_SIZE_LABELS.get(str(value), str(value))
    if key == "voice_speed":
        return VOICE_SPEED_LABELS.get(str(value), str(value))
    if key == "voice_gender":
        return VOICE_GENDER_LABELS.get(str(value), str(value))
    if key == "voice_muted":
        return "muted" if value else "on"
    if key in ("high_contrast", "warm_screen", "dark_mode", "quiet_mode"):
        return "on" if value else "off"
    if key == "interface_mode":
        return str(value).capitalize()
    if key == "power_profile":
        return str(value).capitalize()
    return str(value)


def _describe_change(key: str, value: Any) -> str:
    if key == "text_size":
        return f"Text size is now {TEXT_SIZE_LABELS.get(str(value), str(value)).lower()}."
    if key == "high_contrast":
        return "High contrast is now on." if value else "High contrast is now off."
    if key == "warm_screen":
        return "Warm screen (night comfort) is now on." if value else "Warm screen is now off."
    if key == "dark_mode":
        return "Dark mode is now on." if value else "Dark mode is now off."
    if key == "quiet_mode":
        return "Quiet mode (do not disturb) is now on." if value else "Quiet mode is now off."
    if key == "voice_muted":
        return "Voice replies are now muted." if value else "Voice replies are now unmuted."
    if key == "voice_speed":
        return f"Voice speed is now {VOICE_SPEED_LABELS.get(str(value), str(value)).lower()}."
    if key == "voice_gender":
        return f"Switched to the {VOICE_GENDER_LABELS.get(str(value), str(value))} voice."
    if key == "interface_mode":
        return f"Interface mode is now {str(value).capitalize()}."
    if key == "power_profile":
        return f"Power profile is now {str(value).capitalize()}."
    return f"Updated {key} to {value}."


def _snapshot_all(base_dir: Path | str | None = None) -> dict[str, Any]:
    local = _read_local_settings(base_dir)
    mode_state = get_interface_mode(base_dir)
    tune_state = get_tuning_profile(base_dir)
    return {
        "text_size": local["text_size"],
        "high_contrast": local["high_contrast"],
        "warm_screen": local["warm_screen"],
        "dark_mode": local["dark_mode"],
        "quiet_mode": local["quiet_mode"],
        "voice_muted": local["voice_muted"],
        "voice_speed": local["voice_speed"],
        "voice_gender": local["voice_gender"],
        "interface_mode": str(mode_state.get("mode") or "talk"),
        "power_profile": str(tune_state.get("profile") or "balanced"),
    }


def get_human_settings(base_dir: Path | str | None = None) -> dict[str, Any]:
    """Return current plain-English human settings plus undo availability."""
    with HOME_LOCK:
        settings = _snapshot_all(base_dir)
        history = _read_history(base_dir)
    last_entry = history[-1] if history else None
    return {
        "ok": True,
        "settings": settings,
        "can_undo": bool(history),
        "undo_count": len(history),
        "last_undo_label": str(last_entry.get("label") or "") if last_entry else "",
        "options": {
            "text_size": list(VALID_TEXT_SIZES),
            "voice_speed": list(VALID_VOICE_SPEEDS),
            "voice_gender": list(VALID_VOICE_GENDERS),
            "interface_mode": list(VALID_INTERFACE_MODES),
            "power_profile": list(VALID_TUNING_PROFILES),
        },
    }


def parse_human_setting_request(
    text: str,
    *,
    current: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Deterministically parse a plain-English comfort/setting request."""
    raw = str(text or "").strip()
    if not raw:
        return None
    low = re.sub(r"\s+", " ", raw.lower()).strip()
    cur = current or dict(LOCAL_DEFAULTS)

    if re.search(
        r"\bundo\b.*\b(?:setting|change|that|last)\b|\brevert\b.*\b(?:setting|last\s+change)\b",
        low,
    ):
        return {"action": "undo"}

    if re.search(
        r"\breset\b.*\b(?:display|screen|text|visual|appearance)\b|\bdefault\s+display\b",
        low,
    ):
        return {"action": "reset_display"}

    # Text size
    if re.search(r"\bextra\s+large\s+(?:text|font)|\bhuge\s+(?:text|font)|\blargest\s+(?:text|font)", low):
        return {"action": "apply", "key": "text_size", "value": "extra_large"}
    if re.search(r"\b(?:normal|default|standard|regular)\s+(?:text|font)(?:\s+size)?\b|\breset\s+(?:text|font)\s+size\b", low):
        return {"action": "apply", "key": "text_size", "value": "normal"}
    if re.search(r"\b(?:make|set|turn)?\s*(?:the\s+)?(?:text|font|words|letters)\s+(?:bigger|larger|up)\b|\bbigger\s+(?:text|font)\b|\blarger\s+(?:text|font)\b|\blarge\s+(?:text|font)\b", low):
        cur_size = str(cur.get("text_size") or "normal")
        next_size = "extra_large" if cur_size == "large" else ("extra_large" if cur_size == "extra_large" else "large")
        return {"action": "apply", "key": "text_size", "value": next_size}
    if re.search(r"\b(?:make|set)?\s*(?:the\s+)?(?:text|font|words|letters)\s+(?:smaller|down)\b|\bsmaller\s+(?:text|font)\b", low):
        cur_size = str(cur.get("text_size") or "normal")
        next_size = "large" if cur_size == "extra_large" else "normal"
        return {"action": "apply", "key": "text_size", "value": next_size}

    # High contrast
    if re.search(r"\bhigh\s+contrast\b", low):
        turn_off = bool(re.search(r"\b(?:off|disable|stop|no|normal|remove)\b", low))
        return {"action": "apply", "key": "high_contrast", "value": not turn_off}

    # Dark mode / light mode
    if re.search(r"\bdark\s+(?:mode|theme)\b", low):
        turn_off = bool(re.search(r"\b(?:off|disable|stop|light)\b", low))
        return {"action": "apply", "key": "dark_mode", "value": not turn_off}
    if re.search(r"\blight\s+(?:mode|theme)\b", low):
        return {"action": "apply", "key": "dark_mode", "value": False}

    # Warm screen / night comfort
    if re.search(r"\bwarm\s+screen\b|\bscreen\s+warmer\b|\bmake\s+(?:the\s+)?screen\s+warmer\b|\bnight\s+(?:mode|comfort|light)\b|\bblue\s+light\b", low):
        turn_off = bool(re.search(r"\b(?:off|disable|stop|normal|cooler|cool)\b", low))
        return {"action": "apply", "key": "warm_screen", "value": not turn_off}
    if re.search(r"\b(?:make|turn)\s+(?:the\s+)?screen\s+cooler\b|\bcool\s+screen\b", low):
        return {"action": "apply", "key": "warm_screen", "value": False}

    # Quiet mode / Do not disturb
    if re.search(r"\bquiet\s+mode\b|\bdo\s+not\s+disturb\b|\bdnd\b|\bquiet\s+notifications\b|\bsilence\s+notifications\b", low):
        turn_off = bool(re.search(r"\b(?:off|disable|stop|end|allow)\b", low))
        return {"action": "apply", "key": "quiet_mode", "value": not turn_off}

    # Voice muted
    if re.search(
        r"\bunmute\s+(?:the\s+|your\s+|my\s+|sios\s+)?voice\b"
        r"|\bturn\s+(?:your\s+)?voice\s+(?:back\s+)?on\b"
        r"|\bvoice\s+(?:replies\s+)?on\b"
        r"|\bspeak\s+again\b",
        low,
    ):
        return {"action": "apply", "key": "voice_muted", "value": False}
    if re.search(
        r"\bmute\s+(?:the\s+|your\s+|my\s+|sios\s+)?voice\b"
        r"|\bturn\s+(?:off\s+(?:your\s+)?voice|(?:your\s+)?voice\s+off)\b"
        r"|\bvoice\s+(?:replies\s+)?off\b"
        r"|\bstop\s+(?:speaking|talking)\b"
        r"|\bbe\s+quiet\b",
        low,
    ):
        return {"action": "apply", "key": "voice_muted", "value": True}

    # Voice gender (Calm Male / Warm Female) — never hijack questions like "what voice is this?"
    if not re.search(r"\b(?:what|which)\s+voice\b", low):
        if re.search(
            r"\b(?:use|switch\s+to|change\s+to|pick|select|set)\s+(?:the\s+)?(?:warm\s+)?female\s+voice\b"
            r"|^(?:warm\s+)?female\s+voice$",
            low,
        ):
            return {"action": "apply", "key": "voice_gender", "value": "female"}
        if re.search(
            r"\b(?:use|switch\s+to|change\s+to|pick|select|set)\s+(?:the\s+)?(?:calm\s+)?male\s+voice\b"
            r"|^(?:calm\s+)?male\s+voice$",
            low,
        ):
            return {"action": "apply", "key": "voice_gender", "value": "male"}

    # Voice speed
    if re.search(r"\bspeak\s+slower\b|\bslower\s+voice\b|\bvoice\s+(?:speed\s+)?slower\b|\btalk\s+slower\b", low):
        return {"action": "apply", "key": "voice_speed", "value": "slower"}
    if re.search(r"\bspeak\s+faster\b|\bfaster\s+voice\b|\bvoice\s+(?:speed\s+)?faster\b|\btalk\s+faster\b", low):
        return {"action": "apply", "key": "voice_speed", "value": "faster"}
    if re.search(r"\b(?:normal|default|reset)\s+voice\s+speed\b|\bvoice\s+speed\s+(?:normal|default)\b|\b(?:speak|talk)\s+normally\b", low):
        return {"action": "apply", "key": "voice_speed", "value": "normal"}

    # Interface mode
    if re.search(r"\b(?:switch|set|use|change|go)(?:\s+to)?\s+(?:the\s+)?talk\s+mode\b|\binterface\s+mode\s+talk\b", low):
        return {"action": "apply", "key": "interface_mode", "value": "talk"}
    if re.search(r"\b(?:switch|set|use|change|go)(?:\s+to)?\s+(?:the\s+)?hybrid\s+mode\b|\binterface\s+mode\s+hybrid\b", low):
        return {"action": "apply", "key": "interface_mode", "value": "hybrid"}
    if re.search(r"\b(?:switch|set|use|change|go)(?:\s+to)?\s+(?:the\s+)?manual\s+mode\b|\binterface\s+mode\s+manual\b", low):
        return {"action": "apply", "key": "interface_mode", "value": "manual"}

    # Power profile
    if re.search(r"\b(?:eco|battery\s+saver|save\s+battery)\s+(?:power\s+)?(?:mode|profile)\b|\bpower\s+profile\s+eco\b", low):
        return {"action": "apply", "key": "power_profile", "value": "eco"}
    if re.search(r"\bbalanced\s+(?:power\s+)?(?:mode|profile)\b|\bpower\s+profile\s+balanced\b", low):
        return {"action": "apply", "key": "power_profile", "value": "balanced"}
    if re.search(r"\bfull\s+(?:power\s+)?(?:mode|profile)\b|\bpower\s+profile\s+full\b|\bmax\s+power\s+mode\b", low):
        return {"action": "apply", "key": "power_profile", "value": "full"}

    return None


TEXT_SIZE_TO_SCALE: dict[str, float] = {
    "normal": 1.0,
    "large": 1.25,
    "extra_large": 1.5,
}

VOICE_SPEED_TO_MULTIPLIER: dict[str, float] = {
    "slower": 0.85,
    "normal": 1.0,
    "faster": 1.2,
}


def scale_to_text_size(scale: float) -> str:
    val = float(scale or 1.0)
    if val >= 1.4:
        return "extra_large"
    if val >= 1.15:
        return "large"
    return "normal"


def _sync_unified_stores(changes: dict[str, Any], base_dir: Path | str | None) -> None:
    """Keep config.json (Quick Settings, VoiceSettings) and accessibility.json unified."""
    root = _resolve_root(base_dir)
    cfg_needs_sync = any(k in changes for k in ("text_size", "quiet_mode", "voice_muted", "voice_speed", "voice_gender"))
    if cfg_needs_sync:
        cfg_path = root / "config.json"
        cfg: dict[str, Any] = {}
        if cfg_path.is_file():
            try:
                loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg = loaded
            except (OSError, ValueError, TypeError):
                cfg = {}
        if "text_size" in changes or "quiet_mode" in changes:
            qs = dict(cfg.get("quick_settings") or {}) if isinstance(cfg.get("quick_settings"), dict) else {}
            if "text_size" in changes:
                qs["display_scale"] = TEXT_SIZE_TO_SCALE.get(str(changes["text_size"]), 1.0)
            if "quiet_mode" in changes:
                qs["dnd_enabled"] = bool(changes["quiet_mode"])
            cfg["quick_settings"] = qs
        if "voice_muted" in changes or "voice_speed" in changes or "voice_gender" in changes:
            vc = dict(cfg.get("voice") or {}) if isinstance(cfg.get("voice"), dict) else {}
            if "voice_muted" in changes:
                vc["enabled"] = not bool(changes["voice_muted"])
            if "voice_speed" in changes:
                vc["speed"] = VOICE_SPEED_TO_MULTIPLIER.get(str(changes["voice_speed"]), 1.0)
            if "voice_gender" in changes:
                vc["gender"] = str(changes["voice_gender"])
            cfg["voice"] = vc
        root.mkdir(parents=True, exist_ok=True)
        write_atomic_json(cfg_path, cfg)

    if "text_size" in changes or "high_contrast" in changes:
        try:
            from sios.accessibility.settings import load_settings as _load_acc, save_settings as _save_acc

            acc = _load_acc(base_dir=root)
            if "text_size" in changes:
                acc["large_text"] = str(changes["text_size"]) != "normal"
            if "high_contrast" in changes:
                acc["high_contrast"] = bool(changes["high_contrast"])
            _save_acc(acc, base_dir=root)
        except Exception:
            pass


def _persist_change(
    changes: dict[str, Any],
    base_dir: Path | str | None,
    *,
    source: str,
) -> None:
    local_keys = {k: v for k, v in changes.items() if k in LOCAL_DEFAULTS}
    if local_keys:
        local = _read_local_settings(base_dir)
        local.update(local_keys)
        local["updated_at"] = datetime.now(timezone.utc).isoformat()
        local["source"] = source
        _write_private_json(_settings_path(base_dir), local)
        _sync_unified_stores(local_keys, base_dir)
    if "interface_mode" in changes:
        set_interface_mode(str(changes["interface_mode"]), base_dir=base_dir, source=source)
    if "power_profile" in changes:
        set_tuning_profile(str(changes["power_profile"]), base_dir=base_dir, source=source)


def sync_from_external(
    key: str,
    value: Any,
    *,
    base_dir: Path | str | None = None,
    source: str = "ui",
) -> dict[str, Any]:
    """Update human_settings.json when Quick Settings / Settings drawer changes a unified value."""
    norm_key, norm_val = validate_setting(key, value)
    with HOME_LOCK:
        if norm_key in LOCAL_DEFAULTS:
            local = _read_local_settings(base_dir)
            if local.get(norm_key) != norm_val:
                local[norm_key] = norm_val
                local["updated_at"] = datetime.now(timezone.utc).isoformat()
                local["source"] = source
                _write_private_json(_settings_path(base_dir), local)
                _sync_unified_stores({norm_key: norm_val}, base_dir)
        return _snapshot_all(base_dir)


def apply_human_setting(
    key: str | None = None,
    value: Any = None,
    *,
    request: str | None = None,
    base_dir: Path | str | None = None,
    source: str = "user",
) -> dict[str, Any]:
    """Apply a human setting by key/value or plain-English request, recording undo history."""
    with HOME_LOCK:
        current = _snapshot_all(base_dir)

    if request is not None and (key is None or str(key).strip() == ""):
        parsed = parse_human_setting_request(request, current=current)
        if not parsed:
            return {
                "ok": False,
                "error": (
                    "I didn't recognize a setting in that request. Try things like "
                    "'make text bigger', 'high contrast on', 'make screen warmer', "
                    "'turn on quiet mode', 'speak slower', 'mute voice', "
                    "'switch to hybrid mode', or 'eco power mode'."
                ),
                "settings": current,
            }
        action = parsed.get("action")
        if action == "undo":
            return undo_last_setting(base_dir=base_dir)
        if action == "reset_display":
            return reset_display_defaults(base_dir=base_dir, source=source)
        key = str(parsed["key"])
        value = parsed["value"]

    norm_key, norm_val = validate_setting(str(key or ""), value)
    now = datetime.now(timezone.utc).isoformat()

    with HOME_LOCK:
        before = _snapshot_all(base_dir)
        prev_val = before[norm_key]
        changed = prev_val != norm_val
        if changed:
            history = _read_history(base_dir)
            history.append(
                {
                    "timestamp": now,
                    "source": source,
                    "label": f"{SETTING_DISPLAY_NAMES.get(norm_key, norm_key)}: {_format_value_human(norm_key, prev_val)} -> {_format_value_human(norm_key, norm_val)}",
                    "changes": {norm_key: {"before": prev_val, "after": norm_val}},
                }
            )
            _persist_change({norm_key: norm_val}, base_dir, source=source)
            _write_private_json(_history_path(base_dir), history[-MAX_UNDO_HISTORY:])
        after = _snapshot_all(base_dir)
        history_after = _read_history(base_dir)

    msg = _describe_change(norm_key, norm_val)
    if not changed:
        msg = f"{msg[:-1]} (already set)."
    return {
        "ok": True,
        "changed": changed,
        "key": norm_key,
        "previous_value": prev_val,
        "value": norm_val,
        "message": msg,
        "settings": after,
        "can_undo": bool(history_after),
        "undo_count": len(history_after),
        "last_undo_label": str(history_after[-1].get("label") or "") if history_after else "",
    }


def reset_display_defaults(
    base_dir: Path | str | None = None,
    *,
    source: str = "user",
) -> dict[str, Any]:
    """Reset display comfort settings (text_size, high_contrast, warm_screen) as one undoable step."""
    defaults = {"text_size": "normal", "high_contrast": False, "warm_screen": False}
    now = datetime.now(timezone.utc).isoformat()

    with HOME_LOCK:
        before = _snapshot_all(base_dir)
        diff = {k: {"before": before[k], "after": v} for k, v in defaults.items() if before[k] != v}
        changed = bool(diff)
        if changed:
            history = _read_history(base_dir)
            history.append(
                {
                    "timestamp": now,
                    "source": source,
                    "label": "Reset display defaults",
                    "changes": diff,
                }
            )
            _persist_change(defaults, base_dir, source=source)
            _write_private_json(_history_path(base_dir), history[-MAX_UNDO_HISTORY:])
        after = _snapshot_all(base_dir)
        history_after = _read_history(base_dir)

    msg = (
        "Display settings are back to normal (normal text, high contrast off, warm screen off)."
        if changed
        else "Display settings are already at their defaults."
    )
    return {
        "ok": True,
        "changed": changed,
        "message": msg,
        "settings": after,
        "can_undo": bool(history_after),
        "undo_count": len(history_after),
        "last_undo_label": str(history_after[-1].get("label") or "") if history_after else "",
    }


def undo_last_setting(base_dir: Path | str | None = None) -> dict[str, Any]:
    """Revert the most recent human setting change atomically."""
    with HOME_LOCK:
        history = _read_history(base_dir)
        if not history:
            current = _snapshot_all(base_dir)
            return {
                "ok": False,
                "undone": False,
                "error": "Nothing to undo yet.",
                "message": "Nothing to undo yet.",
                "settings": current,
                "can_undo": False,
                "undo_count": 0,
                "last_undo_label": "",
            }
        entry = history.pop()
        raw_changes = entry.get("changes") if isinstance(entry.get("changes"), dict) else {}
        restore_map: dict[str, Any] = {}
        reverted_parts: list[str] = []
        for k, pair in raw_changes.items():
            if k in ALL_SETTING_KEYS and isinstance(pair, dict) and "before" in pair:
                norm_k, norm_v = validate_setting(k, pair["before"])
                restore_map[norm_k] = norm_v
                reverted_parts.append(
                    f"{SETTING_DISPLAY_NAMES.get(norm_k, norm_k)} back to {_format_value_human(norm_k, norm_v)}"
                )
        if restore_map:
            _persist_change(restore_map, base_dir, source="undo")
        _write_private_json(_history_path(base_dir), history[-MAX_UNDO_HISTORY:])
        after = _snapshot_all(base_dir)

    summary = ", ".join(reverted_parts) if reverted_parts else "previous setting"
    return {
        "ok": True,
        "undone": True,
        "reverted": restore_map,
        "undone_label": str(entry.get("label") or ""),
        "message": f"Undid last change: {summary}.",
        "settings": after,
        "can_undo": bool(history),
        "undo_count": len(history),
        "last_undo_label": str(history[-1].get("label") or "") if history else "",
    }
