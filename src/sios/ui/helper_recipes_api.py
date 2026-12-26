"""Screen-Aware Manual Mode Helper & Goal Recipes / Capabilities API (ADR 0096).

Endpoints for Breath Evolved:
- GET  /api/helper/live        read-only helper settings, recent local nudges/dismissals, privacy metadata
- POST /api/helper/settings    update enabled / sensitivity / quiet_hours, or clear_nudges (validated)
- POST /api/helper/preview     dry-run two-step helper prompt for a described struggle (never executes)
- GET  /api/recipes/live       read-only list of built-in and self-written recipes plus capabilities
- POST /api/recipes/preview    dry-run, offline match/compose preview for a goal (never executes)
- POST /api/recipes/remove     two-step confirmed removal of one custom self-written recipe

Invariants:
- State lives under the shell base_dir (SIOS_HOME); each call binds SIOS_HOME under a lock.
- Previews never execute actions, run shell commands, install anything or call a model.
- Removal is fail-closed behind a single-use WebConfirmationStore token bound to
  action "recipe.remove" and the recipe id; built-in recipes are hard-denied.
- Python 3.10 AST compatible, every function <= 250 lines.
"""

from __future__ import annotations

import json
import os
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SENSITIVITIES = ("gentle", "balanced", "proactive")
REMOVE_ACTION = "recipe.remove"
SETTINGS_FILE = "helper_settings.json"
NUDGE_LIMIT = 20
MAX_TEXT = 500
_RECIPE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,64}$")
from sios.ui.home_scope import HOME_LOCK as _HOME_LOCK  # shared across UI modules
_SETTINGS_LOCK = threading.RLock()

_SENSITIVITY_TUNING: dict[str, dict[str, float]] = {
    "gentle": {"cooldown_s": 300.0, "repeat_threshold": 5, "failed_cmd_threshold": 3},
    "balanced": {"cooldown_s": 120.0, "repeat_threshold": 3, "failed_cmd_threshold": 2},
    "proactive": {"cooldown_s": 60.0, "repeat_threshold": 2, "failed_cmd_threshold": 1},
}


@contextmanager
def _scoped_sios_home(base_dir: Path | str) -> Iterator[Path]:
    """Bind SIOS_HOME to base_dir for isolated, lock-protected state access."""
    resolved = Path(base_dir).resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    with _HOME_LOCK:
        prev = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(resolved)
        try:
            yield resolved
        finally:
            if prev is None:
                os.environ.pop("SIOS_HOME", None)
            else:
                os.environ["SIOS_HOME"] = prev


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


# ------------------------------------------------------------------ manual mode helper


def _default_ui_settings() -> dict[str, Any]:
    return {"enabled": True, "sensitivity": "balanced", "quiet_hours": False}


def load_helper_ui_settings(base_dir: Path | str) -> dict[str, Any]:
    from sios.helper.detector import load_helper_settings

    base = Path(base_dir).resolve()
    out = _default_ui_settings()
    raw = _read_json(base / SETTINGS_FILE)
    if isinstance(raw, dict):
        if isinstance(raw.get("enabled"), bool):
            out["enabled"] = raw["enabled"]
        if raw.get("sensitivity") in SENSITIVITIES:
            out["sensitivity"] = raw["sensitivity"]
        if isinstance(raw.get("quiet_hours"), bool):
            out["quiet_hours"] = raw["quiet_hours"]
    else:
        with _scoped_sios_home(base):
            out["enabled"] = bool(load_helper_settings().enabled)
    return out


def _nudge_view(entry: dict[str, Any]) -> dict[str, Any]:
    action = str(entry.get("action") or "")
    event = entry.get("event") if isinstance(entry.get("event"), dict) else {}
    offer = entry.get("offer") if isinstance(entry.get("offer"), dict) else {}
    ts = entry.get("ts")
    at = ""
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        try:
            at = datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat(timespec="seconds")
        except (OverflowError, OSError, ValueError):
            at = ""
    target = str(event.get("target") or offer.get("target") or entry.get("task_key") or "")
    return {
        "at": at,
        "kind": action,
        "event_kind": str(event.get("kind") or ""),
        "target": target[:120],
        "reason": str(entry.get("reason") or ""),
    }


