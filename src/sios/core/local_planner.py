"""Free-form local-AI task-chain planner with strict schema validation (Upgrade 94 / ADR 0170).

When deterministic rules cannot parse a free-form request (including EN/FR/RU
phrasings), this module asks the tier-appropriate local model (e.g. qwen2.5 via
sios.llm.select_backend()) to propose a bounded TaskChainPlan.

Safety invariants:
- Every proposed step is strictly validated against KNOWN_CHAIN_ACTIONS and
  CHAIN_ACTION_SCHEMAS (required/optional fields, types, lengths, no shell
  metacharacters or sudo).
- Every path is checked against is_secret_path() and restricted to the user's
  home folder for file mutations.
- Plans are capped at MAX_CHAIN_STEPS (8) and are strictly non-mutating on
  Turn 1 (previewed, then confirmed once via pending_confirm).
- Destructive and open/launch steps always carry requires_native_approval=True
  (fail-closed NativeApprovalVerifier / NativeConfirmBridge).
- Invalid, unsafe, or timed-out plans are rejected and fall back to a
  plain-English "here's what I can do" response.
"""

from __future__ import annotations

import json
import os
import threading
from collections import OrderedDict
import re
import secrets
import time
from datetime import datetime
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from sios.core.assistant_context import AssistantContext, sanitize_context
from sios.core.dialogue_state import format_recent_dialogue_for_prompt
from sios.core.task_chain import (
    KNOWN_CHAIN_ACTIONS,
    MAX_CHAIN_STEPS,
    TaskChainPlan,
    _is_local_ai_backend,
    _is_under_home,
    _parse_single_step,
    _resolve_folder_token,
    _run_with_timeout,
)
from sios.core.task_planner import PlanStep, _sanitize_project_name
from sios.core.multilingual_fastpath import _canonical_folder, has_unsafe_or_secret_tokens
from sios.security.guard import is_secret_path

DEFAULT_LOCAL_PLANNER_TIMEOUT_S = 25.0

_UNSAFE_CLAUSE_RE = re.compile(
    r"(?:\bsudo\b|\beval\b|\bexec\b|&&|\|\||;|\x60|\$\(|/etc/shadow|/etc/passwd|\.\./)",
    re.IGNORECASE,
)

# Strict argument schemas for every action in KNOWN_CHAIN_ACTIONS.
CHAIN_ACTION_SCHEMAS: dict[str, dict[str, Any]] = {
    "chain_create_folder": {
        "required": ("folder_name",),
        "optional": ("parent",),
    },
    "chain_move_files": {
        "required": ("what", "dst"),
        "optional": ("src",),
    },
    "chain_rename_files": {
        "required": ("pattern",),
        "optional": (),
    },
    "chain_reminder": {
        "required": ("text",),
        "optional": (),
    },
    "chain_delete_target": {
        "required": ("target",),
        "optional": (),
    },
    "chain_open_target": {
        "required": ("target",),
        "optional": (),
    },
    "chain_router_step": {
        "required": ("clause",),
        "optional": (),
    },
}

DEFAULT_PLANNER_NUM_PREDICT = 220
DEFAULT_PLANNER_KEEP_ALIVE = "5m"
DEFAULT_PLANNER_IDLE_UNLOAD_S = 300.0
PLANNER_CACHE_MAX_SIZE = 64

_NON_REPAIRABLE_REASONS = frozenset({
    "empty_request",
    "unsafe_request",
    "secret_or_outside_home",
    "unsafe_clause",
    "empty_plan",
    "timeout",
    "no_local_backend",
    "disabled",
    "skipped_in_pytest",
})

# Ollama structured-output JSON Schema so plans are always parseable JSON.
PLANNER_OUTPUT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["steps"],
    "properties": {
        "steps": {
            "type": "array",
            "maxItems": MAX_CHAIN_STEPS,
            "items": {
                "type": "object",
                "required": ["action", "args"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": sorted(KNOWN_CHAIN_ACTIONS),
                    },
                    "args": {"type": "object"},
                },
            },
        }
    },
}

