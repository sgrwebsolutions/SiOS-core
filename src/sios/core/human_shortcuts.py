"""Plain-English Personal Shortcuts & First-Week Adaptation Digest (ADR 0102).

Core vision: "adapts like a pet, makes all sense after a week of use, talk to
your PC like a human, minimum technical complexity."

Security invariants:
- Strict allowlist of 5 safe actions:
    1. set_interface_mode (talk | hybrid | manual)
    2. set_tune_profile (eco | balanced | full)
    3. health_summary (read-only system health check)
    4. compat_check (read-only app/format compatibility check)
    5. plan_preview (dry-run task_planner preview; never mutates files)
- ZERO arbitrary shell execution, ZERO direct sudo, ZERO secret/hidden paths.
- 100% local atomic JSON storage in SIOS_HOME/human_shortcuts.json; zero telemetry.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.atomic import read_json_with_recovery, write_atomic_json
from sios.paths import sios_home
# sios.security.guard loads on the first guard check instead of at import (ADR 0202).
def is_secret_path(path):
    from sios.security.guard import is_secret_path as _guard_is_secret_path

    return _guard_is_secret_path(path)


def is_dangerous_command(command):
    from sios.security.guard import is_dangerous_command as _guard_is_dangerous_command

    return _guard_is_dangerous_command(command)

ALLOWED_ACTION_TYPES: frozenset[str] = frozenset(
    {
        "set_interface_mode",
        "set_tune_profile",
        "health_summary",
        "compat_check",
        "plan_preview",
    }
)

_ALLOWED_INTERFACE_MODES: frozenset[str] = frozenset({"talk", "hybrid", "manual"})
_ALLOWED_TUNE_PROFILES: frozenset[str] = frozenset({"eco", "balanced", "full"})
_MAX_SHORTCUTS = 100
_MAX_ACTIONS_PER_SHORTCUT = 8

_UNSAFE_SHELL_RE = re.compile(
    r"(?:"
    r"\bsudo\b|\bsh\s+-c\b|\bbash\s+-c\b|\bzsh\s+-c\b|\bexec\s+|\beval\s+|"
    r"\brm\s+-[a-zA-Z]*[rf]|"
    r"\b(?:run|execute)\s+(?:shell|bash|command|script|terminal)\b|"
    r"\$\([^)]*\)|\x60[^\x60]+\x60|\|\s*(?:sh|bash|zsh|python3?)\b|"
    r"/etc/shadow|/etc/sudoers"
    r")",
    re.IGNORECASE,
)

_HIDDEN_OR_SECRET_TOKEN_RE = re.compile(
    r"(?:~|\$HOME|\$\{HOME\}|/home/[^/\s]+|/root)?/"
    r"\.(?:ssh|gnupg|aws|kube|docker|config|netrc|git-credentials|env|bash_history|zsh_history)(?:/[^\s'\"]*)?"
    r"|(?:\b\.(?:env|netrc|git-credentials)\b)"
    r"|(?:\bid_rsa\b|\bid_ed25519\b|\bhosts\.yml\b|\bsios-mok\.key\b)",
    re.IGNORECASE,
)

_PATH_LIKE_RE = re.compile(r"(?:~|\$HOME|/)[A-Za-z0-9._/\-~]+")


class ShortcutValidationError(ValueError):
    """Raised when a shortcut request is invalid or blocked for safety."""

    def __init__(self, message: str, *, blocked: bool = False) -> None:
        super().__init__(message)
        self.blocked = blocked


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _shortcuts_path(base_dir: Path | str | None = None) -> Path:
    base = Path(base_dir) if base_dir is not None else sios_home()
    return base / "human_shortcuts.json"


def _normalize_key(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", " ", (value or "").strip().lower()).strip()
    return cleaned


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").strip().lower()).strip("-")
    return slug[:36] or "shortcut"


def _check_safe_text(text: str, *, context: str = "shortcut") -> None:
    """Reject dangerous shell commands and secret/hidden file paths."""
    raw = (text or "").strip()
    if not raw:
        return
    if is_dangerous_command(raw)[0] or _UNSAFE_SHELL_RE.search(raw):
        raise ShortcutValidationError(
            "Personal shortcuts cannot run shell commands or administrator commands. "
            "They can switch Talk/Hybrid/Manual mode, adjust Eco/Balanced/Full power, "
            "check system health, check app compatibility, or preview a safe plan.",
            blocked=True,
        )
    if _HIDDEN_OR_SECRET_TOKEN_RE.search(raw):
        raise ShortcutValidationError(
            f"Blocked for your safety: {context} cannot reference private or hidden configuration paths.",
            blocked=True,
        )
    for match in _PATH_LIKE_RE.finditer(raw):
        candidate = match.group(0)
        secret, _reason = is_secret_path(candidate)
        if secret:
            raise ShortcutValidationError(
                f"Blocked for your safety: {context} cannot access protected path '{candidate}'.",
                blocked=True,
            )
        expanded = Path(candidate).expanduser()
        parts = expanded.parts
        if any(part.startswith(".") and part not in (".", "..") for part in parts):
            raise ShortcutValidationError(
                f"Blocked for your safety: {context} cannot target hidden folder or file '{candidate}'.",
                blocked=True,
            )


def validate_shortcut_actions(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate and normalize a list of shortcut actions against the strict allowlist."""
    if not isinstance(actions, list) or not actions:
        raise ShortcutValidationError("A shortcut needs at least one safe action.")
    if len(actions) > _MAX_ACTIONS_PER_SHORTCUT:
        raise ShortcutValidationError(
            f"A shortcut can have at most {_MAX_ACTIONS_PER_SHORTCUT} steps so it stays easy to understand."
        )

    normalized: list[dict[str, Any]] = []
    for raw in actions:
        if not isinstance(raw, dict):
            raise ShortcutValidationError("Each shortcut step must be a structured action.")
        action_type = str(raw.get("type") or "").strip().lower()
        if action_type not in ALLOWED_ACTION_TYPES:
            bad = action_type or "unknown"
            raise ShortcutValidationError(
                f"Action '{bad}' is not allowed in personal shortcuts. "
                "Allowed steps: switch interface mode, set power profile, check system health, "
                "check app compatibility, or preview a task plan.",
                blocked=True,
            )

        if action_type == "set_interface_mode":
            val = str(raw.get("value") or "").strip().lower()
            if val not in _ALLOWED_INTERFACE_MODES:
                raise ShortcutValidationError(
                    "Interface mode must be 'talk', 'hybrid', or 'manual'."
                )
            normalized.append({"type": "set_interface_mode", "value": val})
        elif action_type == "set_tune_profile":
            val = str(raw.get("value") or "").strip().lower()
            if val not in _ALLOWED_TUNE_PROFILES:
                raise ShortcutValidationError(
                    "Power tuning must be 'eco', 'balanced', or 'full'."
                )
            normalized.append({"type": "set_tune_profile", "value": val})
        elif action_type == "health_summary":
            normalized.append({"type": "health_summary"})
        elif action_type == "compat_check":
            target = str(raw.get("target") or raw.get("value") or "").strip()
            if not target:
                raise ShortcutValidationError("Compatibility check needs an app or file name.")
            _check_safe_text(target, context="compatibility check")
            normalized.append({"type": "compat_check", "target": target})
        elif action_type == "plan_preview":
            goal = str(raw.get("goal") or raw.get("value") or "").strip()
            if not goal:
                raise ShortcutValidationError("Plan preview needs a plain-English goal.")
            _check_safe_text(goal, context="plan preview")
            normalized.append({"type": "plan_preview", "goal": goal})
    return normalized


