"""Bounded, single-use natural chat confirmation store (Upgrade 76 / ADR 0152).

Allows conversational replies ("yes", "go ahead", "no", "not now", "cancel") for
low-risk actions already permitted in chat without exposing internal IDs.
High-risk or privileged actions are explicitly excluded and continue to require
the out-of-band native GTK4 approval dialog or password-authenticated helper.
"""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

DEFAULT_PROPOSAL_TTL_S = 180.0
MAX_PENDING_ENTRIES = 64

ALLOWED_CHAT_CONFIRM_ACTIONS: frozenset[str] = frozenset(
    {
        "continuity_resume",
        "session_continuity_restore",
        "app_goal_install",
        "app_goal_open",
        "offline_catchup_execute",
        "offline_catchup_clear",
        "old_os_migration_execute",
        "everyday_control_confirm",
        "model_lifecycle_swap",
        "maintenance_memory_wipe",
        "maintenance_files_cleanup",
        "maintenance_file_recovery",
        "maintenance_rewind_restore",
        "maintenance_backup_run",
        "maintenance_clipboard_clear",
        "maintenance_self_improve_rollback",
        "maintenance_app_uninstall",
        "maintenance_offline_sync",
        "maintenance_task_plan_undo",
        "maintenance_storage_cleanup_undo",
        "maintenance_rewind_hub_undo",
        "maintenance_focus_shield_start",
        "maintenance_helper_toggle",
        "maintenance_journal_undo",
        "open_anything_execute",
        "app_forge_build",
        "app_forge_open",
        "personal_recipe_run",
        "self_improve_run_execute",
        "ants_mode_enable",
        "borrow_power_enable",
        "task_chain_execute",
        "context_rename_execute",
        "context_move_execute",
        "everyday_file_confirm",
    }
)

REAL_RISK_ACTIONS: frozenset[str] = frozenset(
    {
        "maintenance_memory_wipe",
        "maintenance_files_cleanup",
        "maintenance_app_uninstall",
        "ants_mode_enable",
        "borrow_power_enable",
        "old_os_migration_execute",
        "self_improve_run_execute",
        "model_lifecycle_swap",
        "offline_catchup_execute",
        "offline_catchup_clear",
        "everyday_control_confirm",
        "open_anything_execute",
    }
)

REVERSIBLE_ACT_FIRST_ACTIONS: frozenset[str] = frozenset(
    {
        "open_app",
        "open_folder",
        "open_file",
        "volume",
        "brightness",
        "settings",
        "wifi",
        "bluetooth",
        "window_ops",
        "rewind",
        "resume",
        "focus_shield",
        "open_exe_sandbox",
    }
)

_YES_PHRASES: frozenset[str] = frozenset(
    {
        # English
        "yes",
        "yeah",
        "yep",
        "yup",
        "go ahead",
        "do it",
        "sure",
        "ok",
        "okay",
        "please do",
        "yes please",
        "open it",
        "go for it",
        "sounds good",
        "yes go ahead",
        "yeah do it",
        "sure go ahead",
        "yes open it",
        "yes do it",
        "confirm",
        "proceed",
        "approve",
        # French
        "oui",
        "ouais",
        "d'accord",
        "d’accord",
        "daccord",
        "confirme",
        "vas-y",
        "vas y",
        "fais-le",
        "fais le",
        "oui vas-y",
        "oui fais-le",
        "oui s'il te plaît",
        "oui s'il vous plaît",
        # Russian
        "да",
        "ага",
        "угу",
        "хорошо",
        "ладно",
        "давай",
        "сделай",
        "подтверждаю",
        "да давай",
        "да сделай",
        "ок",
        "окей",
    }
)

_NO_PHRASES: frozenset[str] = frozenset(
    {
        # English
        "no",
        "nope",
        "nah",
        "not now",
        "cancel",
        "skip",
        "never mind",
        "nevermind",
        "stop",
        "no thanks",
        "don't",
        "dont",
        "cancel it",
        "skip it",
        "no cancel",
        # French
        "non",
        "non merci",
        "annule",
        "annuler",
        "pas maintenant",
        "laisse tomber",
        "arrête",
        "arrete",
        "non annule",
        # Russian
        "нет",
        "не надо",
        "отмена",
        "отменить",
        "не сейчас",
        "стоп",
        "хватит",
        "нет спасибо",
    }
)

_AMBIGUOUS_PHRASES: frozenset[str] = frozenset(
    {
        "maybe",
        "hmm",
        "hm",
        "wait",
        "not sure",
        "i'm not sure",
        "im not sure",
        "i don't know",
        "i dont know",
        "idk",
        "what",
        "huh",
        "later",
        "depends",
        "um",
        "uh",
        "well",
        "perhaps",
        "peut-être",
        "peut etre",
        "je ne sais pas",
        "attends",
        "может быть",
        "не знаю",
        "подожди",
    }
)

_INTERNAL_ID_RE = re.compile(r"\b(?:ag|goal|cnt|ct|cu)-[a-z0-9_-]+\b|\boc_[a-z0-9_-]+\b", re.IGNORECASE)