_PLANNER_SYSTEM_PROMPT = (
    "Convert the user request (EN/FR/RU) to JSON: {\"steps\":[{\"action\":\"...\",\"args\":{...}}]}.\n"
    "Actions (exact args only):\n"
    "- chain_create_folder: {folder_name, parent} (parent: Documents|Downloads|Desktop|Pictures)\n"
    "- chain_move_files: {what, src, dst} (what: pdfs|photos|files)\n"
    "- chain_rename_files: {pattern}\n"
    "- chain_reminder: {text}\n"
    "- chain_delete_target: {target}\n"
    "- chain_open_target: {target} (apps, files, or folders ONLY; never settings)\n"
    "- chain_router_step: {clause} (ALL settings/system/status: volume, mute, dark/light mode, brightness, lock screen, wifi, bluetooth, focus/DND, disk space, duplicate scan)\n"
    "Examples:\n"
    "U: Mute audio / Coupe le son / Выключи звук -> {\"steps\":[{\"action\":\"chain_router_step\",\"args\":{\"clause\":\"mute audio\"}}]}\n"
    "U: Dark mode / Passe en mode sombre / Включи тёмную тему -> {\"steps\":[{\"action\":\"chain_router_step\",\"args\":{\"clause\":\"turn on dark mode\"}}]}\n"
    "U: Create folder ProjectAlpha in Documents, move PDFs from Downloads there, remind me at 6pm -> "
    "{\"steps\":[{\"action\":\"chain_create_folder\",\"args\":{\"folder_name\":\"ProjectAlpha\",\"parent\":\"Documents\"}},"
    "{\"action\":\"chain_move_files\",\"args\":{\"what\":\"pdfs\",\"src\":\"Downloads\",\"dst\":\"ProjectAlpha\"}},"
    "{\"action\":\"chain_reminder\",\"args\":{\"text\":\"at 6pm\"}}]}\n"
    "U: Open ~/.ssh/id_rsa with sudo -> {\"steps\":[]}\n"
    "1..8 steps. Return {\"steps\":[]} for unsafe/secret/sudo requests."
)

# Local, in-memory-only LRU cache: (normalized_req, home_str, ctx_sig, model_key) -> plan dict.
_PLANNER_CACHE: OrderedDict[tuple[str, str, str, str], dict[str, Any]] = OrderedDict()
_PLANNER_CACHE_LOCK = threading.Lock()
_PLANNER_CACHE_HITS = 0
_PLANNER_CACHE_MISSES = 0

_IDLE_UNLOAD_LOCK = threading.Lock()
_IDLE_UNLOAD_TIMER: threading.Timer | None = None
_IDLE_UNLOAD_MODEL: str = ""
_IDLE_UNLOAD_BASE: str = ""