def recent_helper_nudges(base_dir: Path | str, limit: int = NUDGE_LIMIT) -> list[dict[str, Any]]:
    path = Path(base_dir).resolve() / "helper_log.jsonl"
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in reversed(lines):
        if len(out) >= limit:
            break
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict) and entry.get("action") in ("offer", "no_thanks", "yes"):
            out.append(_nudge_view(entry))
    return out


def helper_live_snapshot(base_dir: Path | str) -> dict[str, Any]:
    from sios.helper.detector import load_helper_profile
    from sios.helper.flow import helper_copy, helper_privacy_receipt_section

    base = Path(base_dir).resolve()
    settings = load_helper_ui_settings(base)
    with _scoped_sios_home(base):
        profile = load_helper_profile()
        privacy = helper_privacy_receipt_section(base)
    nudges = recent_helper_nudges(base)
    copy = helper_copy("en")
    state = "on" if settings["enabled"] else "off"
    note = (
        "The Manual Mode Helper watches for signs of struggle only on this PC. "
        "Screen context stays in memory and screenshots are never uploaded."
    )
    return {
        "ok": True,
        "read_only": True,
        "settings": settings,
        "enabled": settings["enabled"],
        "sensitivity": settings["sensitivity"],
        "quiet_hours": settings["quiet_hours"],
        "sensitivities": list(SENSITIVITIES),
        "nudges": nudges,
        "nudge_count": sum(1 for n in nudges if n["kind"] == "offer"),
        "dismissal_count": sum(1 for n in nudges if n["kind"] == "no_thanks"),
        "accepted_total": int(sum(profile.accepted_by_kind.values())),
        "declined_total": int(sum(profile.declined_by_kind.values())),
        "prompts": {"offer": copy["offer"], "confirm": copy["confirm"]},
        "local_only": True,
        "uploads_screenshots": False,
        "privacy": {
            "local_only": True,
            "uploads_screenshots": False,
            "cloud_egress_bytes": int(privacy.get("cloud_egress_bytes", 0) or 0),
            "sensitive_windows_redacted": True,
        },
        "status_note": f"Manual Mode Helper is {state}. " + note,
    }


def get_helper_live(base_dir: Path | str) -> tuple[int, dict[str, Any]]:
    return 200, helper_live_snapshot(base_dir)


def _bad_settings(reason: str) -> tuple[int, dict[str, Any]]:
    return 400, {"ok": False, "error": "invalid_helper_settings", "reason": reason}


def _sync_core_helper_settings(settings: dict[str, Any]) -> None:
    from sios.helper.detector import load_helper_settings, save_helper_settings

    core = load_helper_settings()
    core.enabled = bool(settings["enabled"])
    tuning = _SENSITIVITY_TUNING[str(settings["sensitivity"])]
    core.cooldown_s = float(tuning["cooldown_s"])
    core.repeat_threshold = int(tuning["repeat_threshold"])
    core.failed_cmd_threshold = int(tuning["failed_cmd_threshold"])
    save_helper_settings(core)