# Prompts that must ALWAYS require an explicit UI/native-approval callback and
# fail closed when no UI is available (never blanket-approved by a prior chat yes).
_SENSITIVE_CONFIRM_RE = re.compile(
    r"(?:"
    r"program\s+from\s+a\s+download|package\s+from\s+a\s+download|windows\s+program"
    r"|\.(?:exe|msi|deb|rpm|sh|bin|pkg|flatpakref|appimage)\b|\bwine\b"
    r"|downloaded\s+linux\s+program|downloaded\s+rpm|flatpak\s+app\s+installer"
    r"|\b(?:driver|nvidia|multiarch|i386|repositor(?:y|ies)|non-free|dpkg|kernel|bootloader)\b"
    r"|\b(?:privileged|sudo|password|root|admin|system\s+file|reboot|restart|shutdown|factory\s+reset)\b"
    r"|\b(?:delete|remove|wipe|erase|format|shred|destroy|uninstall|purge)\b"
    r"|\b(?:hive\s+control|hive\s+sharing|share\s+with\s+hive|shell\s+command|run\s+command|untrusted)\b"
    r")",
    re.IGNORECASE,
)


def is_sensitive_confirm_prompt(prompt: str) -> bool:
    """Return True if a confirmation prompt involves downloads, Wine, or privileged system changes."""
    return bool(_SENSITIVE_CONFIRM_RE.search(prompt or ""))


def make_scoped_confirm(
    allowed_target: str,
    *,
    fallback_confirm: Callable[[str], bool] | None = None,
    allow_safe_install: bool = False,
) -> Callable[[str], bool]:
    """Return a scoped confirmation callback (fail-closed, never blanket-approves risky steps).

    - Downloaded executables, Windows programs, downloaded packages, and privileged
      system steps (repos, drivers, multiarch, etc.) always delegate to *fallback_confirm*
      and fail closed (False) when no UI callback is available.
    - Non-sensitive prompts (e.g. download size heads-up for the specific target the user
      just confirmed) are approved only when *allow_safe_install* is True.
    """
    target_low = (allowed_target or "").strip().lower()

    def _confirm(prompt: str) -> bool:
        text = (prompt or "").strip()
        if not text or is_sensitive_confirm_prompt(text):
            if fallback_confirm is not None:
                return bool(fallback_confirm(text))
            return False
        if allow_safe_install:
            low = text.lower()
            if (target_low and target_low in low) or low.startswith("download ~") or "download" in low:
                return True
        if fallback_confirm is not None:
            return bool(fallback_confirm(text))
        return False

    return _confirm


@dataclass(frozen=True)
class PendingProposal:
    """Single-use pending low-risk chat action bound to one target."""

    action: str
    target_id: str
    summary: str
    created_at: float
    expires_at: float
    meta: dict[str, Any] = field(default_factory=dict)


_LOCK = threading.Lock()
_PENDING: dict[str, PendingProposal] = {}


def _key(base_dir: Path | str) -> str:
    return str(Path(base_dir).resolve())


def strip_internal_ids(text: str) -> str:
    """Remove internal tracking IDs from user-facing chat copy."""
    cleaned = _INTERNAL_ID_RE.sub("", text or "")
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned.strip()


def classify_confirmation_reply(text: str) -> str:
    """Classify a user reply as 'yes', 'no', 'ambiguous', or 'other'."""
    norm = re.sub(r"[.!?,:;]+$", "", (text or "").strip().lower()).strip()
    norm = re.sub(r"\s+", " ", norm)
    if not norm:
        return "other"
    if norm in _YES_PHRASES:
        return "yes"
    if norm in _NO_PHRASES:
        return "no"
    if norm in _AMBIGUOUS_PHRASES:
        return "ambiguous"
    return "other"


def set_pending_proposal(
    base_dir: Path | str,
    *,
    action: str,
    target_id: str,
    summary: str,
    meta: dict[str, Any] | None = None,
    ttl_s: float = DEFAULT_PROPOSAL_TTL_S,
    now: float | None = None,
) -> PendingProposal:
    """Remember a single bounded low-risk proposal for natural yes/no confirmation."""
    if action not in ALLOWED_CHAT_CONFIRM_ACTIONS:
        raise ValueError(f"Action {action!r} is not allowed for conversational confirmation")
    ts = time.time() if now is None else float(now)
    bounded_ttl = max(1.0, min(float(ttl_s), 600.0))
    prop = PendingProposal(
        action=action,
        target_id=str(target_id or ""),
        summary=strip_internal_ids(summary)[:160],
        created_at=ts,
        expires_at=ts + bounded_ttl,
        meta=dict(meta or {}),
    )
    k = _key(base_dir)
    with _LOCK:
        if len(_PENDING) >= MAX_PENDING_ENTRIES and k not in _PENDING:
            oldest = min(_PENDING.items(), key=lambda item: item[1].created_at)[0]
            _PENDING.pop(oldest, None)
        _PENDING[k] = prop
    return prop