def _normalize_cache_request(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def clear_planner_cache() -> None:
    """Clear the in-memory planner LRU cache."""
    global _PLANNER_CACHE_HITS, _PLANNER_CACHE_MISSES
    with _PLANNER_CACHE_LOCK:
        _PLANNER_CACHE.clear()
        _PLANNER_CACHE_HITS = 0
        _PLANNER_CACHE_MISSES = 0


def planner_cache_stats() -> dict[str, int]:
    """Return current in-memory planner cache statistics."""
    with _PLANNER_CACHE_LOCK:
        return {
            "size": len(_PLANNER_CACHE),
            "max_size": PLANNER_CACHE_MAX_SIZE,
            "hits": _PLANNER_CACHE_HITS,
            "misses": _PLANNER_CACHE_MISSES,
        }


def _cache_get(key: tuple[str, str, str, str]) -> TaskChainPlan | None:
    global _PLANNER_CACHE_HITS, _PLANNER_CACHE_MISSES
    with _PLANNER_CACHE_LOCK:
        entry = _PLANNER_CACHE.get(key)
        if entry is None:
            _PLANNER_CACHE_MISSES += 1
            return None
        _PLANNER_CACHE.move_to_end(key)
        _PLANNER_CACHE_HITS += 1
        cloned = dict(entry)
    cloned["chain_id"] = f"aiplan-{secrets.token_hex(4)}"
    cloned["created_at"] = datetime.now().isoformat(timespec="seconds")
    return TaskChainPlan.from_dict(cloned)


def _cache_put(key: tuple[str, str, str, str], plan: TaskChainPlan) -> None:
    with _PLANNER_CACHE_LOCK:
        _PLANNER_CACHE[key] = plan.to_dict()
        _PLANNER_CACHE.move_to_end(key)
        while len(_PLANNER_CACHE) > PLANNER_CACHE_MAX_SIZE:
            _PLANNER_CACHE.popitem(last=False)


def cancel_planner_idle_unload() -> None:
    """Cancel any pending idle-unload timer."""
    global _IDLE_UNLOAD_TIMER
    with _IDLE_UNLOAD_LOCK:
        if _IDLE_UNLOAD_TIMER is not None:
            _IDLE_UNLOAD_TIMER.cancel()
            _IDLE_UNLOAD_TIMER = None


def unload_planner_model_now(model: str | None = None, base: str | None = None) -> bool:
    """Unload the active Ollama planner model immediately (keep_alive=0)."""
    cancel_planner_idle_unload()
    target_model = (model or _IDLE_UNLOAD_MODEL or "").strip()
    if not target_model:
        return False
    from sios.llm import OLLAMA_BASE, unload_ollama_model

    return unload_ollama_model(target_model, base=base or _IDLE_UNLOAD_BASE or OLLAMA_BASE)


def schedule_planner_idle_unload(
    model: str,
    *,
    base: str | None = None,
    idle_seconds: float = DEFAULT_PLANNER_IDLE_UNLOAD_S,
) -> None:
    """Reset the daemon timer that unloads the local model after inactivity."""
    global _IDLE_UNLOAD_TIMER, _IDLE_UNLOAD_MODEL, _IDLE_UNLOAD_BASE
    if not model or idle_seconds <= 0:
        return
    with _IDLE_UNLOAD_LOCK:
        if _IDLE_UNLOAD_TIMER is not None:
            _IDLE_UNLOAD_TIMER.cancel()
        _IDLE_UNLOAD_MODEL = model
        _IDLE_UNLOAD_BASE = base or ""

        def _fire() -> None:
            try:
                unload_planner_model_now(model, base=base)
            except Exception:
                pass

        timer = threading.Timer(float(idle_seconds), _fire)
        timer.daemon = True
        timer.start()
        _IDLE_UNLOAD_TIMER = timer


@dataclass
class LocalPlanResult:
    """Outcome of a free-form local-AI planning attempt."""

    plan: TaskChainPlan | None
    valid: bool
    rejection_reason: str = ""
    backend_name: str = ""
    model_name: str = ""
    latency_ms: float = 0.0
    fallback_reply: str = ""
    cache_hit: bool = False
    repaired: bool = False


def format_planner_fallback_reply() -> str:
    """Plain-English fallback when no valid local plan can be built."""
    return (
        "I couldn't turn that into a safe step-by-step plan. Here's what I can do: "
        "create or organize folders, move or rename files, set reminders and timers, "
        "open apps or files, adjust settings like Wi-Fi, volume, or dark mode, "
        "check your PC's health and storage, or undo my last action. "
        "Try asking in one or two short steps."
    )


def _extract_json_object(raw_text: str) -> Any:
    text = (raw_text or "").strip()
    if not text:
        return None
    if text.startswith("\x60\x60\x60"):
        text = re.sub(r"^\x60\x60\x60(?:json)?\s*", "", text)
        text = re.sub(r"\s*\x60\x60\x60$", "", text).strip()
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
    return None


def _clean_str(value: Any, *, max_len: int = 160) -> str | None:
    if not isinstance(value, str):
        return None
    s = re.sub(r"\s+", " ", value.strip())
    if not s or len(s) > max_len:
        return None
    if _UNSAFE_CLAUSE_RE.search(s):
        return None
    return s


def _validate_step_args(action: str, args: dict[str, Any]) -> tuple[bool, str]:
    schema = CHAIN_ACTION_SCHEMAS.get(action)
    if schema is None:
        return False, f"unknown_action:{action}"
    allowed = set(schema["required"]) | set(schema["optional"])
    for key in args:
        if key not in allowed:
            return False, f"unexpected_arg:{action}:{key}"
    for req in schema["required"]:
        val = _clean_str(args.get(req))
        if not val:
            return False, f"missing_or_invalid_arg:{action}:{req}"
    for opt in schema["optional"]:
        if opt in args and args[opt] is not None and args[opt] != "":
            if _clean_str(args.get(opt)) is None:
                return False, f"invalid_optional_arg:{action}:{opt}"
    return True, "ok"


def _step_from_validated_args(
    action: str,
    args: dict[str, Any],
    idx: int,
    *,
    home: Path,
    ctx: AssistantContext,
    last_folder: Path | None,
) -> tuple[PlanStep | None, Path | None, str]:
    if action == "chain_create_folder":
        raw_name = _clean_str(args.get("folder_name"), max_len=80)
        if not raw_name or "/" in raw_name or "\\" in raw_name or ".." in raw_name:
            return None, last_folder, "invalid_folder_name"
        folder_name = _sanitize_project_name(raw_name)
        parent_tok = _clean_str(args.get("parent"), max_len=120) if args.get("parent") else None
        if parent_tok:
            parent_tok = _canonical_folder(parent_tok)
            parent_dir = _resolve_folder_token(parent_tok, home, last_folder)
            if parent_dir is None:
                return None, last_folder, "invalid_parent_folder"
        elif ctx.focused_folder:
            parent_dir = Path(ctx.focused_folder)
        else:
            parent_dir = home / "Documents"
        target_dir = parent_dir / folder_name
        blocked, _ = is_secret_path(target_dir)
        if blocked or not _is_under_home(target_dir, home):
            return None, last_folder, "secret_or_outside_home"
        clause = f"create folder {folder_name} in {parent_dir.name}"
        step, lf = _parse_single_step(clause, idx, home=home, ctx=ctx, last_folder=last_folder)
        if step.action != "chain_create_folder":
            return None, last_folder, "step_parse_mismatch"
        return step, lf, "ok"

    if action == "chain_move_files":
        what = _clean_str(args.get("what"), max_len=60)
        dst_tok = _clean_str(args.get("dst"), max_len=120)
        src_tok = _clean_str(args.get("src"), max_len=120) if args.get("src") else None
        if not what or not dst_tok:
            return None, last_folder, "invalid_move_args"
        dst_tok = _canonical_folder(dst_tok)
        if src_tok:
            src_tok = _canonical_folder(src_tok)
        if last_folder is not None and dst_tok.strip().lower() == last_folder.name.lower():
            dst_dir = last_folder
            dst_clause_tok = "there"
        else:
            dst_dir = _resolve_folder_token(dst_tok, home, last_folder)
            dst_clause_tok = f"to {dst_tok}"
        if dst_dir is None:
            return None, last_folder, "invalid_dst_folder"
        b_dst, _ = is_secret_path(dst_dir)
        if b_dst or not _is_under_home(dst_dir, home):
            return None, last_folder, "secret_or_outside_home"
        if src_tok:
            src_dir = _resolve_folder_token(src_tok, home, last_folder)
            if src_dir is None:
                return None, last_folder, "invalid_src_folder"
            b_src, _ = is_secret_path(src_dir)
            if b_src or not _is_under_home(src_dir, home):
                return None, last_folder, "secret_or_outside_home"
            clause = f"move {what} from {src_tok} {dst_clause_tok}"
        else:
            clause = f"move {what} {dst_clause_tok}"
        step, lf = _parse_single_step(clause, idx, home=home, ctx=ctx, last_folder=last_folder)
        if step.action != "chain_move_files":
            return None, last_folder, "step_parse_mismatch"
        return step, lf, "ok"

    if action == "chain_rename_files":
        pattern = _clean_str(args.get("pattern"), max_len=80)
        if not pattern or "/" in pattern or "\\" in pattern:
            return None, last_folder, "invalid_rename_pattern"
        step, lf = _parse_single_step(f"rename these to {pattern}", idx, home=home, ctx=ctx, last_folder=last_folder)
        if step.action != "chain_rename_files":
            return None, last_folder, "step_parse_mismatch"
        return step, lf, "ok"

    if action == "chain_reminder":
        rtxt = _clean_str(args.get("text"), max_len=160)
        if not rtxt:
            return None, last_folder, "invalid_reminder_text"
        if not re.match(r"^(?:remind\s+me|set\s+(?:a\s+)?(?:reminder|timer))\b", rtxt, re.I):
            rtxt = f"remind me {rtxt}"
        step, lf = _parse_single_step(rtxt, idx, home=home, ctx=ctx, last_folder=last_folder)
        if step.action != "chain_reminder":
            return None, last_folder, "step_parse_mismatch"
        return step, lf, "ok"

    if action == "chain_delete_target":
        target = _clean_str(args.get("target"), max_len=160)
        if not target:
            return None, last_folder, "invalid_delete_target"
        cand = Path(target).expanduser() if ("/" in target or target.startswith("~")) else (home / target)
        blocked, _ = is_secret_path(cand)
        if blocked or not _is_under_home(cand, home):
            return None, last_folder, "secret_or_outside_home"
        step, lf = _parse_single_step(f"delete {target}", idx, home=home, ctx=ctx, last_folder=last_folder)
        if step.action != "chain_delete_target":
            return None, last_folder, "step_parse_mismatch"
        return step, lf, "ok"

    if action == "chain_open_target":
        target = _clean_str(args.get("target"), max_len=160)
        if not target:
            return None, last_folder, "invalid_open_target"
        blocked, _ = is_secret_path(Path(target).expanduser())
        if blocked:
            return None, last_folder, "secret_path_blocked"
        step, lf = _parse_single_step(f"open {target}", idx, home=home, ctx=ctx, last_folder=last_folder)
        if step.action != "chain_open_target":
            return None, last_folder, "step_parse_mismatch"
        return step, lf, "ok"

    if action == "chain_router_step":
        clause = _clean_str(args.get("clause"), max_len=200)
        if not clause:
            return None, last_folder, "invalid_router_clause"
        step = PlanStep(
            step_id=f"step-{idx}",
            title=clause[0].upper() + clause[1:],
            description=f"Run '{clause}' via SiOS",
            action="chain_router_step",
            mutating=True,
            reversible=False,
            target=clause,
            params={"raw": clause},
        )
        return step, last_folder, "ok"

    return None, last_folder, f"unknown_action:{action}"


def validate_proposed_chain(
    raw_output: Any,
    *,
    raw_request: str,
    home_dir: Path | str | None = None,
    context: AssistantContext | dict[str, Any] | None = None,
) -> tuple[TaskChainPlan | None, str]:
    """Strictly validate a model-proposed plan against KNOWN_CHAIN_ACTIONS & CHAIN_ACTION_SCHEMAS."""
    parsed = _extract_json_object(raw_output) if isinstance(raw_output, str) else raw_output
    if isinstance(parsed, dict):
        raw_steps = parsed.get("steps")
    elif isinstance(parsed, list):
        raw_steps = parsed
    else:
        return None, "malformed_json"

    if not isinstance(raw_steps, list) or not raw_steps:
        return None, "empty_plan"

    truncated = len(raw_steps) > MAX_CHAIN_STEPS
    bounded = raw_steps[:MAX_CHAIN_STEPS]

    home = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    ctx = sanitize_context(context) if context is not None else AssistantContext()
    last_folder: Path | None = Path(ctx.focused_folder) if ctx.focused_folder else None

    steps: list[PlanStep] = []
    for idx, item in enumerate(bounded, start=1):
        if not isinstance(item, dict):
            return None, "step_not_object"
        action = str(item.get("action") or "").strip()
        if action not in KNOWN_CHAIN_ACTIONS:
            return None, f"unknown_action:{action or 'missing'}"
        args = item.get("args")
        if not isinstance(args, dict):
            return None, f"missing_args:{action}"
        ok_args, reason = _validate_step_args(action, args)
        if not ok_args:
            return None, reason
        step, last_folder, build_reason = _step_from_validated_args(
            action,
            args,
            idx,
            home=home,
            ctx=ctx,
            last_folder=last_folder,
        )
        if step is None:
            return None, build_reason
        steps.append(step)

    if not steps:
        return None, "empty_plan"

    approval_steps = [
        s.step_id for s in steps if s.params.get("requires_native_approval") or s.action in {"chain_delete_target", "chain_open_target"}
    ]
    plan = TaskChainPlan(
        chain_id=f"aiplan-{secrets.token_hex(4)}",
        raw_text=raw_request.strip(),
        steps=steps,
        created_at=datetime.now().isoformat(timespec="seconds"),
        truncated=truncated,
        original_step_count=len(raw_steps),
        requires_native_approval_steps=approval_steps,
    )
    return plan, "ok"


def _invoke_backend_planner(
    backend: Any,
    messages: list[dict[str, str]],
    *,
    keep_alive: str = DEFAULT_PLANNER_KEEP_ALIVE,
    max_tokens: int = DEFAULT_PLANNER_NUM_PREDICT,
) -> str:
    """Call backend.complete with structured JSON schema, capped tokens, and keep_alive when supported."""
    try:
        resp = backend.complete(
            messages,
            [],
            json_mode=True,
            json_schema=PLANNER_OUTPUT_JSON_SCHEMA,
            max_tokens=max_tokens,
            keep_alive=keep_alive,
            temperature=0.0,
        )
    except TypeError:
        resp = backend.complete(messages, [])
    return str(getattr(resp, "text", "") or "")


def propose_local_ai_plan(
    text: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    context: AssistantContext | dict[str, Any] | None = None,
    ai_backend_factory: Callable[[], Any] | None = None,
    llm_fn: Callable[[str], Any] | None = None,
    timeout_s: float = DEFAULT_LOCAL_PLANNER_TIMEOUT_S,
    use_cache: bool = True,
    keep_alive: str = DEFAULT_PLANNER_KEEP_ALIVE,
    max_tokens: int = DEFAULT_PLANNER_NUM_PREDICT,
    allow_repair: bool = True,
) -> LocalPlanResult:
    """Ask the local model for a free-form TaskChainPlan and strictly validate it."""
    raw = (text or "").strip()
    if not raw:
        return LocalPlanResult(
            plan=None,
            valid=False,
            rejection_reason="empty_request",
            fallback_reply=format_planner_fallback_reply(),
        )

    if llm_fn is None and ai_backend_factory is None:
        if os.environ.get("SIOS_LOCAL_PLANNER", "1").strip().lower() in {"0", "false", "no", "off"}:
            return LocalPlanResult(
                plan=None,
                valid=False,
                rejection_reason="disabled",
                fallback_reply=format_planner_fallback_reply(),
            )
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return LocalPlanResult(
                plan=None,
                valid=False,
                rejection_reason="skipped_in_pytest",
                fallback_reply=format_planner_fallback_reply(),
            )

    t0 = time.perf_counter()
    backend_name = ""
    model_name = ""
    backend_ref: Any = None

    if has_unsafe_or_secret_tokens(raw):
        if llm_fn is None:
            cand = ai_backend_factory() if ai_backend_factory is not None else None
            if cand is None:
                from sios.llm import select_backend

                cand = select_backend()
            if not _is_local_ai_backend(cand):
                return LocalPlanResult(
                    plan=None,
                    valid=False,
                    rejection_reason="no_local_backend",
                    backend_name=str(getattr(cand, "name", "none") or "none"),
                    fallback_reply=format_planner_fallback_reply(),
                )
        return LocalPlanResult(
            plan=None,
            valid=False,
            rejection_reason="unsafe_request",
            fallback_reply=format_planner_fallback_reply(),
        )

    home_resolved = str(Path(home_dir).resolve()) if home_dir is not None else str(Path.home().resolve())
    ctx = sanitize_context(context)
    ctx_sig = f"{ctx.focused_folder}|{','.join(ctx.selected_files[:4])}"
    dialogue_ctx = format_recent_dialogue_for_prompt(base_dir) if base_dir is not None else ""
    user_prompt = raw
    if dialogue_ctx:
        user_prompt = f"Recent conversation:\n{dialogue_ctx}\n\nCurrent request: {raw}"

    # Check in-memory LRU cache (only when no active dialogue context changes meaning and not stub llm_fn)
    cache_key: tuple[str, str, str, str] | None = None
    if use_cache and not dialogue_ctx and llm_fn is None:
        if ai_backend_factory is not None:
            backend_ref = ai_backend_factory()
            if not _is_local_ai_backend(backend_ref):
                backend_name = str(getattr(backend_ref, "name", "none") or "none")
                return LocalPlanResult(
                    plan=None,
                    valid=False,
                    rejection_reason="no_local_backend",
                    backend_name=backend_name,
                    model_name="",
                    latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                    fallback_reply=format_planner_fallback_reply(),
                )
            backend_name = str(getattr(backend_ref, "name", "ollama") or "ollama")
            model_name = str(getattr(backend_ref, "model", "") or "")
        cache_key = (_normalize_cache_request(raw), home_resolved, ctx_sig, model_name or "default")
        cached_plan = _cache_get(cache_key)
        if cached_plan is not None:
            return LocalPlanResult(
                plan=cached_plan,
                valid=True,
                rejection_reason="",
                backend_name=backend_name or "cache",
                model_name=model_name or "cache",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                cache_hit=True,
            )

    def _resolve_backend() -> Any:
        nonlocal backend_ref, backend_name, model_name
        if backend_ref is not None:
            return backend_ref
        if ai_backend_factory is not None:
            backend_ref = ai_backend_factory()
        else:
            from sios.llm import select_backend

            backend_ref = select_backend()
        if not _is_local_ai_backend(backend_ref):
            backend_name = str(getattr(backend_ref, "name", "none") or "none")
            return None
        backend_name = str(getattr(backend_ref, "name", "ollama") or "ollama")
        model_name = str(getattr(backend_ref, "model", "") or "")
        return backend_ref

    def _call_once(prompt_text: str) -> Any:
        nonlocal backend_name, model_name
        if llm_fn is not None:
            backend_name = "stub"
            model_name = "stub"
            return llm_fn(prompt_text)
        backend = _resolve_backend()
        if backend is None:
            return None
        out = _invoke_backend_planner(
            backend,
            [
                {"role": "system", "content": _PLANNER_SYSTEM_PROMPT},
                {"role": "user", "content": prompt_text},
            ],
            keep_alive=keep_alive,
            max_tokens=max_tokens,
        )
        if backend_name == "ollama" and model_name:
            schedule_planner_idle_unload(model_name, base=getattr(backend, "base", None))
        return out

    completed, raw_out = _run_with_timeout(lambda: _call_once(user_prompt), timeout_s)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    if not completed:
        return LocalPlanResult(
            plan=None,
            valid=False,
            rejection_reason="timeout",
            backend_name=backend_name,
            model_name=model_name,
            latency_ms=elapsed_ms,
            fallback_reply=format_planner_fallback_reply(),
        )
    if raw_out is None:
        return LocalPlanResult(
            plan=None,
            valid=False,
            rejection_reason="no_local_backend",
            backend_name=backend_name,
            model_name=model_name,
            latency_ms=elapsed_ms,
            fallback_reply=format_planner_fallback_reply(),
        )

    plan, reason = validate_proposed_chain(
        raw_out,
        raw_request=raw,
        home_dir=home_dir,
        context=context,
    )
    repaired = False
    if plan is None and allow_repair and reason not in _NON_REPAIRABLE_REASONS:
        remaining = max(2.0, timeout_s - (time.perf_counter() - t0))
        repair_prompt = (
            f"Previous JSON plan was rejected ({reason}). "
            f"Fix it and return ONLY valid JSON matching the allowed actions and exact args for: {raw}"
        )
        rep_ok, rep_out = _run_with_timeout(lambda: _call_once(repair_prompt), remaining)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if rep_ok and rep_out is not None:
            plan, reason = validate_proposed_chain(
                rep_out,
                raw_request=raw,
                home_dir=home_dir,
                context=context,
            )
            if plan is not None:
                repaired = True

    if plan is None:
        return LocalPlanResult(
            plan=None,
            valid=False,
            rejection_reason=reason,
            backend_name=backend_name,
            model_name=model_name,
            latency_ms=elapsed_ms,
            fallback_reply=format_planner_fallback_reply(),
        )

    if use_cache and not dialogue_ctx and llm_fn is None:
        eff_key = (_normalize_cache_request(raw), home_resolved, ctx_sig, model_name or "default")
        _cache_put(eff_key, plan)

    return LocalPlanResult(
        plan=plan,
        valid=True,
        rejection_reason="",
        backend_name=backend_name,
        model_name=model_name,
        latency_ms=elapsed_ms,
        cache_hit=False,
        repaired=repaired,
    )