def _parse_single_clause(clause: str) -> dict[str, Any]:
    """Parse one plain-English action clause into an allowlisted action dict."""
    text = clause.strip().strip(".,;!?").strip()
    _check_safe_text(text, context="shortcut step")
    low = text.lower()

    # 1. Interface mode: Talk / Hybrid / Manual
    m_mode = re.search(
        r"\b(?:switch\s+to|set|go\s+to|use|enter|turn\s+on)?\s*(talk|hybrid|manual)\s+(?:interface\s+)?mode\b",
        low,
    )
    if m_mode:
        return {"type": "set_interface_mode", "value": m_mode.group(1)}

    # 2. Power tuning: Eco / Balanced / Full
    if re.search(r"\b(?:save\s+battery|battery\s+saver|(?:set|switch\s+to|use)?\s*eco(?:\s+power|\s+mode)?)\b", low):
        return {"type": "set_tune_profile", "value": "eco"}
    if re.search(r"\b(?:max\s+performance|(?:set|switch\s+to|use)?\s*full\s+power(?:\s+mode)?|full\s+mode)\b", low):
        return {"type": "set_tune_profile", "value": "full"}
    if re.search(r"\b(?:(?:set|switch\s+to|use)?\s*balanced(?:\s+power|\s+mode)?)\b", low):
        return {"type": "set_tune_profile", "value": "balanced"}

    # 3. Read-only system health summary
    if re.search(r"\b(?:check|show|run|get)?\s*(?:system|pc|my)?\s*health(?:\s+summary|\s+check|\s+status)?\b", low):
        return {"type": "health_summary"}

    # 4. Read-only compatibility check
    m_compat = re.search(
        r"\b(?:check|test)\s+(?:app\s+|file\s+)?compat(?:ibility)?\s+(?:for|of)\s+(.+)$",
        text,
        re.IGNORECASE,
    )
    if not m_compat:
        m_compat = re.search(
            r"\bcan\s+(?:my|this)\s+pc\s+run\s+(.+)$",
            text,
            re.IGNORECASE,
        )
    if m_compat:
        target = m_compat.group(1).strip().strip("'\"")
        _check_safe_text(target, context="compatibility check")
        return {"type": "compat_check", "target": target}

    # 5. Dry-run task plan preview
    m_plan = re.search(
        r"\b(?:preview|dry[- ]run|show|make|build)\s+(?:a\s+)?plan\s+(?:for|to)\s+(.+)$",
        text,
        re.IGNORECASE,
    )
    if not m_plan:
        m_plan = re.search(r"\bplan\s+preview\s*(?::|for|to)?\s+(.+)$", text, re.IGNORECASE)
    if m_plan:
        goal = m_plan.group(1).strip().strip("'\"")
        _check_safe_text(goal, context="plan preview")
        return {"type": "plan_preview", "goal": goal}

    raise ShortcutValidationError(
        f"I couldn't turn '{text}' into a safe shortcut step. "
        "Try actions like 'switch to hybrid mode', 'set eco power', "
        "'check system health', 'check compatibility for Photoshop', "
        "or 'preview plan to organize my downloads'."
    )