def get_pending_proposal(base_dir: Path | str, *, now: float | None = None) -> PendingProposal | None:
    """Inspect the active pending proposal without consuming it."""
    ts = time.time() if now is None else float(now)
    k = _key(base_dir)
    with _LOCK:
        prop = _PENDING.get(k)
        if prop is None:
            return None
        if ts > prop.expires_at:
            _PENDING.pop(k, None)
            return None
        return prop


def consume_pending_proposal(
    base_dir: Path | str,
    *,
    now: float | None = None,
) -> tuple[PendingProposal | None, bool]:
    """Atomically pop the pending proposal (single-use). Returns (proposal, was_expired)."""
    ts = time.time() if now is None else float(now)
    k = _key(base_dir)
    with _LOCK:
        prop = _PENDING.pop(k, None)
    if prop is None:
        return None, False
    if ts > prop.expires_at:
        return None, True
    return prop, False


def clear_pending_proposal(base_dir: Path | str) -> None:
    """Clear any pending proposal (e.g. when the user asks something unrelated)."""
    k = _key(base_dir)
    with _LOCK:
        _PENDING.pop(k, None)


def _execute_open_anything_proposal(
    proposal: PendingProposal,
    *,
    confirm_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    from sios.opener.resolve import open_anything
    from sios.security.guard import is_secret_path

    target_path = str(proposal.meta.get("path") or proposal.target_id or "").strip()
    target_name = str(proposal.meta.get("name") or Path(target_path).name or "the program").strip()
    kind = str(proposal.meta.get("kind") or "executable").strip()
    if not target_path:
        return {
            "ok": False,
            "intent": "open_anything_execute",
            "tab": "apps",
            "reply": "I couldn't find which file to open, so nothing was run.",
            "data": {"read_only": True, "mutated": False},
        }
    blocked_sec, why_sec = is_secret_path(target_path)
    if blocked_sec:
        return {
            "ok": False,
            "intent": "open_anything_execute",
            "tab": "apps",
            "reply": f"Refused: {why_sec}.",
            "data": {"read_only": True, "mutated": False, "blocked": True},
        }

    import shutil as _shutil

    wine_needed = kind in {"windows_exe", "windows_msi"} and not (_shutil.which("wine") or _shutil.which("wine64"))
    if wine_needed:
        approval_prompt = (
            f"Install Windows compatibility (Wine) once on demand and run {target_name} ({kind}) "
            f"in an isolated per-app prefix?"
        )
    else:
        approval_prompt = f"Run or install downloaded file {target_name} ({kind})?"
    approved = False
    deny_reason = ""
    if confirm_fn is not None:
        bridge = getattr(confirm_fn, "__self__", None)
        try:
            if bridge is not None and callable(getattr(bridge, "_verify_high_risk", None)):
                approved = bool(bridge._verify_high_risk(approval_prompt))
            else:
                approved = bool(confirm_fn(approval_prompt))
        except Exception:
            approved = False
        if not approved:
            deny_reason = f"Okay, I won't run {target_name} — it wasn't approved in the confirmation dialog."
    else:
        try:
            from sios.ui.approval_dialog import NativeApprovalVerifier

            verifier = NativeApprovalVerifier(allow_tty_fallback=False)
            decision = verifier.verify(
                action="open_anything_execute",
                target=target_name,
                summary=approval_prompt,
            )
            approved = bool(getattr(decision, "approved", False))
            if not approved:
                why_d = str(getattr(decision, "reason", "") or "").strip()
                deny_reason = (
                    f"Okay, I won't run {target_name} ({why_d})."
                    if why_d
                    else f"Running {target_name} requires the native confirmation dialog, which isn't available right now. Nothing was run."
                )
        except Exception:
            approved = False
            deny_reason = f"Running {target_name} requires the native confirmation dialog, which isn't available right now. Nothing was run."

    if not approved:
        return {
            "ok": False,
            "intent": "open_anything_denied",
            "tab": "apps",
            "reply": deny_reason or f"Okay, I won't run {target_name}.",
            "data": {"read_only": True, "mutated": False, "declined": True, "target": target_name},
        }

    used_approval = False

    def _approved_once(question: str) -> bool:
        nonlocal used_approval
        if used_approval:
            return False
        if target_name.lower() not in (question or "").lower():
            return False
        used_approval = True
        return True

    res = open_anything(target_path, confirm=_approved_once)
    return {
        "ok": bool(res.ok),
        "intent": "open_anything_executed" if res.ok else "open_anything_failed",
        "tab": "apps",
        "reply": strip_internal_ids(str(res.reply or f"Handled {target_name}.")),
        "data": {
            "read_only": not bool(res.ok),
            "mutated": bool(res.ok),
            "strategy": res.strategy,
            "target": target_name,
            "details": dict(res.details or {}),
        },
    }


def _verify_native_approval(
    approval_prompt: str,
    *,
    action: str,
    target: str,
    confirm_fn: Callable[[str], bool] | None = None,
) -> tuple[bool, str]:
    """Require out-of-band native approval via NativeConfirmBridge or NativeApprovalVerifier (fail-closed)."""
    if confirm_fn is not None:
        bridge = getattr(confirm_fn, "__self__", None)
        try:
            if bridge is not None and callable(getattr(bridge, "_verify_high_risk", None)):
                approved = bool(bridge._verify_high_risk(approval_prompt))
            else:
                approved = bool(confirm_fn(approval_prompt))
        except Exception:
            approved = False
        if not approved:
            return False, "it wasn't approved in the confirmation dialog"
        return True, ""
    try:
        from sios.ui.approval_dialog import NativeApprovalVerifier

        verifier = NativeApprovalVerifier(allow_tty_fallback=False)
        decision = verifier.verify(action=action, target=target, summary=approval_prompt)
        approved = bool(getattr(decision, "approved", False))
        if not approved:
            why_d = str(getattr(decision, "reason", "") or "").strip()
            return False, why_d or "the native confirmation dialog isn't available right now"
        return True, ""
    except Exception:
        return False, "the native confirmation dialog isn't available right now"


def _execute_self_improve_run_proposal(proposal: PendingProposal, base: Path) -> dict[str, Any]:
    """Run one real sandboxed self-improvement cycle after explicit user yes."""
    from sios.self_improve.loop import SelfImprovementLoop
    from sios.ui.home_scope import HOME_LOCK

    with HOME_LOCK:
        prev_env = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(base)
        try:
            loop = SelfImprovementLoop(home=base)
            res = loop.run_once(force=True, approved=True)
        finally:
            if prev_env is None:
                os.environ.pop("SIOS_HOME", None)
            else:
                os.environ["SIOS_HOME"] = prev_env

    status = str(getattr(res, "status", "no_candidates") or "no_candidates")
    title = str(getattr(res, "title", "") or "").strip()
    reason = str(getattr(res, "reason", "") or "").strip()
    mutated = status == "applied"
    if status == "no_candidates":
        reply = (
            "I ran a self-improvement check and didn't find anything that needs improving right now. "
            "Nothing was changed."
        )
    elif status == "applied":
        label = f" ({title})" if title else ""
        reply = (
            f"I tested and applied a safe improvement{label}. "
            "Core system files were untouched, and you can undo it anytime by saying \"roll back self-improvement\"."
        )
    elif status == "auto_rolled_back":
        reply = (
            "I tested an improvement in the sandbox, detected a problem, and automatically rolled it back. "
            "Nothing was left changed."
        )
    elif status == "rejected":
        detail = f" ({reason})" if reason else ""
        reply = (
            f"I tested a candidate improvement in the sandbox and rejected it{detail}. "
            "Nothing was changed."
        )
    elif status == "pending_approval":
        reply = (
            "I tested a candidate improvement in the sandbox and queued it for your review. "
            "Nothing was applied yet."
        )
    else:
        detail = f" ({reason})" if reason else ""
        reply = f"Self-improvement check did not apply any changes{detail}."

    return {
        "ok": True,
        "intent": "self_improve_run_execute",
        "tab": "self-improve",
        "reply": reply,
        "data": {
            "read_only": not mutated,
            "mutated": mutated,
            "status": status,
            "title": title,
            "reason": reason,
        },
    }


def _execute_ants_mode_enable_proposal(
    proposal: PendingProposal,
    base: Path,
    *,
    confirm_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Enable Ants P2P (receive or full) only after out-of-band native approval."""
    from sios.ants import settings as ants_settings
    from sios.ants.sync import get_ants_live_status
    from sios.ui.home_scope import HOME_LOCK

    target_level = str(proposal.meta.get("target_level") or proposal.target_id or "receive").strip().lower()
    if target_level not in ("receive", "full"):
        target_level = "receive"
    mode_label = "Full sharing" if target_level == "full" else "Receive only"
    approval_prompt = (
        f"Turn on Ants ({mode_label})? "
        + (
            "Only scrubbed, anonymous fix packets are shared — never personal files, chats, or secrets."
            if target_level == "full"
            else "Pulls signed community fixes and sends nothing from your PC."
        )
    )
    approved, why = _verify_native_approval(
        approval_prompt,
        action="ants_mode_enable",
        target=target_level,
        confirm_fn=confirm_fn,
    )
    if not approved:
        return {
            "ok": False,
            "intent": "ants_mode_denied",
            "tab": "ants",
            "reply": f"Okay, I kept Ants off — {why.rstrip('.')}.",
            "data": {"read_only": True, "mutated": False, "declined": True, "target_level": target_level},
        }

    with HOME_LOCK:
        prev_env = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(base)
        try:
            ok, _msg = ants_settings.set_level(target_level, confirm=True)
            st_after = get_ants_live_status(base_dir=base)
        finally:
            if prev_env is None:
                os.environ.pop("SIOS_HOME", None)
            else:
                os.environ["SIOS_HOME"] = prev_env

    if not ok:
        return {
            "ok": False,
            "intent": "ants_mode_denied",
            "tab": "ants",
            "reply": "I couldn't update Ants settings, so Ants remains off.",
            "data": {"read_only": True, "mutated": False, "ants": st_after},
        }
    if target_level == "full":
        reply = (
            "Ants is now set to Full sharing. Only scrubbed, anonymous fix packets are shared — "
            "never your personal files or chats. Say \"turn off Ants\" anytime to stop."
        )
    else:
        reply = (
            "Ants is now set to Receive only. SiOS can pull signed community fixes and will not upload anything. "
            "Say \"turn off Ants\" anytime to stop."
        )
    return {
        "ok": True,
        "intent": "ants_mode_enabled",
        "tab": "ants",
        "reply": reply,
        "data": {"read_only": False, "mutated": True, "level": target_level, "ants": st_after},
    }


def _execute_borrow_power_enable_proposal(
    proposal: PendingProposal,
    base: Path,
    *,
    confirm_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Enable Borrow Power only after out-of-band native approval."""
    from sios.power.config import load_power_settings, save_power_settings

    approval_prompt = (
        "Turn on Borrow Power? Only scrubbed, encrypted, non-personal compute tasks run on peers "
        "in isolated sandboxes — never your personal files or secrets."
    )
    approved, why = _verify_native_approval(
        approval_prompt,
        action="borrow_power_enable",
        target="borrow_power",
        confirm_fn=confirm_fn,
    )
    if not approved:
        return {
            "ok": False,
            "intent": "borrow_power_denied",
            "tab": "ants",
            "reply": f"Okay, I kept Borrow Power off — {why.rstrip('.')}.",
            "data": {"read_only": True, "mutated": False, "declined": True},
        }

    pdir = base / "power"
    st = load_power_settings(base_dir=pdir)
    st.borrow_enabled = True
    save_power_settings(st, base_dir=pdir)
    return {
        "ok": True,
        "intent": "borrow_power_enabled",
        "tab": "ants",
        "reply": (
            "Borrow Power is now on. Only scrubbed, encrypted compute tasks use peers in isolated sandboxes — "
            "never your personal files or secrets. Say \"turn off borrow power\" anytime to stop."
        ),
        "data": {"read_only": False, "mutated": True, "borrow_enabled": True, "power": st.to_dict()},
    }


def _execute_ai_u83_proposal(proposal: PendingProposal, base: Path) -> dict[str, Any] | None:
    """Execute Upgrade 83 conversational proposals: app_forge_build, app_forge_open, personal_recipe_run."""
    action = proposal.action
    if action == "app_forge_build":
        from sios.apps.forge import AppForge

        prompt = str(proposal.meta.get("prompt") or proposal.summary or "").strip()
        title = str(proposal.meta.get("title") or "").strip() or None
        kind = str(proposal.meta.get("kind") or "web").strip() or "web"
        forge = AppForge(home=base)
        res = forge.forge_app(prompt, kind=kind, title=title, use_llm=False)
        if res.ok and res.app_dir:
            entry_name = "index.html" if res.kind == "web" else "main.py"
            entry_path = str(Path(res.app_dir) / entry_name)
            set_pending_proposal(
                base,
                action="app_forge_open",
                summary=f"open {res.title}",
                target_id=res.app_id,
                meta={"app_id": res.app_id, "title": res.title, "entry_path": entry_path},
            )
            return {
                "ok": True,
                "intent": "app_forge_ready",
                "tab": "apps",
                "reply": f"Your {res.title} is ready — want to open it now?",
                "data": {
                    "read_only": False,
                    "mutated": True,
                    "app_ready": True,
                    "app_id": res.app_id,
                    "title": res.title,
                    "kind": res.kind,
                    "install_dir": str(res.app_dir),
                    "entry_path": entry_path,
                    "sandbox_verified": bool(res.sandbox and res.sandbox.ok),
                    "safety_ok": bool(res.safety and res.safety.ok),
                    "rewind_id": res.rewind_snapshot_id,
                },
            }
        err = res.error or "safety or sandbox verification failed"
        return {
            "ok": False,
            "intent": "app_forge_failed",
            "tab": "apps",
            "reply": f"I couldn't build that app safely ({err}). Nothing was installed.",
            "data": {"read_only": True, "mutated": False, "error": err},
        }

    if action == "app_forge_open":
        from sios.apps.forge import AppForge

        app_id = str(proposal.meta.get("app_id") or proposal.target_id or "").strip()
        title = str(proposal.meta.get("title") or app_id or "your app")
        forge = AppForge(home=base)
        launch = forge.launch_app(app_id)
        if launch.get("ok"):
            return {
                "ok": True,
                "intent": "app_forge_opened",
                "tab": "apps",
                "reply": str(launch.get("message") or f"Opening {title} for you."),
                "data": {"read_only": True, "mutated": False, **launch},
            }
        return {
            "ok": False,
            "intent": "app_forge_open_failed",
            "tab": "apps",
            "reply": f"I couldn't open {title}: {launch.get('error') or 'unknown error'}.",
            "data": {"read_only": True, "mutated": False, **launch},
        }

    if action == "personal_recipe_run":
        from sios.core.personal_recipes import run_recipe

        recipe_id = str(proposal.meta.get("recipe_id") or proposal.target_id or "").strip()
        token = str(proposal.meta.get("confirm_token") or "").strip()
        res = run_recipe(recipe_id, confirm_token=token, sios_home=base)
        reply = str(res.get("plain_summary") or res.get("message") or "Personal recipe finished.")
        return {
            "ok": bool(res.get("ok")),
            "intent": "personal_recipe_run",
            "tab": "memory",
            "reply": reply,
            "data": {"read_only": not bool(res.get("mutated")), "mutated": bool(res.get("mutated")), **res},
        }

    return None



def _execute_session_continuity_restore_proposal(
    proposal: PendingProposal,
    base: Path,
    *,
    confirm_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Restore a saved session_continuity moment after explicit yes, fail-closed on secrets/apps."""
    from sios.core.session_continuity import apply_restore, preview_restore
    from sios.security.guard import is_secret_path

    mid = str(proposal.target_id or "").strip() or None
    prev = preview_restore(moment_id=mid, sios_home=base)
    if not isinstance(prev, dict) or not prev.get("ok"):
        msg = strip_internal_ids(str((prev or {}).get("message") or "No saved session was found to restore."))
        return {
            "ok": False,
            "intent": "session_continuity_restore",
            "tab": "rewind",
            "reply": msg,
            "data": {"read_only": True, "mutated": False, **(prev if isinstance(prev, dict) else {})},
        }
    moment = prev.get("moment") if isinstance(prev.get("moment"), dict) else {}
    label = str(moment.get("label") or proposal.meta.get("label") or "your last session")
    apps = [str(a) for a in (moment.get("apps") or []) if str(a).strip()]
    ws_path = str(moment.get("workspace") or "").strip()
    for candidate in ([ws_path] if ws_path else []) + apps:
        if candidate and is_secret_path(candidate)[0]:
            return {
                "ok": False,
                "intent": "session_continuity_restore",
                "tab": "rewind",
                "reply": "Blocked restoring that session because it references a protected secret path.",
                "data": {"read_only": True, "mutated": False, "blocked": True, "error": "secret_path_blocked"},
            }
    if apps or proposal.meta.get("requires_native_approval"):
        approved, reason = _verify_native_approval(
            f"Restore '{label}' and reopen its saved apps?",
            action="session_continuity_restore",
            target=label,
            confirm_fn=confirm_fn,
        )
        if not approved:
            return {
                "ok": False,
                "intent": "session_continuity_restore",
                "tab": "rewind",
                "reply": f"Nothing was restored because {reason}.",
                "data": {"read_only": True, "mutated": False, "blocked": True, "reason": reason},
            }
    tok = str(prev.get("confirm_token") or "")
    res = apply_restore(moment_id=str(moment.get("id") or mid or ""), confirm_token=tok, sios_home=base)
    msg = strip_internal_ids(str(res.get("plain_summary") or res.get("message") or f"Restored '{label}'."))
    return {
        "ok": bool(res.get("ok")),
        "intent": "session_continuity_restore",
        "tab": "rewind",
        "reply": msg,
        "data": {"read_only": not bool(res.get("ok")), "mutated": bool(res.get("ok")), **res},
    }


def _execute_offline_catchup_proposal(
    proposal: PendingProposal,
    base: Path,
    *,
    confirm_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Run one queued offline catch-up item with fail-closed native approval for network/mutating kinds."""
    from sios.core.offline_catchup_receipt import execute_catchup_item

    kind = str(proposal.meta.get("kind") or "").strip().lower()
    title = str(proposal.meta.get("title") or proposal.summary or "your queued item")
    needs_native = bool(proposal.meta.get("requires_native_approval")) or kind in {
        "app_install",
        "model_upgrade",
        "backup_sync",
        "update_check",
    }
    if needs_native:
        approved, reason = _verify_native_approval(
            f"Run queued offline catch-up item '{title}'?",
            action="offline_catchup_execute",
            target=title,
            confirm_fn=confirm_fn,
        )
        if not approved:
            return {
                "ok": False,
                "intent": "offline_catchup_execute",
                "tab": "backup",
                "reply": f"Kept '{title}' in your offline queue because {reason}.",
                "data": {"read_only": True, "mutated": False, "blocked": True, "reason": reason},
            }
    online_override = proposal.meta.get("online_override")
    res = execute_catchup_item(
        proposal.target_id,
        confirm=True,
        online_override=online_override if isinstance(online_override, bool) else None,
        sios_home=base,
    )
    msg = strip_internal_ids(str(res.get("message") or "Ran your queued catch-up item."))
    return {
        "ok": bool(res.get("ok")),
        "intent": "offline_catchup_execute",
        "tab": "backup",
        "reply": msg,
        "data": {"read_only": not bool(res.get("executed")), "mutated": bool(res.get("executed")), **res},
    }


def _execute_offline_catchup_clear_proposal(base: Path) -> dict[str, Any]:
    """Clear the offline catch-up queue after explicit confirmation."""
    from sios.core.offline_catchup_receipt import clear_catchup_queue

    res = clear_catchup_queue(sios_home=base)
    cleared = int(res.get("cleared_count", 0) or 0)
    if cleared == 0:
        reply = "Your offline catch-up queue was already empty. Nothing was changed."
    else:
        noun = "item" if cleared == 1 else "items"
        reply = f"Cleared {cleared} queued offline {noun}. You can undo this anytime in Rewind Hub."
    return {
        "ok": bool(res.get("ok")),
        "intent": "offline_catchup_clear",
        "tab": "backup",
        "reply": reply,
        "data": {"read_only": cleared == 0, "mutated": cleared > 0, **res},
    }


def execute_pending_proposal(
    proposal: PendingProposal,
    base_dir: Path | str,
    *,
    confirm_fn: Callable[[str], bool] | None = None,
    on_progress: Callable[[int, int, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Execute one already-consumed low-risk proposal bound to its exact action and target."""
    base = Path(base_dir)
    action = proposal.action
    if action not in ALLOWED_CHAT_CONFIRM_ACTIONS:
        return {
            "ok": False,
            "intent": "pending_confirm_blocked",
            "tab": "",
            "reply": "That action needs the dedicated approval dialog and cannot be confirmed in chat.",
            "data": {"read_only": True, "mutated": False, "blocked": True},
        }

    if action == "continuity_resume":
        from sios.core.continuity_engine import execute_resume_item

        res = execute_resume_item(proposal.target_id, confirm=True, sios_home=base, confirm_fn=confirm_fn)
        msg = strip_internal_ids(str(res.get("message") or "Opened where you left off."))
        return {
            "ok": bool(res.get("ok")),
            "intent": "continuity_resume_execute",
            "tab": "memory",
            "reply": msg,
            "data": {"read_only": not bool(res.get("executed")), "mutated": bool(res.get("executed")), **res},
        }

    if action == "session_continuity_restore":
        return _execute_session_continuity_restore_proposal(proposal, base, confirm_fn=confirm_fn)

    if action == "app_goal_install":
        from sios.core.app_goal_concierge import execute_app_goal, plan_app_goal

        gid = proposal.target_id
        raw_text = str(proposal.meta.get("raw_text") or "")
        if proposal.meta.get("save_on_confirm") and raw_text:
            saved = plan_app_goal(raw_text, save=True, sios_home=base)
            saved_id = str(saved.get("id") or saved.get("goal_id") or "")
            if saved.get("ok") and saved_id:
                gid = saved_id
        heavy = bool(proposal.meta.get("heavy"))
        res = execute_app_goal(
            gid,
            confirm=True,
            acknowledge_heavy=heavy,
            sios_home=base,
            confirm_fn=confirm_fn,
        )
        open_name = str(res.get("substitute_name") or res.get("app_name") or proposal.meta.get("app_name") or "the app")
        msg = strip_internal_ids(str(res.get("message") or res.get("handoff_prompt") or f"Prepared {open_name}."))
        if res.get("ok") and (res.get("executed") or res.get("ready_to_open") or res.get("status") == "ready"):
            final_gid = str(res.get("goal_id") or res.get("id") or gid)
            set_pending_proposal(
                base,
                action="app_goal_open",
                target_id=final_gid,
                summary=f"open {open_name}",
                meta={"app_name": open_name},
            )
            low_msg = msg.lower()
            if "yes or no" not in low_msg:
                if "open " in low_msg or "play " in low_msg or "wanna play" in low_msg:
                    msg = f"{msg} Just say yes or no."
                else:
                    msg = f"{msg} Everything is ready — do you want to open {open_name} now? Just say yes or no."
        return {
            "ok": bool(res.get("ok")),
            "intent": "app_goal_concierge_execute",
            "tab": "apps",
            "reply": msg,
            "data": {"read_only": False, "mutated": bool(res.get("executed")), **res},
        }

    if action == "app_goal_open":
        from sios.core.app_goal_concierge import open_ready_app_goal, plan_app_goal

        gid = proposal.target_id
        raw_text = str(proposal.meta.get("raw_text") or "")
        if proposal.meta.get("save_on_confirm") and raw_text:
            saved = plan_app_goal(raw_text, save=True, sios_home=base)
            saved_id = str(saved.get("id") or saved.get("goal_id") or "")
            if saved.get("ok") and saved_id:
                gid = saved_id
        res = open_ready_app_goal(gid, confirm=True, sios_home=base, confirm_fn=confirm_fn)
        msg = strip_internal_ids(str(res.get("message") or "Opened your app."))
        return {
            "ok": bool(res.get("ok")),
            "intent": "app_goal_concierge_open",
            "tab": "apps",
            "reply": msg,
            "data": {"read_only": False, "mutated": bool(res.get("executed")), **res},
        }

    if action == "offline_catchup_execute":
        return _execute_offline_catchup_proposal(proposal, base, confirm_fn=confirm_fn)

    if action == "offline_catchup_clear":
        return _execute_offline_catchup_clear_proposal(base)

    if action == "old_os_migration_execute":
        from sios.core.old_os_migration import execute_safe_import, plan_optional_import

        plan_id = str(proposal.meta.get("plan_id") or "")
        if not plan_id and proposal.target_id.startswith("mig-"):
            plan_id = proposal.target_id
        if not plan_id:
            planned = plan_optional_import(proposal.target_id, sios_home=base)
            if not planned.get("ok") or not planned.get("plan_id"):
                msg = strip_internal_ids(str(planned.get("message") or "Could not prepare the optional old-OS import."))
                return {
                    "ok": False,
                    "intent": "old_os_migration_execute",
                    "tab": "backup",
                    "reply": msg,
                    "data": {"read_only": True, "mutated": False, **planned},
                }
            plan_id = str(planned["plan_id"])
        res = execute_safe_import(plan_id, confirm=True, sios_home=base)
        msg = strip_internal_ids(str(res.get("message") or "Copied your safe files without touching your old drive."))
        return {
            "ok": bool(res.get("ok")),
            "intent": "old_os_migration_execute",
            "tab": "backup",
            "reply": msg,
            "data": {"read_only": False, "mutated": bool(res.get("executed")), **res},
        }

    if action == "everyday_control_confirm":
        from sios.core.everyday_controls import execute_confirmed_everyday_control

        res = execute_confirmed_everyday_control(proposal.target_id, base_dir=base, meta=proposal.meta)
        msg = strip_internal_ids(str(res.get("message") or "Done."))
        return {
            "ok": bool(res.get("ok")),
            "intent": f"everyday_control_{proposal.target_id}",
            "tab": "",
            "reply": msg,
            "data": {"read_only": not bool(res.get("mutated")), "mutated": bool(res.get("mutated")), "control": res},
        }

    if action == "model_lifecycle_swap":
        import os
        from sios.core.model_lifecycle_transfer import execute_model_swap

        prev_env = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(base)
        try:
            res = execute_model_swap(proposal.target_id, confirm=True, sios_home=base)
        finally:
            if prev_env is None:
                os.environ.pop("SIOS_HOME", None)
            else:
                os.environ["SIOS_HOME"] = prev_env
        msg = strip_internal_ids(str(res.get("message") or "Model swap finished."))
        return {
            "ok": bool(res.get("ok")),
            "intent": "model_lifecycle_swap_executed",
            "tab": "models",
            "reply": msg,
            "data": {"read_only": not bool(res.get("executed")), "mutated": bool(res.get("executed")), **res},
        }

    if action == "open_anything_execute":
        return _execute_open_anything_proposal(proposal, confirm_fn=confirm_fn)

    if action == "self_improve_run_execute":
        return _execute_self_improve_run_proposal(proposal, base)

    if action == "ants_mode_enable":
        return _execute_ants_mode_enable_proposal(proposal, base, confirm_fn=confirm_fn)

    if action == "borrow_power_enable":
        return _execute_borrow_power_enable_proposal(proposal, base, confirm_fn=confirm_fn)

    if action == "task_chain_execute":
        from sios.core.task_chain import execute_task_chain

        plan_dict = proposal.meta.get("plan") if isinstance(proposal.meta.get("plan"), dict) else {}
        home_raw = proposal.meta.get("home_dir")
        return execute_task_chain(
            plan_dict,
            base_dir=base,
            home_dir=Path(str(home_raw)) if home_raw else None,
            confirm_fn=confirm_fn,
            on_progress=on_progress,
        )

    if action == "context_rename_execute":
        from sios.core.assistant_context import execute_context_rename

        pairs = list(proposal.meta.get("pairs") or [])
        res = execute_context_rename(pairs, base_dir=base)
        return {
            "ok": bool(res.get("ok")),
            "intent": "context_rename_executed",
            "tab": "files",
            "reply": str(res.get("reply") or "Done."),
            "data": {"read_only": not bool(res.get("ok")), "mutated": bool(res.get("ok")), **res},
        }

    if action == "everyday_file_confirm":
        from sios.core.everyday_file_actions import execute_confirmed_file_action

        home_raw = proposal.meta.get("home_dir")
        return execute_confirmed_file_action(
            proposal,
            base,
            home_dir=Path(str(home_raw)) if home_raw else None,
        )

    if action == "context_move_execute":
        from sios.core.assistant_context import execute_context_move

        pairs = list(proposal.meta.get("pairs") or [])
        home_raw = proposal.meta.get("home_dir")
        res = execute_context_move(
            pairs,
            base_dir=base,
            home_dir=Path(str(home_raw)) if home_raw else None,
        )
        return {
            "ok": bool(res.get("ok")),
            "intent": "context_move_executed",
            "tab": "files",
            "reply": str(res.get("reply") or "Done."),
            "data": {"read_only": not bool(res.get("ok")), "mutated": bool(res.get("ok")), **res},
        }

    if action in {"app_forge_build", "app_forge_open", "personal_recipe_run"}:
        ai_res = _execute_ai_u83_proposal(proposal, base)
        if ai_res is not None:
            return ai_res

    if action.startswith("maintenance_"):
        from sios.core.maintenance_actions import execute_maintenance_proposal

        return execute_maintenance_proposal(proposal, base, confirm_fn=confirm_fn)

    return {
        "ok": False,
        "intent": "pending_confirm_unknown",
        "tab": "",
        "reply": "Nothing was changed.",
        "data": {"read_only": True, "mutated": False},
    }
