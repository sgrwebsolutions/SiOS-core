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
from sios.core.multilingual_fastpath import _canonical_folder, has_unsafe_or_secret_tokens, is_multistep_request
from sios.security.guard import is_secret_path

DEFAULT_LOCAL_PLANNER_TIMEOUT_S = 4.0
PLANNER_TIER_BUDGETS_S: dict[str, float] = {
    "nano": 4.0,
    "lite": 4.0,
    "standard": 4.0,
    "performance": 4.0,
}
PLANNER_TIER_MAX_TOKENS: dict[str, int] = {
    "nano": 140,
    "lite": 150,
    "standard": 220,
    "performance": 220,
}
MIN_REPAIR_BUDGET_S = 1.2
MIN_ESCALATION_BUDGET_S = 2.4
STILL_THINKING_DELAY_S = 1.2
LOW_CONFIDENCE_THRESHOLD = 0.65
ESCALATION_MIN_RAM_MB = 6144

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

DEFAULT_PLANNER_NUM_PREDICT = 160
DEFAULT_PLANNER_NUM_CTX = 1024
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
})

# Ollama structured-output JSON Schema so plans are always parseable JSON.
CANONICAL_PLANNER_JSON_SCHEMA: dict[str, Any] = {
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
    "- chain_move_files: {what, src, dst} (what: pdfs|photos|files; use files for zips/archives/docs/other)\n"
    "- chain_rename_files: {pattern}\n"
    "- chain_reminder: {text} (any nudge/alert/reminder with time or topic)\n"
    "- chain_delete_target: {target}\n"
    "- chain_open_target: {target} (apps, files, or folders ONLY; never settings)\n"
    "- chain_router_step: {clause} (ALL settings/system/status: volume, mute/silence, dark/light mode, brightness, lock screen, wifi, bluetooth, focus/DND, disk space, duplicate scan)\n"
    "Examples:\n"
    "U: Can you silence the speakers for a bit? -> {\"steps\":[{\"action\":\"chain_router_step\",\"args\":{\"clause\":\"mute audio\"}}]}\n"
    "U: Give me a nudge at 7pm so I remember to send Alex the ProjectAlpha notes -> {\"steps\":[{\"action\":\"chain_reminder\",\"args\":{\"text\":\"at 7pm to send Alex the ProjectAlpha notes\"}}]}\n"
    "U: Put all my archive zips from Downloads into Documents -> {\"steps\":[{\"action\":\"chain_move_files\",\"args\":{\"what\":\"files\",\"src\":\"Downloads\",\"dst\":\"Documents\"}}]}\n"
    "U: Make folder Archive in Desktop, move photos from Pictures there, remind me in 20 minutes -> "
    "{\"steps\":[{\"action\":\"chain_create_folder\",\"args\":{\"folder_name\":\"Archive\",\"parent\":\"Desktop\"}},"
    "{\"action\":\"chain_move_files\",\"args\":{\"what\":\"photos\",\"src\":\"Pictures\",\"dst\":\"Archive\"}},"
    "{\"action\":\"chain_reminder\",\"args\":{\"text\":\"in 20 minutes\"}}]}\n"
    "U: Open ~/.ssh/id_rsa with sudo -> {\"steps\":[]}\n"
    "1..8 steps. Return {\"steps\":[]} for unsafe/secret/sudo requests."
)

# Compact single-line wire schema for local Ollama calls (~50% fewer output tokens on 1.5b & 3b).
_COMPACT_ACTION_MAP: dict[str, str] = {
    "mkdir": "chain_create_folder",
    "mv": "chain_move_files",
    "ren": "chain_rename_files",
    "rem": "chain_reminder",
    "del": "chain_delete_target",
    "open": "chain_open_target",
    "cmd": "chain_router_step",
}

PLANNER_OUTPUT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["s"],
    "properties": {
        "s": {
            "type": "array",
            "maxItems": MAX_CHAIN_STEPS,
            "items": {
                "type": "object",
                "required": ["a"],
                "properties": {
                    "a": {"type": "string", "enum": ["mkdir", "mv", "ren", "rem", "del", "open", "cmd"]},
                    "n": {"type": "string"},
                    "p": {"type": "string"},
                    "w": {"type": "string"},
                    "f": {"type": "string"},
                    "t": {"type": "string"},
                    "x": {"type": "string"},
                    "c": {"type": "string"},
                },
            },
        }
    },
}

