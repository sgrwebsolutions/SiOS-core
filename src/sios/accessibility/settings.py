"""Accessibility settings for the Breath evolved UI (ADR 0062)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

DEFAULTS = {
    "large_text": False,
    "high_contrast": False,
    "reduced_motion": False,
    "dyslexia_font": False,
    "captions": True,
    "keyboard_only": False,
    "switch_access": False,
    "endpoint_ms": 450,
    "slow_speech": False,
}

DYSLEXIA_FONT = "Atkinson Hyperlegible"


def settings_path(base_dir: Path | None = None) -> Path:
    root = Path(base_dir) if base_dir is not None else Path(os.environ.get("SIOS_HOME") or (Path.home() / ".sios"))
    root.mkdir(parents=True, exist_ok=True)
    return root / "accessibility.json"


def load_settings(base_dir: Path | None = None) -> dict[str, Any]:
    path = settings_path(base_dir)
    data = dict(DEFAULTS)
    if path.is_file():
        try:
            data.update(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            pass
    return data


def save_settings(data: dict[str, Any], base_dir: Path | None = None) -> dict[str, Any]:
    merged = dict(DEFAULTS)
    merged.update(data)
    settings_path(base_dir).write_text(json.dumps(merged, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return merged


def endpoint_window_ms(base_dir: Path | None = None) -> int:
    data = load_settings(base_dir)
    if data.get("slow_speech"):
        return max(int(data.get("endpoint_ms") or 450), 1500)
    return int(data.get("endpoint_ms") or 450)


def css_for(settings: dict[str, Any] | None = None) -> str:
    settings = settings or load_settings()
    rules = []
    if settings.get("large_text"):
        rules.append("window, label, button { font-size: 20px; }")
    if settings.get("high_contrast"):
        rules.append(
            "window { background: #000000; color: #ffffff; }"
            "button { background: #000000; color: #ffffff; border: 2px solid #ffffff; }"
            "label { color: #ffffff; }"
        )
    if settings.get("dyslexia_font"):
        rules.append(f"window, label, button {{ font-family: '{DYSLEXIA_FONT}'; }}")
    if settings.get("reduced_motion"):
        rules.append("* { transition: none; animation: none; }")
    return "\n".join(rules)


def caption_for_reply(reply: str, base_dir: Path | None = None) -> str | None:
    if not load_settings(base_dir).get("captions", True):
        return None
    return reply


def apply_to_window(window: Any, base_dir: Path | None = None) -> dict[str, Any]:
    settings = load_settings(base_dir)
    if settings.get("large_text"):
        window.add_css_class("sios-large-text")
    if settings.get("high_contrast"):
        window.add_css_class("sios-high-contrast")
    if settings.get("reduced_motion"):
        window.add_css_class("sios-reduced-motion")
    if settings.get("dyslexia_font"):
        window.add_css_class("sios-dyslexia-font")
    css = css_for(settings)
    if css:
        try:
            import gi

            gi.require_version("Gtk", "4.0")
            from gi.repository import Gdk, Gtk

            provider = Gtk.CssProvider()
            provider.load_from_data(css.encode("utf-8"))
            display = Gdk.Display.get_default()
            if display is not None:
                Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        except Exception:
            pass
    return settings
