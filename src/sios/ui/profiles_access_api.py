"""Local user profiles (Guardian / Kid-Safe boundaries) and live accessibility API
for Breath Evolved (ADR 0091).

Endpoints:
- GET  /api/profiles/live          real profiles from the family store (zero fake profiles)
- POST /api/profiles/switch        PermissionBroker + WebConfirmationStore gated switch
- GET  /api/family                 backward-compatible read of the real active profile
- POST /api/family                 legacy label switch, now fail-closed (ADR 0092)
- GET  /api/accessibility/live     persisted accessibility settings
- POST /api/accessibility/settings strict validation + atomic persistence

Invariants:
- Blind confirmed=true switches without a valid single-use action+target
  approval_token are rejected with HTTP 403.
- Kid-safe / guest (restricted) active profiles can never switch into an
  owner/member profile, even with a valid approval token (no privilege escalation).
- PIN salts/hashes are never returned.
- Old-OS import status is reported as strictly optional, never mandatory.
- Accessibility defaults leave the Breath Evolved look unchanged.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from sios.core.atomic import read_json_with_recovery, write_atomic_json
from sios.family.profiles import FamilyStore
from sios.security.web_confirm import make_scoped_approval_broker

PROFILE_SWITCH_ACTION = "profile_switch"
RESTRICTED_ROLES = frozenset({"kid", "guest"})
PRIVILEGED_ROLES = frozenset({"owner", "member"})
_PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9 _.-]{1,64}$")

A11Y_DEFAULTS: dict[str, Any] = {
    "reduced_motion": False,
    "high_contrast": False,
    "text_scale": 1.0,
    "spoken_replies": False,
}
A11Y_BOOL_KEYS = ("reduced_motion", "high_contrast", "spoken_replies")
TEXT_SCALE_MIN = 0.9
TEXT_SCALE_MAX = 1.4


def _family(base_dir: Path) -> FamilyStore:
    return FamilyStore(Path(base_dir), create_unix_users=False)


def _profile_id(name: str) -> str:
    return name.strip().lower()


def _restrictions(role: str, screen_time: int | None) -> dict[str, Any]:
    restricted = role in RESTRICTED_ROLES
    kid = role == "kid"
    return {
        "restricted": restricted,
        "kid_safe": kid,
        "install_requires_guardian": kid,
        "purchase_requires_guardian": kid,
        "safe_browsing_dns": kid,
        "screen_time_minutes": screen_time,
        "can_switch_to_privileged": not restricted,
    }


def _old_os_import_status(base_dir: Path) -> dict[str, Any]:
    """Read-only, strictly optional old-OS import readiness (never mandatory)."""
    path = Path(base_dir) / "old_os_import_state.json"
    state = "pending"
    label = ""
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if isinstance(data, dict):
            state = str(data.get("state") or "pending")
            label = str(data.get("old_os_label") or "")
    return {
        "optional": True,
        "mandatory": False,
        "state": state,
        "old_os_label": label,
        "note": "Importing files from an old OS is optional and never required.",
    }


def get_profiles_live(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """GET /api/profiles/live — real local profiles only."""
    base = Path(base_dir)
    store = _family(base)
    active_raw = store.active() or {}
    active_name = str(active_raw.get("name") or "")
    profiles = []
    active: dict[str, Any] | None = None
    for p in sorted(store.list_profiles(), key=lambda x: x.name.lower()):
        item = {
            "profile_id": _profile_id(p.name),
            "name": p.name,
            "role": p.role,
            "unix_user": p.unix_user,
            "restrictions": _restrictions(p.role, p.screen_time_minutes),
            "pin_protected": bool(p.pin_hash),
            "active": bool(active_name) and p.name.lower() == active_name.lower(),
        }
        if item["active"]:
            active = item
        profiles.append(item)
    return 200, {
        "ok": True,
        "count": len(profiles),
        "profiles": profiles,
        "active": active,
        "active_profile_id": active["profile_id"] if active else "",
        "switch_requires_confirmation": True,
        "old_os_import": _old_os_import_status(base),
        "message": (
            f"{len(profiles)} local profile(s)." if profiles else "No local family profiles are set up on this PC yet."
        ),
    }


def _deny(error: str, reason: str) -> tuple[int, dict[str, Any]]:
    return 403, {"ok": False, "error": error, "reason": reason, "requires_confirm": True}


def _find_profile(store: FamilyStore, pid: str) -> Any:
    for p in store.list_profiles():
        if pid.lower() in (_profile_id(p.name), p.unix_user.lower()):
            return p
    return None


def switch_profile_gated(
    base_dir: Path,
    *,
    profile_id: Any,
    pin: Any = None,
    confirmed: bool = False,
    approval_token: str | None = None,
    confirmation_store: Any = None,
    permission_broker: Any = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/profiles/switch — fail-closed two-step confirmed profile switch."""
    tok = (approval_token or "").strip()
    if not tok:
        return _deny(
            "approval_token_required",
            "Blind confirmed=true calls are rejected. Complete interactive two-step "
            "confirmation to obtain a single-use approval_token for profile_switch.",
        )
    if not confirmed:
        return _deny("permission_denied", "Explicit confirmation (confirmed=true) is required for profile_switch.")
    if not isinstance(profile_id, str) or not profile_id.strip():
        return 400, {"ok": False, "error": "missing_profile_id"}
    pid = profile_id.strip()
    if not _PROFILE_ID_RE.match(pid):
        return 400, {"ok": False, "error": "invalid_profile_id"}
    if confirmation_store is None or not confirmation_store.consume_approval(tok, PROFILE_SWITCH_ACTION, pid):
        return _deny(
            "invalid_approval_token",
            "Approval token is invalid, expired, already used, or bound to a different action/target.",
        )
    base = Path(base_dir)
    broker = make_scoped_approval_broker(base, base_broker=permission_broker)
    decision = broker.authorize(PROFILE_SWITCH_ACTION, "confirm", {"profile_id": pid}, "switch profile " + pid)
    if not decision.allowed:
        return _deny("permission_denied", str(decision.reason))

    store = _family(base)
    target = _find_profile(store, pid)
    if target is None:
        return 404, {"ok": False, "error": "profile_not_found", "profile_id": pid}

    active_raw = store.active() or {}
    active_name = str(active_raw.get("name") or "")
    current = store.get(active_name) if active_name else None
    if (
        current is not None
        and current.role in RESTRICTED_ROLES
        and target.role in PRIVILEGED_ROLES
        and current.name.lower() != target.name.lower()
    ):
        return 403, {
            "ok": False,
            "error": "privilege_escalation_blocked",
            "reason": (
                f"The active {current.role} profile is restricted and cannot switch to the "
                f"{target.role} profile '{target.name}'. A guardian must sign in first."
            ),
            "active_profile_id": _profile_id(current.name),
            "requested_profile_id": _profile_id(target.name),
        }

    if target.pin_hash:
        pin_str = str(pin) if pin is not None else ""
        if not pin_str or not store.verify_pin(target.name, pin_str):
            return 403, {
                "ok": False,
                "error": "invalid_or_missing_pin",
                "reason": f"A valid PIN is required to switch to profile '{target.name}'.",
                "requires_pin": True,
                "requested_profile_id": _profile_id(target.name),
            }

    write_atomic_json(
        store.active_path,
        {"name": target.name, "unix_user": target.unix_user, "role": target.role},
        keep_backup=True,
        mode=0o600,
    )
    _, live = get_profiles_live(base)
    return 200, {
        "ok": True,
        "active_profile_id": _profile_id(target.name),
        "active": live.get("active"),
        "profiles": live.get("profiles"),
        "session_started": False,
        "message": f"Switched to {target.name} ({target.role}). Desktop sessions are not started from the web shell.",
    }