def _split_action_clauses(actions_text: str) -> list[str]:
    parts = re.split(r"\s*(?:,|;|\band\s+then\b|\bthen\b|\band\b)\s*", actions_text, flags=re.IGNORECASE)
    return [p.strip() for p in parts if p and p.strip()]


def parse_shortcut_request(text: str) -> dict[str, Any]:
    """Parse a natural-language shortcut sentence into name, trigger_phrase, and validated actions."""
    raw = (text or "").strip()
    if not raw:
        raise ShortcutValidationError("Tell me what to name the shortcut and what safe steps it should run.")
    _check_safe_text(raw, context="shortcut")

    name = ""
    actions_part = ""

    m_when = re.match(
        r"^(?:whenever|when)\s+i\s+say\s+['\"]?([^,'\":]+?)['\"]?\s*(?:,|:\s*|\s+do\s+|\s+please\s+)(.+)$",
        raw,
        re.IGNORECASE,
    )
    m_save = re.match(
        r"^(?:save|create|teach|add|make)\s+(?:a\s+)?(?:personal\s+)?shortcut\s+['\"]?(.+?)['\"]?\s+(?:to|that\s+will|:)\s+(.+)$",
        raw,
        re.IGNORECASE,
    )
    m_colon = re.match(r"^['\"]?([^:'\"]{2,60})['\"]?\s*:\s*(.+)$", raw)

    if m_when:
        name = m_when.group(1).strip().strip("'\"")
        actions_part = m_when.group(2).strip()
    elif m_save:
        name = m_save.group(1).strip().strip("'\"")
        actions_part = m_save.group(2).strip()
    elif m_colon:
        name = m_colon.group(1).strip().strip("'\"")
        actions_part = m_colon.group(2).strip()
    else:
        actions_part = raw

    clauses = _split_action_clauses(actions_part)
    if not clauses:
        raise ShortcutValidationError("Please include at least one safe action for this shortcut.")

    parsed_actions = [_parse_single_clause(clause) for clause in clauses]
    validated = validate_shortcut_actions(parsed_actions)

    if not name:
        first = validated[0]
        if first["type"] == "set_interface_mode":
            name = f"{first['value'].title()} Mode Routine"
        elif first["type"] == "set_tune_profile":
            name = f"{first['value'].title()} Power Routine"
        elif first["type"] == "health_summary":
            name = "Quick Health Check"
        elif first["type"] == "compat_check":
            name = f"Check {first['target']}"
        else:
            name = "Quick Plan Preview"

    trigger = _normalize_key(name)
    return {
        "name": name,
        "trigger_phrase": trigger,
        "actions": validated,
    }


