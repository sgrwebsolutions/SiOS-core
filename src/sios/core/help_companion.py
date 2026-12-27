"""Manual-Mode "Need Help?" Companion (ADR 0104).

Tracks 100%-local, privacy-safe friction signals in SIOS_HOME/companion_signals.json
(bounded ring buffer, sanitized topics, zero secrets, zero file contents).
When friction crosses a simple deterministic threshold (>= 2 related signals
within 10 minutes, or an explicit user_stuck signal), surfaces a gentle
two-step offer:
  Step 1: "Do you want some help?"
  Step 2: "It looks like you were trying to <inferred goal> — is that what you wanted to do?"

Respects user autonomy: mute/unmute, dismiss, clear, and safe engine handoff.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.atomic import write_atomic_json
from sios.core.troubleshooter import FixConfirmTokenStore, default_fix_token_store
from sios.paths import sios_home

ALLOWED_SIGNAL_TYPES = frozenset({
    "open_failed",
    "command_error",
    "repeated_search",
    "mode_thrash",
    "user_stuck",
})

MAX_SIGNALS = 40
WINDOW_SECONDS = 600.0  # 10 minutes

_SECRET_RE = re.compile(
    r"(?:password|passwd|secret|token|api[_-]?key|bearer|ghp_[A-Za-z0-9]+|sk-[A-Za-z0-9]+|\.ssh|\.env)",
    re.IGNORECASE,
)


def _now_ts() -> float:
    return time.time()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _signals_path(base_dir: Path | str | None = None) -> Path:
    root = Path(base_dir) if base_dir is not None else sios_home()
    return root / "companion_signals.json"


def sanitize_topic(raw: str) -> str:
    """Keep only a short, privacy-safe topic label (no secrets, no file contents)."""
    text = re.sub(r"\s+", " ", str(raw or "").strip())
    if not text:
        return ""
    if _SECRET_RE.search(text):
        return "[redacted]"
    # Strip full absolute paths down to basename only
    if "/" in text or "\\" in text:
        parts = [p for p in re.split(r"[/\\]+", text) if p]
        text = parts[-1] if parts else ""
    text = re.sub(r"[^A-Za-z0-9 ._()\-]", "", text).strip()
    return text[:80]


def _default_state() -> dict[str, Any]:
    return {
        "enabled": True,
        "signals": [],
        "dismissed_offer_ids": [],
        "resolutions": [],
        "updated_at": _now_iso(),
    }


def _load_state(base_dir: Path | str | None = None) -> dict[str, Any]:
    path = _signals_path(base_dir)
    if not path.is_file():
        return _default_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return _default_state()
        return {
            "enabled": bool(data.get("enabled", True)),
            "signals": list(data.get("signals") or [])[-MAX_SIGNALS:],
            "dismissed_offer_ids": list(data.get("dismissed_offer_ids") or [])[-40:],
            "resolutions": list(data.get("resolutions") or [])[-20:],
            "updated_at": str(data.get("updated_at") or _now_iso()),
        }
    except (OSError, ValueError):
        return _default_state()


def _save_state(state: dict[str, Any], base_dir: Path | str | None = None) -> None:
    path = _signals_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    state["signals"] = list(state.get("signals") or [])[-MAX_SIGNALS:]
    state["dismissed_offer_ids"] = list(state.get("dismissed_offer_ids") or [])[-40:]
    state["resolutions"] = list(state.get("resolutions") or [])[-20:]
    state["updated_at"] = _now_iso()
    write_atomic_json(path, state, keep_backup=True, mode=0o600)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _infer_offer_details(event_type: str, topic: str) -> dict[str, Any]:
    clean_topic = sanitize_topic(topic)
    low = clean_topic.lower()

    if event_type == "open_failed":
        goal = f"open {clean_topic}" if clean_topic else "open a file or app that wouldn't launch"
        return {
            "inferred_goal": goal,
            "engine": "compat_runner",
            "suggested_action": {
                "action_id": "check_compat",
                "label": "Check How To Open It",
                "plain_description": f"Inspect compatibility and safe ways to open {clean_topic or 'that file'} without installing anything.",
                "params": {"target": clean_topic or "unknown-file"},
                "reversible": True,
            },
        }

    if event_type == "command_error":
        if any(k in low for k in ("disk", "space", "full", "storage")):
            return {
                "inferred_goal": "free up disk space",
                "engine": "storage_cleaner",
                "suggested_action": {
                    "action_id": "scan_storage",
                    "label": "Scan Safe Cleanup Options",
                    "plain_description": "Scan safe caches and large files without deleting anything yet.",
                    "params": {},
                    "reversible": True,
                },
            }
        goal = f"fix an error with {clean_topic}" if clean_topic else "fix a command or app error"
        return {
            "inferred_goal": goal,
            "engine": "troubleshooter",
            "suggested_action": {
                "action_id": "diagnose",
                "label": "Run Quick Troubleshooter",
                "plain_description": "Run read-only local checks and suggest safe, reversible fixes.",
                "params": {"query": clean_topic or "check what is wrong"},
                "reversible": True,
            },
        }

    if event_type == "repeated_search":
        goal = f"find {clean_topic}" if clean_topic else "find what you were looking for"
        return {
            "inferred_goal": goal,
            "engine": "task_planner",
            "suggested_action": {
                "action_id": "plan_goal",
                "label": "Create a Guided Plan",
                "plain_description": "Build a safe dry-run plan to help you finish that task.",
                "params": {"goal": f"organize my downloads" if not clean_topic else f"open {clean_topic}"},
                "reversible": True,
            },
        }

    if event_type == "mode_thrash":
        return {
            "inferred_goal": "switch comfortably between Talk, Hybrid, and Manual mode",
            "engine": "troubleshooter",
            "suggested_action": {
                "action_id": "diagnose",
                "label": "Run Quick Health Check",
                "plain_description": "Check your system health and show one-click fixes in plain English.",
                "params": {"query": "check what is wrong"},
                "reversible": True,
            },
        }

    # Explicit user_stuck
    if any(k in low for k in ("disk", "space", "storage", "full")):
        return {
            "inferred_goal": "free up disk space",
            "engine": "storage_cleaner",
            "suggested_action": {
                "action_id": "scan_storage",
                "label": "Scan Storage Safely",
                "plain_description": "Scan safe caches and Downloads without removing anything yet.",
                "params": {},
                "reversible": True,
            },
        }
    goal = f"sort out {clean_topic}" if clean_topic else "figure out what went wrong on your PC"
    return {
        "inferred_goal": goal,
        "engine": "troubleshooter",
        "suggested_action": {
            "action_id": "diagnose",
            "label": "Run Fix-It Troubleshooter",
            "plain_description": "Run a read-only local check and suggest safe, reversible fixes.",
            "params": {"query": clean_topic or "check what is wrong"},
            "reversible": True,
        },
    }


def _evaluate_offer(
    state: dict[str, Any],
    *,
    now: float | None = None,
    token_store: FixConfirmTokenStore | None = None,
) -> dict[str, Any] | None:
    if not state.get("enabled", True):
        return None
    ts_now = _now_ts() if now is None else float(now)
    cutoff = ts_now - WINDOW_SECONDS
    recent = [
        s for s in (state.get("signals") or [])
        if isinstance(s, dict) and float(s.get("ts") or 0.0) >= cutoff
    ]
    if not recent:
        return None

    dismissed = set(str(x) for x in (state.get("dismissed_offer_ids") or []))

    # 1) Explicit user_stuck signal triggers immediately
    for sig in reversed(recent):
        if sig.get("event_type") == "user_stuck":
            oid = f"offer-stuck-{sig.get('id', 'latest')}"
            if oid in dismissed:
                continue
            details = _infer_offer_details("user_stuck", str(sig.get("topic") or ""))
            return _build_offer_dict(oid, "user_stuck", details, [sig], token_store=token_store)

    # 2) >= 2 related friction events of the same type within 10 minutes
    by_type: dict[str, list[dict[str, Any]]] = {}
    for sig in recent:
        et = str(sig.get("event_type") or "")
        if et in ALLOWED_SIGNAL_TYPES:
            by_type.setdefault(et, []).append(sig)

    best_type: str | None = None
    best_sigs: list[dict[str, Any]] = []
    for et, sigs in by_type.items():
        if len(sigs) >= 2:
            if not best_sigs or float(sigs[-1].get("ts") or 0) > float(best_sigs[-1].get("ts") or 0):
                best_type = et
                best_sigs = sigs

    if best_type is None:
        return None

    latest_sig = best_sigs[-1]
    oid = f"offer-{best_type}-{latest_sig.get('id', 'latest')}"
    if oid in dismissed:
        return None

    details = _infer_offer_details(best_type, str(latest_sig.get("topic") or ""))
    return _build_offer_dict(oid, best_type, details, best_sigs[-3:], token_store=token_store)


def _build_offer_dict(
    offer_id: str,
    trigger_type: str,
    details: dict[str, Any],
    signals: list[dict[str, Any]],
    *,
    token_store: FixConfirmTokenStore | None = None,
) -> dict[str, Any]:
    inferred_goal = details["inferred_goal"]
    offer: dict[str, Any] = {
        "offer_id": offer_id,
        "trigger_type": trigger_type,
        "step1_prompt": "Do you want some help?",
        "inferred_goal": inferred_goal,
        "step2_confirm": (
            f"It looks like you were trying to {inferred_goal} — is that what you wanted to do?"
        ),
        "engine": details["engine"],
        "suggested_action": details["suggested_action"],
        "signal_count": len(signals),
    }
    if token_store is not None:
        offer["confirm_token"] = token_store.issue("companion_accept", {"offer_id": offer_id})
    return offer


def check_offer(
    base_dir: Path | str | None = None,
    *,
    token_store: FixConfirmTokenStore | None = None,
) -> dict[str, Any]:
    """Return companion enabled state and any active gentle offer."""
    state = _load_state(base_dir)
    store = token_store if token_store is not None else default_fix_token_store()
    offer = _evaluate_offer(state, token_store=store)
    return {
        "ok": True,
        "enabled": bool(state.get("enabled", True)),
        "signal_count": len(state.get("signals") or []),
        "has_offer": offer is not None,
        "offer": offer,
    }


def record_signal(
    event_type: str,
    topic: str = "",
    *,
    base_dir: Path | str | None = None,
    token_store: FixConfirmTokenStore | None = None,
) -> dict[str, Any]:
    """Record one privacy-safe local friction signal and return any newly triggered offer."""
    clean_type = str(event_type or "").strip().lower()
    if clean_type not in ALLOWED_SIGNAL_TYPES:
        return {
            "ok": False,
            "error": f"Unknown signal type '{clean_type}'. Allowed: {sorted(ALLOWED_SIGNAL_TYPES)}.",
        }
    state = _load_state(base_dir)
    sig = {
        "id": secrets.token_hex(4),
        "event_type": clean_type,
        "topic": sanitize_topic(topic),
        "ts": _now_ts(),
        "at": _now_iso(),
    }
    state.setdefault("signals", []).append(sig)
    _save_state(state, base_dir)
    store = token_store if token_store is not None else default_fix_token_store()
    offer = _evaluate_offer(state, token_store=store)
    return {
        "ok": True,
        "recorded": sig,
        "enabled": bool(state.get("enabled", True)),
        "signal_count": len(state.get("signals") or []),
        "has_offer": offer is not None,
        "offer": offer,
    }


def dismiss_offer(
    offer_id: str,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Dismiss an active help offer so it does not keep nudging the user."""
    clean_id = str(offer_id or "").strip()
    if not clean_id:
        return {"ok": False, "error": "offer_id is required."}
    state = _load_state(base_dir)
    dismissed = list(state.get("dismissed_offer_ids") or [])
    if clean_id not in dismissed:
        dismissed.append(clean_id)
    state["dismissed_offer_ids"] = dismissed
    _save_state(state, base_dir)
    return {"ok": True, "dismissed": clean_id, "has_offer": False}


