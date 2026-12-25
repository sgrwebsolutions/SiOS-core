"""On-demand game store installation, multi-store memory, and user sign-in handoff (ADR 0043).

Hard rule: NO game store (Steam, Heroic, Lutris) is ever preinstalled in SiOS.
Stores are installed strictly on demand via signed recipes only when the user
wants a game from that store. SiOS NEVER handles or stores store passwords.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sios.paths import ensure_home

# Store -> client recipe metadata (installed on demand ONLY!)
STORE_CLIENTS: dict[str, dict[str, str]] = {
    "steam": {
        "client": "steam",
        "label": "Steam",
        "package": "com.valvesoftware.Steam",
        "install_method": "flatpak_or_apt",
        "login_hint": "Steam will open its own login window — sign in directly there (SiOS never sees your password).",
    },
    "gog": {
        "client": "heroic",
        "label": "Heroic Games Launcher (GOG)",
        "package": "com.heroicgameslauncher.hgl",
        "install_method": "flatpak",
        "login_hint": "Heroic will open GOG sign-in — log in directly there (SiOS never sees your password).",
    },
    "epic": {
        "client": "heroic",
        "label": "Heroic Games Launcher (Epic)",
        "package": "com.heroicgameslauncher.hgl",
        "install_method": "flatpak",
        "login_hint": "Heroic will open Epic Games sign-in — log in directly there.",
    },
    "battlenet": {
        "client": "lutris",
        "label": "Lutris (Battle.net)",
        "package": "net.lutris.Lutris",
        "install_method": "flatpak_or_apt",
        "login_hint": "Lutris will launch Battle.net — sign in directly there.",
    },
    "ea": {
        "client": "lutris",
        "label": "Lutris (EA App)",
        "package": "net.lutris.Lutris",
        "install_method": "flatpak_or_apt",
        "login_hint": "Lutris will launch EA App — sign in directly there.",
    },
    "ubisoft": {
        "client": "lutris",
        "label": "Lutris (Ubisoft Connect)",
        "package": "net.lutris.Lutris",
        "install_method": "flatpak_or_apt",
        "login_hint": "Lutris will launch Ubisoft Connect — sign in directly there.",
    },
    "native_linux": {
        "client": "none",
        "label": "Native Linux",
        "package": "",
        "install_method": "apt",
        "login_hint": "",
    },
    "free_open_source": {
        "client": "none",
        "label": "Free & Open Source (Linux Native)",
        "package": "",
        "install_method": "apt",
        "login_hint": "",
    },
}

PREINSTALLED_STORES_DEFAULT: tuple[str, ...] = ()  # Hard rule: MUST stay empty!


def store_prefs_path(home: Path | None = None) -> Path:
    base = (home or ensure_home()) / "games"
    base.mkdir(parents=True, exist_ok=True)
    return base / "store_prefs.json"


def load_store_prefs(home: Path | None = None) -> dict[str, str]:
    p = store_prefs_path(home)
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def remember_store_choice(game_slug: str, store: str, *, home: Path | None = None) -> None:
    prefs = load_store_prefs(home)
    prefs[game_slug] = store
    store_prefs_path(home).write_text(json.dumps(prefs, indent=2) + "\n", encoding="utf-8")


def verify_no_stores_preinstalled(repo_root: Path) -> tuple[bool, list[str]]:
    """Audit installer & build scripts to guarantee no game store is preinstalled in SiOS."""
    hits: list[str] = []
    for folder in ("installer", "scripts"):
        d = repo_root / folder
        if not d.is_dir():
            continue
        for f in d.rglob("*"):
            if not f.is_file():
                continue
            try:
                txt = f.read_text(encoding="utf-8", errors="ignore").lower()
            except OSError:
                continue
            for bad in ("apt install steam", "apt-get install -y steam", "com.valvesoftware.steam", "com.heroicgameslauncher.hgl", "net.lutris.lutris"):
                if bad in txt:
                    hits.append(f"{f.relative_to(repo_root)}: {bad}")
    return len(hits) == 0, hits