def update_helper_settings(base_dir: Path | str, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """POST /api/helper/settings — validate and persist helper UI settings atomically."""
    if not isinstance(data, dict):
        return _bad_settings("Send a JSON object.")
    allowed = {"enabled", "sensitivity", "quiet_hours", "clear_nudges"}
    unknown = sorted(set(data) - allowed)
    if unknown:
        return _bad_settings("Unknown field(s): " + ", ".join(unknown) + ".")
    if not data:
        return _bad_settings("Send at least one of: enabled, sensitivity, quiet_hours, clear_nudges.")
    for key in ("enabled", "quiet_hours", "clear_nudges"):
        if key in data and not isinstance(data[key], bool):
            return _bad_settings(f"{key} must be true or false.")
    if "sensitivity" in data and data["sensitivity"] not in SENSITIVITIES:
        return _bad_settings("sensitivity must be one of: " + ", ".join(SENSITIVITIES) + ".")

    base = Path(base_dir).resolve()
    with _SETTINGS_LOCK:
        settings = load_helper_ui_settings(base)
        for key in ("enabled", "sensitivity", "quiet_hours"):
            if key in data:
                settings[key] = data[key]
        _atomic_write_json(base / SETTINGS_FILE, settings)
        with _scoped_sios_home(base):
            _sync_core_helper_settings(settings)
        cleared = False
        if data.get("clear_nudges") is True:
            log = base / "helper_log.jsonl"
            if log.is_file():
                tmp = log.with_name(log.name + ".tmp")
                tmp.write_text("", encoding="utf-8")
                os.replace(tmp, log)
            cleared = True
    snap = helper_live_snapshot(base)
    snap["read_only"] = False
    snap["cleared_nudges"] = cleared
    snap["message"] = "Helper settings saved locally." + (" Recent nudges cleared." if cleared else "")
    return 200, snap


def _clean_text(value: Any, limit: int = MAX_TEXT) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.replace("\x00", " ").split())[:limit]


def _preview_event_kind(blob: str, errors: list[str]) -> str:
    low = blob.lower()
    if re.search(r"\.(exe|msi|appimage|dmg)\b", low) or "launch" in low:
        return "app_launch_failed"
    if errors or any(k in low for k in ("error", "failed", "crash", "cannot")):
        return "error_dialog"
    if "command" in low or "terminal" in low:
        return "command_failed"
    if "search" in low or "find" in low:
        return "failed_search"
    if "setting" in low:
        return "settings_wandering"
    return "idle_stuck"