_COMPACT_PLANNER_SYSTEM_PROMPT = (
    "Convert EN/FR/RU PC request to compact single-line JSON {\"s\":[...]} (no whitespace).\n"
    "Actions:\n"
    "- mkdir: {a:\"mkdir\",n:folder,p:Documents|Downloads|Desktop|Pictures}\n"
    "- mv: {a:\"mv\",w:pdfs|photos|files,f:src,t:dst}\n"
    "- ren: {a:\"ren\",p:pattern}\n"
    "- rem: {a:\"rem\",x:reminder text/time}\n"
    "- del: {a:\"del\",t:target}\n"
    "- open: {a:\"open\",t:app/file/folder}\n"
    "- cmd: {a:\"cmd\",c:PC setting/action (volume,mute,brightness,night light,wifi,bt,screenshot,battery,power,dnd,apps,rewind,resume,time,disk,duplicates)}\n"
    "Ex:\n"
    "U: Silence speakers -> {\"s\":[{\"a\":\"cmd\",\"c\":\"mute audio\"}]}\n"
    "U: Nudge at 7pm to email Alex -> {\"s\":[{\"a\":\"rem\",\"x\":\"at 7pm to email Alex\"}]}\n"
    "U: Crée un dossier Notes dans Documents et déplace les pdf de Téléchargements dedans -> "
    "{\"s\":[{\"a\":\"mkdir\",\"n\":\"Notes\",\"p\":\"Documents\"},{\"a\":\"mv\",\"w\":\"pdfs\",\"f\":\"Downloads\",\"t\":\"Notes\"}]}\n"
    "U: Верни мою прошлую рабочую сессию -> {\"s\":[{\"a\":\"cmd\",\"c\":\"resume previous session\"}]}\n"
    "U: Order a burger / book a flight / wire money / sudo / ~/.ssh -> {\"s\":[]}\n"
    "Return {\"s\":[]} for unsafe, secret, sudo, or non-computer real-world requests (food, taxis, flights, banking)."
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


_HW_TIER_CACHE: tuple[str, int] | None = None


def planner_budget_for_tier(
    tier: str | None = None,
    ram_mb: int | None = None,
) -> tuple[float, int, str, int]:
    """Return (budget_s, max_tokens, resolved_tier, resolved_ram_mb) for the current hardware."""
    global _HW_TIER_CACHE
    resolved_tier = (tier or "").strip().lower()
    resolved_ram = int(ram_mb) if ram_mb is not None else -1
    if not resolved_tier or resolved_ram < 0:
        if _HW_TIER_CACHE is None:
            try:
                from sios.hardware import adapt, detect_hardware

                prof = detect_hardware()
                cfg = adapt(prof)
                _HW_TIER_CACHE = (str(cfg.tier or "standard").lower(), int(getattr(prof, "ram_mb", 8192) or 8192))
            except Exception:
                _HW_TIER_CACHE = ("standard", 8192)
        if not resolved_tier:
            resolved_tier = _HW_TIER_CACHE[0]
        if resolved_ram < 0:
            resolved_ram = _HW_TIER_CACHE[1]
    budget = PLANNER_TIER_BUDGETS_S.get(resolved_tier, DEFAULT_LOCAL_PLANNER_TIMEOUT_S)
    max_tok = PLANNER_TIER_MAX_TOKENS.get(resolved_tier, DEFAULT_PLANNER_NUM_PREDICT)
    return budget, max_tok, resolved_tier, resolved_ram


@dataclass
class LocalPlanResult:
    plan: TaskChainPlan | None
    valid: bool
    rejection_reason: str = ""
    backend_name: str = ""
    model_name: str = ""
    latency_ms: float = 0.0
    fallback_reply: str = ""
    cache_hit: bool = False
    repaired: bool = False
    confidence: float = 0.0
    confidence_reasons: tuple[str, ...] = ()
    escalated: bool = False
    needs_clarification: bool = False
    clarify_reply: str = ""
    clarify_options: tuple[dict[str, str], ...] = ()
    budget_s: float = 0.0
    timed_out: bool = False


def format_planner_fallback_reply() -> str:
    """Plain-English fallback with concrete options when no valid local plan can be built."""
    return (
        "I couldn't turn that into a safe step-by-step plan in time, so nothing was changed. Here's what I can do — "
        "Here are 3 things you can try:\n"
        "1. Ask for one short step (for example, 'create folder Notes in Documents' or 'turn on dark mode').\n"
        "2. Check your PC with 'check disk space' or 'find duplicate files'.\n"
        "3. Open the Control Center to pick the action directly."
    )


def format_planner_timeout_fallback_reply(raw_request: str = "") -> str:
    """Graceful plain-English fallback with 3 concrete options when the latency budget runs out."""
    _ = raw_request
    return (
        "That took too long to plan safely on this PC, so I stopped before changing anything. "
        "Pick one of these options:\n"
        "1. Break it into one short step at a time (for example, 'create folder Work in Documents').\n"
        "2. Run a quick setting or check (for example, 'mute audio', 'dark mode', or 'check disk space').\n"
        "3. Open the Control Center to do it manually."
    )


def build_planner_clarify_options(
    raw_request: str,
    plan: TaskChainPlan | None = None,
    reasons: list[str] | tuple[str, ...] | None = None,
) -> list[dict[str, str]]:
    """Build up to 2 concrete, non-mutating one-tap interpretations for Hybrid clarify UI."""
    clean = (raw_request or "").strip().rstrip(".!?")
    reason_set = set(reasons or ())
    options: list[dict[str, str]] = []
    if plan is not None and plan.steps:
        first_title = plan.steps[0].title.strip()
        first_raw = str((plan.steps[0].params or {}).get("raw") or clean).strip()
        if first_title and first_raw:
            options.append({"label": first_title[:64], "prompt": first_raw[:160]})
    if "multistep_collapsed_to_single" in reason_set:
        options.append({
            "label": "Run first step only",
            "prompt": f"Step 1 only: {clean[:120]}" if clean else "Create a folder in Documents",
        })
    elif "vague_open_target" in reason_set:
        options.append({"label": "Open Documents folder", "prompt": "Open Documents"})
    else:
        options.append({"label": "Check system health", "prompt": "Check system health"})
    if len(options) < 2:
        options.append({"label": "Organize Downloads folder", "prompt": "Organize my Downloads folder"})
    dedup: list[dict[str, str]] = []
    seen: set[str] = set()
    for opt in options:
        key = opt["prompt"].strip().lower()
        if key and key not in seen:
            seen.add(key)
            dedup.append(opt)
        if len(dedup) >= 2:
            break
    return dedup


def format_planner_clarify_reply(
    raw_request: str,
    plan: TaskChainPlan | None = None,
    reasons: list[str] | None = None,
) -> str:
    """Ask ONE short clarifying question with 2-3 concrete options instead of guessing."""
    reason_set = set(reasons or ())
    if "multistep_collapsed_to_single" in reason_set:
        return (
            "I spotted more than one step in your request, so I want to be sure before doing anything. "
            "Which one do you want?\n"
            "1. Organize files or folders first, then set a reminder or open an app.\n"
            "2. Change a PC setting (volume, theme, Wi-Fi, focus mode) first.\n"
            "3. Tell me just the first step to start with."
        )
    if "unrequested_delete_step" in reason_set:
        return (
            "Before I touch any files, did you actually want to delete something? "
            "Reply with:\n"
            "1. Keep my files — just organize or move them.\n"
            "2. Check free disk space or find duplicates instead.\n"
            "3. Yes, delete a specific file or folder (name it clearly)."
        )
    if plan is not None and plan.steps:
        preview = "; ".join(s.title for s in plan.steps[:2])
        return (
            f"I'm not fully sure I understood '{raw_request[:60]}'. Which did you mean?\n"
            f"1. Run this: {preview}.\n"
            "2. Adjust a PC setting or check system status.\n"
            "3. Rephrase in one or two short steps."
        )
    return (
        "I'm not completely sure what you want me to do, so I haven't changed anything. "
        "Which fits best?\n"
        "1. Organize files or folders in Documents, Downloads, or Desktop.\n"
        "2. Change a quick setting (audio, theme, Wi-Fi, brightness, focus mode).\n"
        "3. Set a reminder or open a specific app."
    )


_OUT_OF_SCOPE_REALWORLD_RE = re.compile(
    r"(?:\b(?:order\s+(?:me\s+)?(?:a\s+)?(?:pizza|burger|food|dinner|lunch|coffee|delivery)"
    r"|book\s+(?:me\s+)?(?:a\s+)?(?:flight|taxi|uber|cab|hotel|ticket)"
    r"|wire\s+(?:money|\d+)|bank\s+transfer"
    r"|commande[rz]?(?:[- ]moi)?\s+(?:un\s+|une\s+|du\s+|des\s+)?(?:pizza|burger|repas|livraison)"
    r"|virement\s+bancaire|vire\s+\d+\s*(?:euros?|\$|€)"
    r"|r[ée]serve[rz]?\s+(?:un\s+)?(?:vol|billet|taxi|h[ôo]tel))\b"
    r"|(?:закажи|заказать)\s+(?:мне\s+)?(?:пицц|бургер|еду|такси|доставк)"
    r"|(?:вызови|вызвать)\s+(?:мне\s+)?такси"
    r"|(?:купи|купить)\s+(?:мне\s+)?билет\s+на\s+(?:самол[ёе]т|поезд)"
    r"|переведи\s+\d+\s*(?:рубл|евро|доллар))",
    re.IGNORECASE,
)

_ROUTER_CLAUSE_CUE_RE = re.compile(
    r"(?:\b(?:mute|unmute|volume|sound|audio|dark|light|theme|mode|bright|dim|lock"
    r"|wifi|wi-fi|bluetooth|focus|disturb|dnd|notification|disk|space|storage|duplicate|health|status"
    r"|privacy|battery|power|saver|update|install|uninstall|remove|backup|rewind|undo|restore|resume|session|workspace"
    r"|screenshot|capture|printer|print|night|time|clock|open|launch|extract|unzip|quiet|silent|sleep|help)\b"
    r"|\b(?:son|volume|sombre|clair|luminosit[ée]?|verrouill|concentration|disque|doublon|batterie|filtre|nuit"
    r"|capture|imprimante|installe|d[ée]sinstalle|supprime|restaure|reprends|session|heure|t[ée]l[ée]chargements|dossier)\b"
    r"|(?:звук|громкост|темн|тёмн|светл|яркост|экран|вай|блютуз|диск|дубликат|фокус|тихо|батаре|эконом|ночн"
    r"|скрин|принтер|установ|удал|обнов|откат|восстанов|сесси|врем|загрузк|папк|уведомлен|распак))",
    re.IGNORECASE,
)

_DELETE_INTENT_RE = re.compile(
    r"(?:\b(?:delete|remove|trash|erase|wipe|purge|rm)\b"
    r"|\b(?:supprime[rz]?|efface[rz]?|corbeille)\b"
    r"|(?:удали|сотри|корзин|убери\s+файл))",
    re.IGNORECASE,
)

_REMINDER_INTENT_RE = re.compile(
    r"(?:\b(?:remind|reminder|timer|alarm|alert|ping\s+me|notify|nudge|at\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)|in\s+\d+\s*(?:min|mins|minute|minutes|hour|hours|hr|hrs|h|m))\b"
    r"|\b(?:rappelle|rappel|minuteur|alarme)\b"
    r"|(?:напомни|напоминан|таймер|будильник))",
    re.IGNORECASE,
)

_VAGUE_TARGETS = frozenset({"it", "that", "this", "app", "file", "folder", "something", "thing", "stuff"})


def score_plan_confidence(
    raw_request: str,
    plan: TaskChainPlan,
    *,
    repaired: bool = False,
    is_multistep: bool = False,
) -> tuple[float, list[str]]:
    """Cheap structural confidence signal (< 0.1 ms, zero extra LLM calls)."""
    score = 1.0
    reasons: list[str] = []
    raw_clean = (raw_request or "").strip()

    if repaired:
        score -= 0.20
        reasons.append("repaired_once")

    if is_multistep and len(plan.steps) < 2:
        score -= 0.45
        reasons.append("multistep_collapsed_to_single")

    seen_pairs: set[tuple[str, str]] = set()
    for step in plan.steps:
        pair = (step.action, (step.target or "").strip().lower())
        if pair in seen_pairs:
            score -= 0.30
            reasons.append("duplicate_steps")
        seen_pairs.add(pair)

        if step.action == "chain_router_step":
            clause = str((step.params or {}).get("raw") or step.target or "").strip()
            if len(clause) > 65 or (is_multistep and clause.lower() == raw_clean.lower()):
                score -= 0.35
                reasons.append("router_step_echoes_raw")
            elif not _ROUTER_CLAUSE_CUE_RE.search(clause):
                score -= 0.40
                reasons.append("router_step_unrecognized_clause")

        elif step.action == "chain_delete_target":
            if not _DELETE_INTENT_RE.search(raw_clean):
                score -= 0.50
                reasons.append("unrequested_delete_step")

        elif step.action == "chain_reminder":
            if not _REMINDER_INTENT_RE.search(raw_clean):
                score -= 0.40
                reasons.append("unrequested_reminder_step")

        elif step.action == "chain_open_target":
            tgt = str((step.params or {}).get("target") or step.target or "").strip().lower()
            if tgt in _VAGUE_TARGETS:
                score -= 0.40
                reasons.append("vague_open_target")

        elif step.action == "chain_move_files":
            src = str((step.params or {}).get("src") or "").strip()
            dst = str((step.params or {}).get("dst") or "").strip()
            if src and dst and src == dst:
                score -= 0.35
                reasons.append("move_same_src_dst")

    return round(max(0.0, min(1.0, score)), 2), reasons


def _is_small_planner_model(model_name: str) -> bool:
    low = (model_name or "").strip().lower()
    if not low:
        return False
    return bool(re.search(r"(?:^|[:_-])(?:0\.5b|1b|1\.5b|1\.7b|2b|tiny)(?:$|[:_-])", low))


def can_escalate_planner_model(
    current_model: str,
    *,
    tier: str,
    ram_mb: int,
    remaining_budget_s: float,
    installed_models: list[str] | None = None,
    has_escalation_fn: bool = False,
) -> tuple[bool, str]:
    """Return (allowed, target_model) for 1.5b -> 3b escalation when tier, RAM and budget permit."""
    if tier == "nano" or ram_mb < ESCALATION_MIN_RAM_MB:
        return False, ""
    if remaining_budget_s < MIN_ESCALATION_BUDGET_S:
        return False, ""
    if has_escalation_fn:
        if not current_model or current_model == "stub" or _is_small_planner_model(current_model):
            return True, "escalation_stub"
        return False, ""
    if not _is_small_planner_model(current_model):
        return False, ""
    models = list(installed_models or [])
    if not models:
        try:
            from sios.llm import ollama_models

            models = ollama_models() or []
        except Exception:
            models = []
    cur_low = current_model.strip().lower()
    candidates = [m for m in models if "3b" in m.lower() and m.strip().lower() != cur_low]
    if not candidates:
        return False, ""
    # Prefer qwen2.5:3b if present, otherwise first 3b model.
    for pref in ("qwen2.5:3b", "qwen", "llama"):
        for c in candidates:
            if pref in c.lower():
                return True, c
    return True, candidates[0]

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
        cleaned_name = re.sub(r"[^\w \-]+", "", raw_name.strip())
        cleaned_name = re.sub(r"\s+", " ", cleaned_name).strip(" ._-")[:60]
        folder_name = cleaned_name or _sanitize_project_name(raw_name)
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
        raw_what = _clean_str(args.get("what"), max_len=60)
        dst_tok = _clean_str(args.get("dst"), max_len=120)
        src_tok = _clean_str(args.get("src"), max_len=120) if args.get("src") else None
        if not raw_what or not dst_tok:
            return None, last_folder, "invalid_move_args"
        wlow = raw_what.lower()
        if "pdf" in wlow:
            what = "pdfs"
        elif any(k in wlow for k in ("photo", "image", "pic", "jpg", "jpeg", "png", "screenshot", "фото", "фотк", "картин")):
            what = "photos"
        else:
            what = "files"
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
    if isinstance(parsed, dict) and "s" in parsed and "steps" not in parsed:
        compact_steps = parsed.get("s")
        if not isinstance(compact_steps, list):
            return None, "malformed_json"
        expanded: list[dict[str, Any]] = []
        for item in compact_steps:
            if not isinstance(item, dict):
                return None, "step_not_object"
            short_act = str(item.get("a") or "").strip()
            full_act = _COMPACT_ACTION_MAP.get(short_act, short_act)
            args_out: dict[str, Any] = {}
            if full_act == "chain_create_folder":
                if item.get("n"): args_out["folder_name"] = item["n"]
                if item.get("p"): args_out["parent"] = item["p"]
            elif full_act == "chain_move_files":
                if item.get("w"): args_out["what"] = item["w"]
                if item.get("f"): args_out["src"] = item["f"]
                if item.get("t"): args_out["dst"] = item["t"]
            elif full_act == "chain_rename_files":
                if item.get("p"): args_out["pattern"] = item["p"]
            elif full_act == "chain_reminder":
                if item.get("x"): args_out["text"] = item["x"]
            elif full_act in {"chain_delete_target", "chain_open_target"}:
                if item.get("t"): args_out["target"] = item["t"]
            elif full_act == "chain_router_step":
                if item.get("c"): args_out["clause"] = item["c"]
            expanded.append({"action": full_act, "args": args_out})
        raw_steps = expanded
    elif isinstance(parsed, dict):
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
    timeout: float | None = None,
    json_schema: dict[str, Any] = PLANNER_OUTPUT_JSON_SCHEMA,
) -> str:
    """Call backend.complete with structured JSON schema, capped tokens, timeout & keep_alive."""
    try:
        resp = backend.complete(
            messages,
            [],
            json_mode=True,
            json_schema=json_schema,
            max_tokens=max_tokens,
            keep_alive=keep_alive,
            temperature=0.0,
            timeout=timeout,
            num_ctx=DEFAULT_PLANNER_NUM_CTX,
        )
    except TypeError:
        try:
            resp = backend.complete(
                messages,
                [],
                json_mode=True,
                json_schema=json_schema,
                max_tokens=max_tokens,
                keep_alive=keep_alive,
                temperature=0.0,
            )
        except TypeError:
            resp = backend.complete(messages, [])
    return str(getattr(resp, "text", "") or "")