def accept_offer(
    offer_id: str,
    *,
    confirm_token: str = "",
    base_dir: Path | str | None = None,
    home_dir: Path | None = None,
    token_store: FixConfirmTokenStore | None = None,
) -> dict[str, Any]:
    """Accept an active offer (with confirm_token) and hand off to the matching safe SiOS engine."""
    clean_id = str(offer_id or "").strip()
    if not clean_id:
        return {"ok": False, "error": "offer_id is required."}

    store = token_store if token_store is not None else default_fix_token_store()
    if not store.consume(confirm_token, "companion_accept", {"offer_id": clean_id}):
        return {
            "ok": False,
            "requires_confirmation": True,
            "offer_id": clean_id,
            "error": "A valid single-use confirm_token is required to accept this help offer.",
        }

    state = _load_state(base_dir)
    offer = _evaluate_offer(state, token_store=None)
    if offer is None or offer.get("offer_id") != clean_id:
        return {"ok": False, "error": "Help offer is no longer active or was already dismissed."}

    resolved_base = Path(base_dir) if base_dir is not None else sios_home()
    resolved_home = Path(home_dir).resolve() if home_dir is not None else Path.home().resolve()
    engine = str(offer.get("engine") or "troubleshooter")
    action = offer.get("suggested_action") or {}
    params = action.get("params") if isinstance(action.get("params"), dict) else {}

    handoff: dict[str, Any]
    if engine == "compat_runner":
        from sios.core.compat_runner import resolve_compat

        compat_raw = resolve_compat(
            str(params.get("target") or "unknown-file"),
            base_dir=resolved_base,
            home_dir=resolved_home,
        )
        handoff = compat_raw.to_dict() if hasattr(compat_raw, "to_dict") else dict(compat_raw)
    elif engine == "storage_cleaner":
        from sios.core.storage_cleaner import scan_storage

        handoff = scan_storage(base_dir=resolved_base, home_dir=resolved_home)
    elif engine == "task_planner":
        from sios.core.task_planner import build_task_plan

        plan = build_task_plan(
            str(params.get("goal") or "organize my downloads"),
            base_dir=resolved_base,
            home_dir=resolved_home,
        )
        handoff = plan.to_dict()
    else:
        from sios.core.troubleshooter import diagnose

        handoff = diagnose(
            str(params.get("query") or ""),
            base_dir=resolved_base,
            home_dir=resolved_home,
            token_store=store,
        )

    # Mark offer resolved so it doesn't repeat
    dismissed = list(state.get("dismissed_offer_ids") or [])
    if clean_id not in dismissed:
        dismissed.append(clean_id)
    state["dismissed_offer_ids"] = dismissed
    state.setdefault("resolutions", []).append({
        "offer_id": clean_id,
        "engine": engine,
        "inferred_goal": offer.get("inferred_goal", ""),
        "resolved_at": _now_iso(),
    })
    _save_state(state, base_dir)

    return {
        "ok": True,
        "offer_id": clean_id,
        "engine": engine,
        "inferred_goal": offer.get("inferred_goal", ""),
        "handoff": handoff,
    }


def set_enabled(
    enabled: bool,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Pause or resume the Manual-Mode Help Companion."""
    state = _load_state(base_dir)
    state["enabled"] = bool(enabled)
    _save_state(state, base_dir)
    return {"ok": True, "enabled": state["enabled"]}


def clear_signals(*, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Clear all recorded local friction signals and dismissed offers."""
    state = _load_state(base_dir)
    state["signals"] = []
    state["dismissed_offer_ids"] = []
    _save_state(state, base_dir)
    return {"ok": True, "enabled": state["enabled"], "signal_count": 0}