def _a11y_path(base_dir: Path) -> Path:
    return Path(base_dir) / "accessibility.json"


def _load_a11y(base_dir: Path) -> dict[str, Any]:
    data, _ = read_json_with_recovery(_a11y_path(base_dir), default={})
    return dict(data) if isinstance(data, dict) else {}


def _shell_settings(raw: dict[str, Any]) -> dict[str, Any]:
    out = dict(A11Y_DEFAULTS)
    for key in A11Y_BOOL_KEYS:
        if isinstance(raw.get(key), bool):
            out[key] = raw[key]
    scale = raw.get("text_scale")
    if isinstance(scale, (int, float)) and not isinstance(scale, bool) and math.isfinite(float(scale)):
        if TEXT_SCALE_MIN <= float(scale) <= TEXT_SCALE_MAX:
            out["text_scale"] = round(float(scale), 2)
    elif raw.get("large_text") is True:
        out["text_scale"] = 1.22
    return out


def get_accessibility_live(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """GET /api/accessibility/live — real persisted accessibility settings."""
    settings = _shell_settings(_load_a11y(base_dir))
    is_default = settings == A11Y_DEFAULTS
    return 200, {
        "ok": True,
        "settings": settings,
        "defaults": dict(A11Y_DEFAULTS),
        "is_default": is_default,
        "text_scale_range": [TEXT_SCALE_MIN, TEXT_SCALE_MAX],
        "persisted": _a11y_path(base_dir).is_file(),
    }


def _validate_a11y(data: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    updates: dict[str, Any] = {}
    for key in A11Y_BOOL_KEYS:
        if key in data:
            if not isinstance(data[key], bool):
                return None, f"{key} must be a boolean"
            updates[key] = data[key]
    if "text_scale" in data:
        val = data["text_scale"]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            return None, "text_scale must be a number"
        if not (TEXT_SCALE_MIN <= float(val) <= TEXT_SCALE_MAX):
            return None, f"text_scale must be between {TEXT_SCALE_MIN} and {TEXT_SCALE_MAX}"
        updates["text_scale"] = round(float(val), 2)
    if not updates:
        return None, "no accessibility settings provided"
    return updates, ""


def update_accessibility_settings(base_dir: Path, data: Any) -> tuple[int, dict[str, Any]]:
    """POST /api/accessibility/settings — strict validation + atomic persistence."""
    if not isinstance(data, dict):
        return 400, {"ok": False, "error": "invalid_body"}
    updates, err = _validate_a11y(data)
    if updates is None:
        return 400, {"ok": False, "error": "invalid_accessibility_settings", "reason": err}
    raw = _load_a11y(base_dir)
    raw.update(updates)
    if "text_scale" in updates:
        raw["large_text"] = updates["text_scale"] > 1.0
    write_atomic_json(_a11y_path(base_dir), raw, keep_backup=True, mode=0o600)
    settings = _shell_settings(_load_a11y(base_dir))
    return 200, {
        "ok": True,
        "settings": settings,
        "updated": sorted(updates),
        "is_default": settings == A11Y_DEFAULTS,
        "message": "Accessibility settings saved.",
    }


LEGACY_FAMILY_LABELS = ("owner", "family_member", "guest")


def get_family_compat(base_dir: Path, legacy_label: str = "owner") -> tuple[int, dict[str, Any]]:
    """GET /api/family — read-only legacy view backed by the real family store."""
    _, live = get_profiles_live(base_dir)
    profiles = live.get("profiles") or []
    if profiles:
        active = str(live.get("active_profile_id") or "")
        ids = [str(p.get("profile_id") or "") for p in profiles]
        source = "family_store"
    else:
        active = legacy_label if legacy_label in LEGACY_FAMILY_LABELS else "owner"
        ids = list(LEGACY_FAMILY_LABELS)
        source = "legacy_label"
    return 200, {
        "ok": True,
        "active_profile": active,
        "profiles": ids,
        "source": source,
        "switch_requires_confirmation": True,
        "switch_endpoint": "/api/profiles/switch",
        "profile_details": [
            {
                "profile_id": str(p.get("profile_id") or ""),
                "name": str(p.get("name") or ""),
                "role": str(p.get("role") or ""),
                "active": bool(p.get("active")),
                "restricted": bool((p.get("restrictions") or {}).get("restricted")),
            }
            for p in profiles
        ],
    }


def switch_family_compat(
    base_dir: Path,
    data: Any,
    *,
    approval_token: str | None = None,
    confirmation_store: Any = None,
    permission_broker: Any = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/family — legacy switch routed through the gated profile switch.

    Without a valid single-use profile_switch approval token the request is
    rejected (HTTP 403) and neither the real profile store nor any label changes.
    """
    body = data if isinstance(data, dict) else {}
    pid = body.get("profile_id", body.get("profile"))
    status, payload = switch_profile_gated(
        base_dir,
        profile_id=pid,
        confirmed=(body.get("confirmed") is True),
        approval_token=approval_token,
        confirmation_store=confirmation_store,
        permission_broker=permission_broker,
    )
    out = dict(payload)
    if status == 200:
        out["active_profile"] = str(payload.get("active_profile_id") or "")
    else:
        out.setdefault("switch_endpoint", "/api/profiles/switch")
    return status, out