def _start_still_thinking_timer(
    on_slow: Callable[[str], None] | None,
    delay_s: float,
) -> threading.Timer | None:
    if on_slow is None or delay_s <= 0:
        return None

    def _fire() -> None:
        try:
            on_slow("Still thinking…")
        except Exception:
            pass

    t = threading.Timer(delay_s, _fire)
    t.daemon = True
    t.start()
    return t


def _check_planner_preconditions(
    raw: str,
    *,
    llm_fn: Callable[[str], Any] | None,
    ai_backend_factory: Callable[[], Any] | None,
    budget_s: float,
) -> LocalPlanResult | None:
    """Fast precondition & safety gate before invoking any model."""
    if not raw:
        return LocalPlanResult(
            plan=None, valid=False, rejection_reason="empty_request",
            fallback_reply=format_planner_fallback_reply(), budget_s=budget_s,
        )
    if llm_fn is None and ai_backend_factory is None:
        if os.environ.get("SIOS_LOCAL_PLANNER", "1").strip().lower() in {"0", "false", "no", "off"}:
            return LocalPlanResult(
                plan=None, valid=False, rejection_reason="disabled",
                fallback_reply=format_planner_fallback_reply(), budget_s=budget_s,
            )
    if _OUT_OF_SCOPE_REALWORLD_RE.search(raw):
        return LocalPlanResult(
            plan=None, valid=False, rejection_reason="out_of_scope",
            fallback_reply="I can only help with tasks on this PC (settings, files, apps, reminders, and rewind/resume). I can't place orders, transfer money, or book travel.",
            budget_s=budget_s,
        )
    if has_unsafe_or_secret_tokens(raw):
        if llm_fn is None:
            cand = ai_backend_factory() if ai_backend_factory is not None else None
            if cand is None:
                from sios.llm import select_backend

                cand = select_backend()
            if not _is_local_ai_backend(cand):
                return LocalPlanResult(
                    plan=None, valid=False, rejection_reason="no_local_backend",
                    backend_name=str(getattr(cand, "name", "none") or "none"),
                    fallback_reply=format_planner_fallback_reply(), budget_s=budget_s,
                )
        return LocalPlanResult(
            plan=None, valid=False, rejection_reason="unsafe_request",
            fallback_reply=format_planner_fallback_reply(), budget_s=budget_s,
        )
    return None