def preview_helper(base_dir: Path | str, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """POST /api/helper/preview — dry-run two-step helper prompt; never executes anything."""
    from sios.helper.detector import HelperOffer, StruggleDetector, StruggleEvent
    from sios.helper.flow import HelpFlowSession, helper_copy
    from sios.helper.planner import guess_intent
    from sios.helper.screen import FocusedWindow, infer_screen_assistance

    if not isinstance(data, dict):
        return 400, {"ok": False, "error": "invalid_preview", "reason": "Send a JSON object."}
    situation = _clean_text(data.get("situation"))
    window_title = _clean_text(data.get("window_title"), 200)
    raw_errors = data.get("recent_errors", [])
    if raw_errors is None:
        raw_errors = []
    if not isinstance(raw_errors, list) or not all(isinstance(e, str) for e in raw_errors):
        return 400, {"ok": False, "error": "invalid_preview", "reason": "recent_errors must be a list of strings."}
    errors = [_clean_text(e, 200) for e in raw_errors[:10] if _clean_text(e, 200)]
    for key in ("situation", "window_title"):
        if key in data and data[key] is not None and not isinstance(data[key], str):
            return 400, {"ok": False, "error": "invalid_preview", "reason": f"{key} must be text."}
    if not (situation or window_title or errors):
        return 400, {
            "ok": False,
            "error": "invalid_preview",
            "reason": "Describe the situation, a window title, or recent errors.",
        }
    lang = str(data.get("lang") or "en")

    context_title = "" if situation else window_title
    blob = " ".join([situation, context_title, *errors]).strip()
    kind = _preview_event_kind(blob, errors)
    target = situation or window_title or (errors[0] if errors else "manual mode")
    events = [StruggleEvent(kind=kind, target=target, detail=" ".join([context_title, *errors]).strip())]
    for err in errors:
        events.append(StruggleEvent(kind="error_dialog", target=target, detail=err))

    screen_offer = None
    window = None
    # A described situation takes priority; the window title only drives the guess on its own.
    if window_title and not situation:
        window = FocusedWindow(title=window_title, app_id="", a11y_labels=list(errors), backend="mock")
        screen_offer = infer_screen_assistance(window, [], enabled=True)

    offer = HelperOffer(
        offer_id="preview",
        reason="preview:" + kind,
        task_key=f"{kind}:{target.lower()}",
        target=target,
        event_kind=kind,
        detail=" ".join([context_title, *errors]).strip(),
    )
    # In-memory detector: no log path and no profile path, so nothing is written.
    detector = StruggleDetector()
    session = HelpFlowSession(detector, lang=lang, use_llm=False)
    turn = session.start_offer(offer, screen_context=window, recent_events=events)
    primary = turn.primary_guess
    if primary is None:
        primary, _alts = guess_intent(offer, screen_context=window, recent_events=events, use_llm=False)
    copy = helper_copy(session.lang)
    phrase = primary.intent_phrase if primary else target
    steps = list(primary.steps) if primary and primary.steps else []
    if screen_offer is not None and screen_offer.intent_phrase:
        phrase = screen_offer.intent_phrase
        steps = list(screen_offer.plan_steps)
    settings = load_helper_ui_settings(base_dir)
    return 200, {
        "ok": True,
        "dry_run": True,
        "executed": False,
        "read_only": True,
        "local_only": True,
        "uploads_screenshots": False,
        "helper_enabled": settings["enabled"],
        "offer_prompt": turn.prompt or copy["offer"],
        "confirm_prompt": copy["confirm"].format(intent=phrase),
        "intent_phrase": phrase,
        "goal_prompt": primary.goal_prompt if primary else "",
        "action_kind": primary.action_kind if primary else "",
        "confidence": round(float(primary.confidence), 2) if primary else 0.0,
        "proposed_steps": [str(s) for s in steps],
        "alternatives": [a.intent_phrase for a in turn.alternatives][:2],
        "detected_kind": kind,
        "screen_context_used": bool(window_title),
        "note": "Dry-run preview only: nothing was executed, opened or changed.",
    }


# ------------------------------------------------------------------ goal recipes


def _recipe_view(rec: Any, source: str) -> dict[str, Any]:
    rid = str(rec.id)
    domain = rid.split(".", 1)[0] if "." in rid else str(rec.capability).split(".", 1)[0]
    script = str(rec.action) == "script_recipe"
    return {
        "id": rid,
        "name": str(rec.title),
        "description": str(rec.script_summary or rec.working_text or rec.title),
        "source": source,
        "sandboxed": bool(rec.sandbox_verified) or not script,
        "steps_count": 1 + len(rec.requires or []),
        "domain": domain,
        "capability": str(rec.capability),
        "tier": str(rec.tier or "A"),
        "version": int(rec.version or 1),
    }


def _collect_recipes(base: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from sios.goals.composer import load_learned_recipes
    from sios.goals.registry import BUILTIN_RECIPES, _CUSTOM_RECIPES

    with _scoped_sios_home(base):
        learned = load_learned_recipes()
    views: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rid, rec in sorted(BUILTIN_RECIPES.items()):
        views.append(_recipe_view(rec, "built-in"))
        seen.add(rid)
    custom: dict[str, Any] = dict(learned)
    for rid, rec in _CUSTOM_RECIPES.items():
        if rid not in BUILTIN_RECIPES:
            custom[rid] = rec
    for rid, rec in sorted(custom.items()):
        if rid in seen:
            continue
        views.append(_recipe_view(rec, "self-written"))
        seen.add(rid)
    return views, custom


def _capabilities_list() -> list[dict[str, Any]]:
    from sios.goals.capabilities import GENERIC_TOOLS
    from sios.goals.registry import all_recipes

    caps: dict[str, dict[str, Any]] = {}
    for key, spec in sorted(GENERIC_TOOLS.items()):
        caps[key] = {"id": key, "name": str(spec.title), "builtin": bool(spec.builtin), "kind": "tool"}
    for rec in all_recipes().values():
        cap = str(rec.capability)
        if cap not in caps:
            caps[cap] = {"id": cap, "name": str(rec.title), "builtin": False, "kind": "recipe"}
    return [caps[k] for k in sorted(caps)]


def recipes_snapshot(base_dir: Path | str) -> dict[str, Any]:
    base = Path(base_dir).resolve()
    views, _custom = _collect_recipes(base)
    with _scoped_sios_home(base):
        caps = _capabilities_list()
    built_in = sum(1 for v in views if v["source"] == "built-in")
    self_written = sum(1 for v in views if v["source"] == "self-written")
    return {
        "ok": True,
        "read_only": True,
        "offline": True,
        "recipes": views,
        "capabilities": caps,
        "summary": {
            "total": len(views),
            "built_in": built_in,
            "self_written": self_written,
            "capabilities_count": len(caps),
        },
        "remove_confirm": {"action": REMOVE_ACTION},
    }


def get_recipes_live(base_dir: Path | str) -> tuple[int, dict[str, Any]]:
    return 200, recipes_snapshot(base_dir)


class _NoModelBackend:
    """Backend stub that never contacts any model; composition simply declines."""

    name = "mock"

    def complete(self, *_a: Any, **_k: Any) -> Any:
        raise RuntimeError("offline preview: no model calls")


def _match_recipes(goal: str, views: list[dict[str, Any]]) -> list[dict[str, Any]]:
    words = {w for w in re.findall(r"[a-z0-9]+", goal.lower()) if len(w) >= 3}
    scored: list[tuple[int, dict[str, Any]]] = []
    for v in views:
        hay = " ".join([v["id"], v["name"], v["description"], v["capability"], v["domain"]]).lower()
        tokens = set(re.findall(r"[a-z0-9]+", hay))
        score = len(words & tokens)
        if score:
            scored.append((score, v))
    scored.sort(key=lambda t: (-t[0], t[1]["id"]))
    return [v for _s, v in scored[:3]]


def preview_recipe_goal(base_dir: Path | str, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """POST /api/recipes/preview — offline dry-run match/compose preview for a goal."""
    from sios.goals.engine import GoalEngine
    from sios.goals.intents import parse_goal_intent
    from sios.goals.system import SimulatedGoalSystem

    if not isinstance(data, dict) or not isinstance(data.get("goal"), str):
        return 400, {"ok": False, "error": "invalid_goal", "reason": "Send {\"goal\": \"...\"} as text."}
    goal = _clean_text(data.get("goal"))
    if not goal:
        return 400, {"ok": False, "error": "invalid_goal", "reason": "Describe a goal to preview."}

    base = Path(base_dir).resolve()
    views, _custom = _collect_recipes(base)
    matches = _match_recipes(goal, views)
    with _scoped_sios_home(base):
        intent = parse_goal_intent(goal)
        steps: list[dict[str, Any]] = []
        required: list[str] = []
        blockers: list[str] = []
        warnings: list[str] = []
        if intent is not None:
            required = [str(c) for c in intent.required_capabilities]
            engine = GoalEngine(system=SimulatedGoalSystem(persist=False), llm_backend=_NoModelBackend())
            plan = engine.resolve(intent, persist_answers=False)
            for s in plan.steps:
                steps.append({
                    "id": str(s.id),
                    "title": str(s.title),
                    "capability": str(s.capability),
                    "recipe_id": str(s.recipe_id),
                    "requires_confirmation": bool(s.requires_confirmation),
                })
            blockers = [str(b) for b in plan.blockers]
            warnings = [str(w) for w in plan.warnings]
    by_id = {v["id"]: v for v in views}
    matched = None
    for s in steps:
        if s["recipe_id"] in by_id:
            matched = by_id[s["recipe_id"]]
            break
    if matched is None and matches:
        matched = matches[0]
    if intent is None:
        mode = "keyword_match" if matches else "no_match"
    else:
        mode = "planned" if steps else "recognized"
    if matched is not None:
        for cap in [matched["capability"]]:
            if cap not in required:
                required.append(cap)
    return 200, {
        "ok": True,
        "dry_run": True,
        "executed": False,
        "installed": False,
        "offline": True,
        "goal": goal,
        "recognized": intent is not None,
        "goal_id": str(intent.goal_id) if intent is not None else "",
        "mode": mode,
        "matched_recipe": matched,
        "matches": matches,
        "steps": steps,
        "required_capabilities": required,
        "blockers": blockers,
        "warnings": warnings,
        "note": "Dry-run preview only: nothing was executed, installed or changed, and no model was called.",
    }


def _recipe_id_problem(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return "recipe_id is required."
    rid = raw.strip()
    if any(ch in rid for ch in ("/", "\\", "..", "\x00", "~")) or not _RECIPE_ID_RE.match(rid):
        return "recipe_id is invalid."
    return ""


def _learned_ids(base: Path) -> set[str]:
    from sios.goals.composer import load_learned_recipes

    with _scoped_sios_home(base):
        return set(load_learned_recipes())


def _delete_learned(base: Path, rid: str) -> bool:
    from sios.goals.composer import learned_recipes_path, load_learned_recipes
    from sios.goals.registry import _CUSTOM_RECIPES

    removed = False
    with _scoped_sios_home(base):
        learned = load_learned_recipes()
        if rid in learned:
            del learned[rid]
            _atomic_write_json(learned_recipes_path(), [r.to_dict() for r in learned.values()])
            removed = True
    if rid in _CUSTOM_RECIPES:
        del _CUSTOM_RECIPES[rid]
        removed = True
    return removed


def remove_recipe(
    base_dir: Path | str,
    data: dict[str, Any],
    *,
    approval_token: str | None = None,
    confirmation_store: Any = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/recipes/remove — fail-closed two-step removal of a self-written recipe."""
    from sios import journal

    if not isinstance(data, dict):
        return 400, {"ok": False, "error": "invalid_recipe_id", "reason": "Send a JSON object."}
    raw = data.get("recipe_id", data.get("id"))
    problem = _recipe_id_problem(raw)
    if problem:
        return 400, {"ok": False, "error": "invalid_recipe_id", "reason": problem}
    rid = str(raw).strip()
    base = Path(base_dir).resolve()

    from sios.goals.registry import BUILTIN_RECIPES

    if rid in BUILTIN_RECIPES:
        return 403, {
            "ok": False,
            "error": "builtin_recipe_protected",
            "reason": "Built-in recipes cannot be removed.",
            "recipe_id": rid,
        }
    views, custom = _collect_recipes(base)
    if rid not in custom:
        return 404, {"ok": False, "error": "recipe_not_found", "reason": "No self-written recipe with this id.", "recipe_id": rid}

    tok = (approval_token or "").strip()
    if not tok:
        for key in ("confirm_token", "approval_token"):
            if isinstance(data.get(key), str) and data.get(key, "").strip():
                tok = str(data[key]).strip()
                break
    name = str(getattr(custom[rid], "title", rid))
    if not tok:
        challenge: dict[str, Any] = {}
        if confirmation_store is not None:
            ch = confirmation_store.issue_challenge(
                action=REMOVE_ACTION,
                target=rid,
                summary=f"Remove the self-written recipe '{name}'? Built-in recipes are never affected.",
            )
            challenge = ch.to_public_dict()
        return 409, {
            "ok": False,
            "error": "confirmation_required",
            "requires_confirm": True,
            "action": REMOVE_ACTION,
            "target": rid,
            "challenge": challenge,
            "reason": "Removing a self-written recipe needs the two-step confirmation.",
        }
    if confirmation_store is None or not confirmation_store.consume_approval(tok, REMOVE_ACTION, rid):
        return 403, {
            "ok": False,
            "error": "invalid_approval_token",
            "requires_confirm": True,
            "reason": "Confirmation token is invalid, expired, already used, or bound to a different action or recipe.",
        }
    removed = _delete_learned(base, rid)
    if removed:
        with _scoped_sios_home(base):
            journal.record("recipe_remove", f"Removed self-written recipe {rid}", None)
    snap = recipes_snapshot(base)
    snap["read_only"] = False
    snap["removed"] = bool(removed)
    snap["recipe_id"] = rid
    snap["message"] = f"Removed self-written recipe '{name}'." if removed else "Recipe was already removed."
    return 200, snap
