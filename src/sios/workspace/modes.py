"""Named Workspace Snapshots & Focus / Gaming Modes (ADR 0072).

Integrates cleanly with SiOS Resume ("Pick up where I left off") SessionStore
and uses atomic 0600 JSON persistence so modes always restore cleanly on exit/expiry.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.atomic import read_json_with_recovery, write_atomic_json
from sios.paths import sios_home
from sios.resume.models import BrowserTab, DocumentEntry, WindowEntry
from sios.resume.store import SessionStore


def _slug(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", (name or "").strip().lower()).strip("-")
    return s or "workspace"


class WorkspaceStore:
    """Save and restore named user workspaces, linked to SiOS Resume SessionStore."""

    def __init__(self, *, base_dir: Path | None = None) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else sios_home()
        self.path = self.base_dir / "workspace" / "workspaces.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.resume_store = SessionStore(self.base_dir / "resume")

    def _load(self) -> dict[str, Any]:
        data, _ = read_json_with_recovery(self.path, default={"active": "", "workspaces": {}})
        return data if isinstance(data, dict) else {"active": "", "workspaces": {}}

    def _save(self, data: dict[str, Any]) -> None:
        write_atomic_json(self.path, data, mode=0o600, keep_backup=True)

    def save_workspace(
        self,
        name: str,
        *,
        apps: list[str] | None = None,
        active_folder: str = "",
        tabs: list[dict[str, str]] | None = None,
        documents: list[str] | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        data = self._load()
        key = _slug(name)
        app_list = list(apps or [])
        tab_list = list(tabs or [])
        doc_list = list(documents or [])

        # Link cleanly with SiOS Resume ("Pick up where I left off")
        snap = self.resume_store.record_snapshot(
            windows=[WindowEntry(app_id=a, title=f"{name} - {a}") for a in app_list],
            browser_tabs=[BrowserTab(url=t.get("url", ""), title=t.get("title", "")) for t in tab_list],
            documents=[DocumentEntry(path=d) for d in doc_list],
        )

        entry = {
            "id": key,
            "name": name.strip() or key,
            "apps": app_list,
            "active_folder": active_folder,
            "tabs": tab_list,
            "documents": doc_list,
            "notes": notes,
            "resume_snapshot_id": (getattr(snap, "session_id", "") or getattr(snap, "snapshot_id", "") or getattr(snap, "id", "") or getattr(snap, "timestamp", "") or str(getattr(snap, "ts", ""))) if snap is not None else "",
            "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        data.setdefault("workspaces", {})[key] = entry
        data["active"] = key
        self._save(data)
        return {"ok": True, "workspace": entry}

    def restore_workspace(self, name: str) -> dict[str, Any]:
        data = self._load()
        key = _slug(name)
        ws = (data.get("workspaces") or {}).get(key)
        if ws is None:
            # Fuzzy case-insensitive match by display name
            low = (name or "").strip().lower()
            for k, v in (data.get("workspaces") or {}).items():
                if low in str(v.get("name", "")).lower() or low == k:
                    key, ws = k, v
                    break
        if ws is None:
            return {"ok": False, "reason": "workspace_not_found", "name": name}
        data["active"] = key
        self._save(data)
        return {"ok": True, "workspace": ws}

    def list_workspaces(self) -> list[dict[str, Any]]:
        data = self._load()
        return list((data.get("workspaces") or {}).values())

    def delete_workspace(self, name: str) -> dict[str, Any]:
        data = self._load()
        key = _slug(name)
        removed = (data.get("workspaces") or {}).pop(key, None)
        if removed is None:
            return {"ok": False, "reason": "workspace_not_found"}
        if data.get("active") == key:
            data["active"] = ""
        self._save(data)
        return {"ok": True, "deleted": key}


DEFAULT_FLAGS: dict[str, bool] = {
    "dnd_enabled": False,
    "model_downloads_paused": False,
    "ants_gossip_paused": False,
    "borrow_power_lending_paused": False,
    "struggle_helper_suppressed": False,
}


class ModeController:
    """Focus Mode & Gaming Mode controller with clean state restore on exit or expiry."""

    def __init__(self, *, base_dir: Path | None = None) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else sios_home()
        self.path = self.base_dir / "workspace" / "mode_state.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self) -> dict[str, Any]:
        data, _ = read_json_with_recovery(
            self.path,
            default={
                "active_mode": "normal",
                "started_at": 0.0,
                "expires_at": 0.0,
                "flags": dict(DEFAULT_FLAGS),
                "previous_flags": None,
            },
        )
        return data if isinstance(data, dict) else {"active_mode": "normal", "started_at": 0.0, "expires_at": 0.0, "flags": dict(DEFAULT_FLAGS), "previous_flags": None}

    def _save(self, state: dict[str, Any]) -> None:
        write_atomic_json(self.path, state, mode=0o600, keep_backup=True)

    def activate_mode(
        self,
        mode: str,
        *,
        duration_minutes: int | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        m = (mode or "").strip().lower()
        if m not in ("focus", "gaming"):
            return {"ok": False, "reason": "unsupported_mode"}
        ts_now = time.time() if now is None else float(now)
        state = self._load()
        # Preserve original pre-mode flags if not already in a special mode
        if state.get("previous_flags") is None:
            state["previous_flags"] = dict(state.get("flags") or DEFAULT_FLAGS)

        state["active_mode"] = m
        state["started_at"] = ts_now
        state["expires_at"] = (ts_now + float(duration_minutes) * 60.0) if duration_minutes else 0.0
        state["flags"] = {
            "dnd_enabled": True,
            "model_downloads_paused": True,
            "ants_gossip_paused": True,
            "borrow_power_lending_paused": True,
            "struggle_helper_suppressed": True,
        }
        self._save(state)
        return {"ok": True, "state": state}

    def deactivate_mode(self) -> dict[str, Any]:
        state = self._load()
        prev = state.get("previous_flags")
        state["active_mode"] = "normal"
        state["started_at"] = 0.0
        state["expires_at"] = 0.0
        state["flags"] = dict(prev) if isinstance(prev, dict) else dict(DEFAULT_FLAGS)
        state["previous_flags"] = None
        self._save(state)
        return {"ok": True, "restored": True, "state": state}

    def current_state(self, *, now: float | None = None) -> dict[str, Any]:
        ts_now = time.time() if now is None else float(now)
        state = self._load()
        exp = float(state.get("expires_at") or 0.0)
        if state.get("active_mode") != "normal" and exp > 0.0 and ts_now >= exp:
            return self.deactivate_mode()["state"]
        return state