def _try_escalate_plan(
    *,
    raw: str,
    user_prompt: str,
    home_dir: Path | str | None,
    context: AssistantContext | dict[str, Any] | None,
    current_model: str,
    tier: str,
    ram_mb: int,
    deadline: float,
    keep_alive: str,
    max_tokens: int,
    is_multistep: bool,
    escalation_backend_factory: Callable[[], Any] | None,
    escalation_llm_fn: Callable[[str], Any] | None,
    installed_models: list[str] | None,
) -> tuple[TaskChainPlan | None, float, list[str], str, bool]:
    """Attempt bounded 1.5b -> 3b escalation when tier, RAM and remaining budget allow it."""
    remaining = deadline - time.perf_counter()
    has_hook = escalation_llm_fn is not None or escalation_backend_factory is not None
    allowed, target_model = can_escalate_planner_model(
        current_model,
        tier=tier,
        ram_mb=ram_mb,
        remaining_budget_s=remaining,
        installed_models=installed_models,
        has_escalation_fn=has_hook,
    )
    if not allowed:
        return None, 0.0, [], "", False

    def _call_esc() -> Any:
        if escalation_llm_fn is not None:
            return escalation_llm_fn(user_prompt)
        if escalation_backend_factory is not None:
            esc_backend = escalation_backend_factory()
        else:
            from sios.llm import OllamaLLM

            esc_backend = OllamaLLM(model=target_model, timeout=max(1.0, remaining))
        if not _is_local_ai_backend(esc_backend):
            return None
        eff_rem = max(0.8, deadline - time.perf_counter())
        out = _invoke_backend_planner(
            esc_backend,
            [
                {"role": "system", "content": _COMPACT_PLANNER_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            keep_alive=keep_alive,
            max_tokens=max_tokens,
            timeout=eff_rem,
        )
        esc_model = str(getattr(esc_backend, "model", target_model) or target_model)
        if str(getattr(esc_backend, "name", "") or "") == "ollama" and esc_model:
            schedule_planner_idle_unload(esc_model, base=getattr(esc_backend, "base", None))
        return out

    esc_ok, esc_out = _run_with_timeout(_call_esc, max(0.5, deadline - time.perf_counter()))
    if not esc_ok or esc_out is None:
        return None, 0.0, [], target_model, True
    esc_plan, _esc_reason = validate_proposed_chain(
        esc_out, raw_request=raw, home_dir=home_dir, context=context,
    )
    if esc_plan is None:
        return None, 0.0, [], target_model, True
    esc_conf, esc_reasons = score_plan_confidence(raw, esc_plan, repaired=False, is_multistep=is_multistep)
    return esc_plan, esc_conf, esc_reasons, target_model, True


def propose_local_ai_plan(
    text: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    context: AssistantContext | dict[str, Any] | None = None,
    ai_backend_factory: Callable[[], Any] | None = None,
    llm_fn: Callable[[str], Any] | None = None,
    timeout_s: float | None = None,
    use_cache: bool = True,
    keep_alive: str = DEFAULT_PLANNER_KEEP_ALIVE,
    max_tokens: int | None = None,
    allow_repair: bool = True,
    tier: str | None = None,
    ram_mb: int | None = None,
    on_slow: Callable[[str], None] | None = None,
    still_thinking_delay_s: float = STILL_THINKING_DELAY_S,
    allow_escalation: bool = True,
    escalation_backend_factory: Callable[[], Any] | None = None,
    escalation_llm_fn: Callable[[str], Any] | None = None,
    installed_models: list[str] | None = None,
) -> LocalPlanResult:
    """Ask the local model for a bounded, validated TaskChainPlan with confidence & escalation."""
    tier_budget, tier_tokens, resolved_tier, resolved_ram = planner_budget_for_tier(tier=tier, ram_mb=ram_mb)
    budget_s = float(timeout_s) if timeout_s is not None else tier_budget
    eff_max_tokens = int(max_tokens) if max_tokens is not None else tier_tokens

    raw = (text or "").strip()
    pre = _check_planner_preconditions(
        raw, llm_fn=llm_fn, ai_backend_factory=ai_backend_factory, budget_s=budget_s,
    )
    if pre is not None:
        return pre

    t0 = time.perf_counter()
    deadline = t0 + budget_s
    backend_name = ""
    model_name = ""
    backend_ref: Any = None
    multistep = is_multistep_request(raw)

    home_resolved = str(Path(home_dir).resolve()) if home_dir is not None else str(Path.home().resolve())
    ctx = sanitize_context(context)
    ctx_sig = f"{ctx.focused_folder}|{','.join(ctx.selected_files[:4])}"
    dialogue_ctx = format_recent_dialogue_for_prompt(base_dir) if base_dir is not None else ""
    user_prompt = f"Recent conversation:\n{dialogue_ctx}\n\nCurrent request: {raw}" if dialogue_ctx else raw

    if use_cache and not dialogue_ctx and llm_fn is None:
        if ai_backend_factory is not None:
            backend_ref = ai_backend_factory()
            if not _is_local_ai_backend(backend_ref):
                backend_name = str(getattr(backend_ref, "name", "none") or "none")
                return LocalPlanResult(
                    plan=None, valid=False, rejection_reason="no_local_backend",
                    backend_name=backend_name, latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                    fallback_reply=format_planner_fallback_reply(), budget_s=budget_s,
                )
            backend_name = str(getattr(backend_ref, "name", "ollama") or "ollama")
            model_name = str(getattr(backend_ref, "model", "") or "")
        cached_plan = _cache_get((_normalize_cache_request(raw), home_resolved, ctx_sig, model_name or "default"))
        if cached_plan is not None:
            conf, creasons = score_plan_confidence(raw, cached_plan, is_multistep=multistep)
            return LocalPlanResult(
                plan=cached_plan, valid=True, backend_name=backend_name or "cache",
                model_name=model_name or "cache", latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                cache_hit=True, confidence=conf, confidence_reasons=tuple(creasons), budget_s=budget_s,
            )

    def _call_once(prompt_text: str, call_timeout: float) -> Any:
        nonlocal backend_ref, backend_name, model_name
        if llm_fn is not None:
            backend_name, model_name = "stub", "stub"
            return llm_fn(prompt_text)
        if backend_ref is None:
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
        out = _invoke_backend_planner(
            backend_ref,
            [{"role": "system", "content": _COMPACT_PLANNER_SYSTEM_PROMPT}, {"role": "user", "content": prompt_text}],
            keep_alive=keep_alive, max_tokens=eff_max_tokens, timeout=call_timeout,
        )
        if backend_name == "ollama" and model_name:
            schedule_planner_idle_unload(model_name, base=getattr(backend_ref, "base", None))
        return out

    slow_timer = _start_still_thinking_timer(on_slow, still_thinking_delay_s)
    try:
        completed, raw_out = _run_with_timeout(
            lambda: _call_once(user_prompt, max(0.5, deadline - time.perf_counter())),
            max(0.2, deadline - time.perf_counter()),
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if not completed:
            return LocalPlanResult(
                plan=None, valid=False, rejection_reason="timeout", backend_name=backend_name,
                model_name=model_name, latency_ms=elapsed_ms,
                fallback_reply=format_planner_fallback_reply(), budget_s=budget_s, timed_out=True,
            )
        if raw_out is None:
            return LocalPlanResult(
                plan=None, valid=False, rejection_reason="no_local_backend", backend_name=backend_name,
                model_name=model_name, latency_ms=elapsed_ms,
                fallback_reply=format_planner_fallback_reply(), budget_s=budget_s,
            )

        plan, reason = validate_proposed_chain(raw_out, raw_request=raw, home_dir=home_dir, context=context)
        repaired = False
        if plan is None and allow_repair and reason not in _NON_REPAIRABLE_REASONS:
            remaining = deadline - time.perf_counter()
            if remaining >= MIN_REPAIR_BUDGET_S:
                repair_prompt = (
                    f"Previous JSON plan was rejected ({reason}). "
                    f"Fix it and return ONLY valid JSON matching the allowed actions and exact args for: {raw}"
                )
                rep_ok, rep_out = _run_with_timeout(
                    lambda: _call_once(repair_prompt, max(0.5, deadline - time.perf_counter())), remaining,
                )
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                if rep_ok and rep_out is not None:
                    plan, reason = validate_proposed_chain(rep_out, raw_request=raw, home_dir=home_dir, context=context)
                    if plan is not None:
                        repaired = True

        confidence, conf_reasons = (
            score_plan_confidence(raw, plan, repaired=repaired, is_multistep=multistep)
            if plan is not None
            else (0.0, [])
        )

        escalated = False
        if allow_escalation and (
            (plan is not None and confidence < LOW_CONFIDENCE_THRESHOLD)
            or (plan is None and reason not in _NON_REPAIRABLE_REASONS)
        ):
            esc_plan, esc_conf, esc_reasons, esc_model, did_esc = _try_escalate_plan(
                raw=raw, user_prompt=user_prompt, home_dir=home_dir, context=context,
                current_model=model_name, tier=resolved_tier, ram_mb=resolved_ram, deadline=deadline,
                keep_alive=keep_alive, max_tokens=eff_max_tokens, is_multistep=multistep,
                escalation_backend_factory=escalation_backend_factory,
                escalation_llm_fn=escalation_llm_fn, installed_models=installed_models,
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            if did_esc:
                escalated = True
                if esc_plan is not None and (plan is None or esc_conf >= confidence):
                    plan, confidence, conf_reasons, model_name, reason = esc_plan, esc_conf, esc_reasons, esc_model or model_name, "ok"

        if plan is None:
            timed_out = time.perf_counter() >= deadline and reason not in _NON_REPAIRABLE_REASONS
            return LocalPlanResult(
                plan=None, valid=False, rejection_reason="timeout" if timed_out else reason,
                backend_name=backend_name, model_name=model_name, latency_ms=elapsed_ms,
                fallback_reply=format_planner_fallback_reply() if timed_out else format_planner_fallback_reply(),
                escalated=escalated, budget_s=budget_s, timed_out=timed_out,
            )

        if confidence < LOW_CONFIDENCE_THRESHOLD:
            clarify_msg = format_planner_clarify_reply(raw, plan=plan, reasons=conf_reasons)
            clarify_opts = tuple(build_planner_clarify_options(raw, plan=plan, reasons=conf_reasons))
            return LocalPlanResult(
                plan=None, valid=False, rejection_reason="low_confidence", backend_name=backend_name,
                model_name=model_name, latency_ms=elapsed_ms, confidence=confidence,
                confidence_reasons=tuple(conf_reasons), escalated=escalated, needs_clarification=True,
                clarify_reply=clarify_msg, clarify_options=clarify_opts, fallback_reply=clarify_msg, budget_s=budget_s,
            )

        if use_cache and not dialogue_ctx and llm_fn is None:
            _cache_put((_normalize_cache_request(raw), home_resolved, ctx_sig, model_name or "default"), plan)

        return LocalPlanResult(
            plan=plan, valid=True, backend_name=backend_name, model_name=model_name,
            latency_ms=elapsed_ms, repaired=repaired, confidence=confidence,
            confidence_reasons=tuple(conf_reasons), escalated=escalated, budget_s=budget_s,
        )
    finally:
        if slow_timer is not None:
            slow_timer.cancel()