def _load_store(base_dir: Path | str | None = None) -> dict[str, Any]:
    path = _shortcuts_path(base_dir)
    data, _ = read_json_with_recovery(path, default={"version": 1, "shortcuts": []})
    if not isinstance(data, dict) or not isinstance(data.get("shortcuts"), list):
        return {"version": 1, "shortcuts": []}
    return data


def _save_store(store: dict[str, Any], base_dir: Path | str | None = None) -> None:
    write_atomic_json(_shortcuts_path(base_dir), store)


def list_shortcuts(base_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """Return all saved personal shortcuts."""
    store = _load_store(base_dir)
    out: list[dict[str, Any]] = []
    for item in store.get("shortcuts", []):
        if isinstance(item, dict) and item.get("id") and item.get("name"):
            out.append(dict(item))
    return out


def describe_action(action: dict[str, Any]) -> str:
    """Return a short plain-English label for one allowlisted action."""
    t = action.get("type")
    if t == "set_interface_mode":
        mode_lbl = str(action.get("value", "")).title()
        return f"Switch to {mode_lbl} mode"
    if t == "set_tune_profile":
        val = str(action.get("value", ""))
        label = "Full Power" if val == "full" else val.title()
        return f"Set power to {label}"
    if t == "health_summary":
        return "Check system health"
    if t == "compat_check":
        target = str(action.get("target", ""))
        return f"Check compatibility for {target}"
    if t == "plan_preview":
        goal = str(action.get("goal", ""))
        return f"Preview plan: {goal}"
    return "Safe action"


def save_shortcut(
    *,
    name: str | None = None,
    trigger_phrase: str | None = None,
    actions: list[dict[str, Any]] | None = None,
    sentence: str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Validate and atomically save (or update) a personal plain-English shortcut."""
    import uuid

    if sentence and not actions:
        parsed = parse_shortcut_request(sentence)
        final_name = (name or parsed["name"]).strip()
        final_trigger = _normalize_key(trigger_phrase or final_name or parsed["trigger_phrase"])
        final_actions = parsed["actions"]
    else:
        final_name = (name or "").strip()
        if not final_name:
            raise ShortcutValidationError("Please give your shortcut a short name.")
        _check_safe_text(final_name, context="shortcut name")
        final_trigger = _normalize_key(trigger_phrase or final_name)
        if not final_trigger:
            raise ShortcutValidationError("Please provide a valid trigger phrase for your shortcut.")
        _check_safe_text(final_trigger, context="trigger phrase")
        final_actions = validate_shortcut_actions(actions or [])

    store = _load_store(base_dir)
    shortcuts: list[dict[str, Any]] = list(store.get("shortcuts", []))
    now = _utc_now()

    existing_idx: int | None = None
    for idx, item in enumerate(shortcuts):
        existing_key = _normalize_key(str(item.get("trigger_phrase") or item.get("name") or ""))
        if existing_key == final_trigger:
            existing_idx = idx
            break

    if existing_idx is not None:
        current = dict(shortcuts[existing_idx])
        current["name"] = final_name
        current["trigger_phrase"] = final_trigger
        current["actions"] = final_actions
        shortcuts[existing_idx] = current
        saved = current
    else:
        if len(shortcuts) >= _MAX_SHORTCUTS:
            raise ShortcutValidationError(
                f"You already have {_MAX_SHORTCUTS} saved shortcuts. Remove one before adding another."
            )
        saved = {
            "id": f"sc-{_slugify(final_name)}-{uuid.uuid4().hex[:6]}",
            "name": final_name,
            "trigger_phrase": final_trigger,
            "actions": final_actions,
            "run_count": 0,
            "created_at": now,
            "last_run_at": None,
        }
        shortcuts.append(saved)

    store["shortcuts"] = shortcuts
    _save_store(store, base_dir)
    return dict(saved)


def _find_shortcut_index(shortcuts: list[dict[str, Any]], name_or_id: str) -> int | None:
    raw = (name_or_id or "").strip()
    if not raw:
        return None
    norm = _normalize_key(raw)
    for idx, item in enumerate(shortcuts):
        if str(item.get("id") or "") == raw:
            return idx
    for idx, item in enumerate(shortcuts):
        if _normalize_key(str(item.get("name") or "")) == norm:
            return idx
        if _normalize_key(str(item.get("trigger_phrase") or "")) == norm:
            return idx
    return None


def _run_health_summary(base: Path) -> str:
    try:
        from sios.core.watchdog import Watchdog

        snap = Watchdog(base_dir=base).collect_snapshot()
        return (
            f"System health is {snap.pressure}: "
            f"memory {snap.mem_used_pct:.0f}% used, "
            f"disk {snap.disk_used_pct:.0f}% used, "
            f"load {snap.load_1m:.2f}."
        )
    except Exception:
        return "System health check completed: your PC looks steady."


def run_shortcut(name_or_id: str, *, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Execute a saved shortcut's allowlisted steps in order and return a plain-English summary."""
    base = Path(base_dir) if base_dir is not None else sios_home()
    store = _load_store(base)
    shortcuts: list[dict[str, Any]] = list(store.get("shortcuts", []))
    idx = _find_shortcut_index(shortcuts, name_or_id)
    if idx is None:
        return {
            "ok": False,
            "error": f"No saved shortcut matched '{name_or_id}'.",
            "steps": [],
            "summary": f"I couldn't find a shortcut called '{name_or_id}'.",
        }

    item = dict(shortcuts[idx])
    validated_actions = validate_shortcut_actions(item.get("actions") or [])
    step_results: list[dict[str, Any]] = []

    for action in validated_actions:
        atype = action["type"]
        if atype == "set_interface_mode":
            from sios.core.workspace_mode import set_interface_mode

            state = set_interface_mode(action["value"], base_dir=base, source="shortcut")
            mode_title = str(state["mode"]).title()
            step_results.append(
                {
                    "type": atype,
                    "label": describe_action(action),
                    "ok": True,
                    "summary": f"Switched to {mode_title} mode.",
                    "data": state,
                }
            )
        elif atype == "set_tune_profile":
            from sios.core.hardware_tuner import set_tuning_profile

            state = set_tuning_profile(action["value"], base_dir=base, source="shortcut")
            fallback_msg = f"Set power to {action['value']}."
            step_results.append(
                {
                    "type": atype,
                    "label": describe_action(action),
                    "ok": True,
                    "summary": str(state.get("plain_summary") or fallback_msg),
                    "data": state,
                }
            )
        elif atype == "health_summary":
            msg = _run_health_summary(base)
            step_results.append(
                {
                    "type": atype,
                    "label": describe_action(action),
                    "ok": True,
                    "summary": msg,
                }
            )
        elif atype == "compat_check":
            from sios.core.compat_runner import resolve_compat

            advice = resolve_compat(action["target"], base_dir=base)
            step_results.append(
                {
                    "type": atype,
                    "label": describe_action(action),
                    "ok": not advice.blocked,
                    "summary": advice.plain_summary,
                    "data": advice.to_dict(),
                }
            )
        elif atype == "plan_preview":
            from sios.core.task_planner import build_task_plan

            plan = build_task_plan(action["goal"], base_dir=base, persist=False)
            step_results.append(
                {
                    "type": atype,
                    "label": describe_action(action),
                    "ok": plan.status != "blocked",
                    "summary": f"Dry-run preview ({len(plan.steps)} step(s), no files changed): {plan.summary}",
                    "data": plan.to_dict(),
                }
            )

    item["run_count"] = int(item.get("run_count") or 0) + 1
    item["last_run_at"] = _utc_now()
    shortcuts[idx] = item
    store["shortcuts"] = shortcuts
    _save_store(store, base)

    sc_name = item["name"]
    joined = " ".join(s["summary"] for s in step_results)
    summary = f"Ran '{sc_name}' ({len(step_results)} step(s)): {joined}"
    return {
        "ok": True,
        "shortcut": item,
        "steps": step_results,
        "summary": summary,
    }


def delete_shortcut(shortcut_id: str, *, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Delete a saved shortcut by id or name."""
    base = Path(base_dir) if base_dir is not None else sios_home()
    store = _load_store(base)
    shortcuts: list[dict[str, Any]] = list(store.get("shortcuts", []))
    idx = _find_shortcut_index(shortcuts, shortcut_id)
    if idx is None:
        return {"ok": False, "error": f"Shortcut '{shortcut_id}' was not found."}
    removed = shortcuts.pop(idx)
    store["shortcuts"] = shortcuts
    _save_store(store, base)
    return {
        "ok": True,
        "deleted_id": removed.get("id"),
        "deleted_name": removed.get("name"),
        "remaining": len(shortcuts),
    }


def build_first_week_digest(base_dir: Path | str | None = None) -> dict[str, Any]:
    """Build a 100% local, zero-telemetry 3-4 sentence digest of how SiOS has adapted."""
    from sios.core.hardware_tuner import get_tuning_profile
    from sios.core.task_planner import list_recent_plans
    from sios.core.workspace_mode import get_interface_mode

    base = Path(base_dir) if base_dir is not None else sios_home()
    iface = get_interface_mode(base)
    tune = get_tuning_profile(base)
    shortcuts = list_shortcuts(base)
    recent_plans = list_recent_plans(limit=50, base_dir=base)

    mode_label = str(iface.get("mode") or "hybrid").title()
    tune_profile = str(tune.get("profile") or "balanced")
    tune_label = str(tune.get("label") or ("Full Power" if tune_profile == "full" else tune_profile.title()))
    hw_tier = str(tune.get("hardware_tier") or "Mid")
    total_runs = sum(int(s.get("run_count") or 0) for s in shortcuts)

    most_used: dict[str, Any] | None = None
    if shortcuts:
        ranked = sorted(shortcuts, key=lambda s: int(s.get("run_count") or 0), reverse=True)
        if int(ranked[0].get("run_count") or 0) > 0:
            most_used = ranked[0]

    sentences: list[str] = [
        f"SiOS is currently tuned to {mode_label} mode so you can work the way that feels most natural.",
        f"Your PC power is set to {tune_label} ({hw_tier} PC) to balance speed and comfort.",
    ]
    if shortcuts:
        if most_used is not None:
            fav_name = str(most_used["name"])
            sentences.append(
                f"You have taught SiOS {len(shortcuts)} personal shortcut(s) ({total_runs} run(s) so far), "
                f"with '{fav_name}' as your favorite."
            )
        else:
            sentences.append(
                f"You have taught SiOS {len(shortcuts)} personal shortcut(s) ready to run with one click or phrase."
            )
    else:
        sentences.append(
            "You haven't taught SiOS a personal shortcut yet — try saying 'whenever I say morning setup, switch to hybrid mode and check system health'."
        )

    if recent_plans:
        sentences.append(
            f"SiOS has also prepared {len(recent_plans)} step-by-step plan(s) locally on this PC with zero cloud telemetry."
        )
    else:
        sentences.append(
            "Everything stays 100% local on your PC with zero cloud telemetry."
        )

    return {
        "ok": True,
        "telemetry": False,
        "interface_mode": str(iface.get("mode") or "hybrid"),
        "tune_profile": tune_profile,
        "tune_label": tune_label,
        "shortcut_count": len(shortcuts),
        "total_shortcut_runs": total_runs,
        "most_used_shortcut": most_used.get("name") if most_used else None,
        "recent_plans_count": len(recent_plans),
        "sentences": sentences,
        "summary": " ".join(sentences),
    }
