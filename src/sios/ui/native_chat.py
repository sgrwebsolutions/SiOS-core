"""Shared chat/orchestration backend for the native GTK4 Breath desktop (Upgrades 76-77 / ADRs 0152-0153).

Routes the native desktop through the same sios.core.chat_router and
sios.core.mode_bridge pipeline as the web shell, with:
- Strict, non-overbroad mode-switch detection (so file requests reach the router)
- Thread-safe GUI confirmation bridge (NativeConfirmBridge) with bounded timeout,
  fail-closed cancellation, and out-of-band NativeApprovalVerifier routing for
  high-risk/privileged/tainted actions (never blocks GTK main loop, never uses stdin)
- Sentence-aware speech preparation (never chops mid-word)
- Honest empty-reply fallback (never claims "Done." when nothing happened)
- Automatic local continuity recording preserving text vs voice input_style
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from sios.config import sios_home

DEFAULT_AGENT_CONFIRM_TIMEOUT_S = 60.0
DEFAULT_SPEECH_MAX_CHARS = 600

# Strict mode-switch patterns: only match clear mode-switch requests so normal
# file/app prompts ("organize my files", "find my files about taxes", "what is
# manual mode", "manual mode helper") always reach the router.
_MANUAL_SWITCH_RE = re.compile(
    r"^(?:"
    r"(?:please\s+)?(?:i\s+wanna|i\s+want\s+to|let\s+me)\s+use\s+(?:the\s+)?pc\s+manually"
    r"|(?:please\s+)?use\s+(?:the\s+)?pc\s+manually"
    r"|(?:please\s+)?(?:switch|go|enter|open|change|turn\s+on)\s+(?:to\s+)?(?:the\s+)?manual(?:\s+mode)?"
    r"|manual\s+mode"
    r"|(?:please\s+)?(?:open|go\s+to|switch\s+to|show)\s+(?:the\s+)?desktop"
    r"|mode\s+manuel"
    r"|(?:passer\s+en\s+|activer\s+le\s+)?mode\s+manuel"
    r"|utiliser\s+le\s+pc\s+manuellement"
    r"|(?:перейти\s+в\s+|включить\s+)?ручной\s+режим"
    r"|использовать\s+пк\s+вручную"
    r")[.!?]*$",
    re.IGNORECASE,
)

_HYBRID_SWITCH_RE = re.compile(
    r"^(?:"
    r"(?:please\s+)?(?:switch|go|enter|open|change|use|turn\s+on)\s+(?:to\s+)?(?:the\s+)?hybrid(?:\s+mode)?"
    r"|hybrid\s+mode"
    r"|(?:passer\s+en\s+|activer\s+le\s+)?mode\s+hybride"
    r"|(?:перейти\s+в\s+|включить\s+)?гибридный\s+режим"
    r")[.!?]*$",
    re.IGNORECASE,
)

_TALK_SWITCH_RE = re.compile(
    r"^(?:"
    r"(?:please\s+)?(?:go\s+)?(?:back|return)\s+to\s+(?:breath|talk|chat)(?:\s+mode)?"
    r"|(?:please\s+)?(?:switch|go|enter|change|use)\s+(?:to\s+)?(?:breath|talk)(?:\s+mode)?"
    r"|(?:breath|talk)\s+mode"
    r"|retour\s+[àa]\s+(?:breath|chat)"
    r"|вернуться\s+в\s+(?:breath|чат)"
    r")[.!?]*$",
    re.IGNORECASE,
)

# High-risk / privileged / untrusted-taint prompts MUST go through the
# out-of-band native GTK4 approval dialog (NativeApprovalVerifier), never
# inline chat yes/no.
_HIGH_RISK_PROMPT_RE = re.compile(
    r"\b(?:"
    r"delete|remove|wipe|erase|format|shred|destroy|uninstall|purge"
    r"|privileged|sudo|password|root|admin|system\s+file|bootloader|kernel"
    r"|reboot|shutdown|power\s*off|factory\s+reset|partition"
    r"|pay|payment|purchase|billing"
    r"|hive\s+control|hive\s+sharing|share\s+with\s+hive"
    r"|run\s+command|execute\s+command|shell\s+command|chmod|chown"
    r"|untrusted\s+content|prompt[- ]injection"
    r")\b",
    re.IGNORECASE,
)


def detect_mode_switch_intent(text: str) -> str | None:
    """Return 'manual', 'hybrid', 'talk', or None for clear mode-switch requests only."""
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if not cleaned:
        return None
    low = cleaned.lower()
    if re.search(r"\b(?:manual mode|screen|manual) helper\b", low):
        return None
    if _MANUAL_SWITCH_RE.match(cleaned):
        return "manual"
    if _HYBRID_SWITCH_RE.match(cleaned):
        return "hybrid"
    if _TALK_SWITCH_RE.match(cleaned):
        return "talk"
    return None


def _spoken_language_with_memory(text: str, base: Path, lang: str) -> str:
    """Remember the language of recent voice turns; reuse it for short ambiguous ones."""
    try:
        from sios.core.spoken_normalize import detect_text_language, language_with_recent_fallback

        mem = base / "spoken_recent_language.txt"
        recent = mem.read_text(encoding="utf-8").strip() if mem.is_file() else None
        chosen = language_with_recent_fallback(text, recent)
        detected = detect_text_language(text)
        words = len(text.split())
        if detected in ("fr", "ru") or (detected == "en" and words >= 3):
            try:
                base.mkdir(parents=True, exist_ok=True)
                mem.write_text(detected, encoding="utf-8")
            except OSError:
                pass
        if lang in ("", "en") and chosen in ("fr", "ru"):
            return chosen
        return lang
    except Exception:
        return lang


def shorten_for_speech(text: str) -> str:
    """Make a reply easy to listen to: say file names instead of long paths, and
    summarise long lists instead of reading every item aloud."""
    out = text or ""
    # /home/alex/Documents/report.pdf -> report.pdf (in Documents)
    def _path(m: re.Match[str]) -> str:
        parts = [p for p in m.group(0).split("/") if p]
        if len(parts) < 2:
            return m.group(0)
        name = parts[-1]
        parent = parts[-2]
        return name

    out = re.sub(r"(?:~|/(?:home|tmp|Users|media|mnt|opt|var))(?:/[^\s/,;:()]+)+", _path, out)
    # Long comma-separated lists: keep the first three items and say how many more.
    def _list(m: re.Match[str]) -> str:
        items = [i.strip() for i in m.group(0).split(",") if i.strip()]
        if len(items) <= 4:
            return m.group(0)
        return ", ".join(items[:3]) + f", and {len(items) - 3} more"

    out = re.sub(r"[^,;:]+(?:,\s+[^,;:]+){4,}", _list, out)
    return out


def prepare_speech_text(text: str, max_chars: int = DEFAULT_SPEECH_MAX_CHARS) -> str:
    """Return a clean, speakable portion of *text* without ever chopping mid-word."""
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    cleaned = shorten_for_speech(cleaned)
    if not cleaned:
        return ""
    limit = max(80, int(max_chars))
    if len(cleaned) <= limit:
        return cleaned
    window = cleaned[:limit]
    best_end = -1
    for m in re.finditer(r"[.!?](?:\s|$)", window):
        best_end = m.start() + 1
    if best_end >= int(limit * 0.35):
        return window[:best_end].strip()
    if limit < len(cleaned) and not cleaned[limit].isspace():
        last_space = window.rfind(" ")
        if last_space > 0:
            return window[:last_space].rstrip(",;:- ")
    return window.rstrip(",;:- ")


def is_high_risk_confirm_prompt(prompt: str) -> bool:
    """Return True if an Agent confirmation prompt describes a high-risk/privileged action."""
    return bool(_HIGH_RISK_PROMPT_RE.search(prompt or ""))


def format_confirm_question(prompt: str) -> str:
    """Format an Agent confirmation prompt into a clear plain-English question."""
    raw = (prompt or "").strip()
    if not raw:
        return "Would you like me to go ahead with this action? Say or click Yes to continue, or No to cancel."
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    headline = lines[0]
    if len(lines) > 1:
        details = [ln for ln in lines[1:3] if not ln.startswith(("@@", "---", "+++"))]
        if details:
            headline = f"{headline}\n" + "\n".join(details)
    if not headline.endswith("?"):
        headline = f"{headline}?"
    return f"{headline}\nSay or click Yes to go ahead, or No to cancel."


@dataclass
class _PendingAgentConfirm:
    request_id: int
    prompt: str
    question: str
    created_at: float
    event: threading.Event = field(default_factory=threading.Event)
    decision: bool | None = None


class NativeConfirmBridge:
    """Thread-safe GUI confirmation bridge for Agent tool confirmations.

    - Worker thread calls confirm(prompt) and waits up to timeout_s.
    - High-risk / privileged / tainted prompts are routed directly to the
      out-of-band native GTK4 approval dialog (NativeApprovalVerifier).
    - Normal prompts invoke on_prompt(question) (which schedules a GTK
      main-loop UI update) and accept Yes/No button clicks or natural yes/no
      chat/voice replies via resolve(approved).
    - Strictly fail-closed on timeout, window close, new unrelated request,
      or any error. Never reads stdin and never blocks the GTK main loop.
    """

    def __init__(
        self,
        *,
        on_prompt: Callable[[str], None] | None = None,
        on_resolved: Callable[[bool], None] | None = None,
        approval_verifier: Any = None,
        timeout_s: float = DEFAULT_AGENT_CONFIRM_TIMEOUT_S,
    ) -> None:
        self._on_prompt = on_prompt
        self._on_resolved = on_resolved
        self._approval_verifier = approval_verifier
        self.timeout_s = max(0.05, float(timeout_s))
        self._lock = threading.Lock()
        self._seq = 0
        self._pending: _PendingAgentConfirm | None = None

    def has_pending(self) -> bool:
        with self._lock:
            return self._pending is not None

    def pending_question(self) -> str:
        with self._lock:
            return self._pending.question if self._pending is not None else ""

    def resolve(self, approved: bool) -> bool:
        """Resolve the active pending Agent confirmation. Returns True if one was waiting."""
        with self._lock:
            req = self._pending
            if req is None:
                return False
            req.decision = bool(approved)
            self._pending = None
            req.event.set()
        if self._on_resolved is not None:
            try:
                self._on_resolved(bool(approved))
            except Exception:
                pass
        return True

    def cancel_all(self) -> bool:
        """Fail-closed cancellation (e.g., on window close or new unrelated request)."""
        return self.resolve(False)

    def _verify_high_risk(self, prompt: str) -> bool:
        verifier = self._approval_verifier
        if verifier is None:
            from sios.ui.approval_dialog import NativeApprovalVerifier

            verifier = NativeApprovalVerifier(allow_tty_fallback=False)
        headline = (prompt or "Sensitive action").splitlines()[0].strip()[:120]
        try:
            decision = verifier.verify(
                action="agent_high_risk_action",
                target=headline,
                summary=prompt[:400],
            )
            return bool(getattr(decision, "approved", False))
        except Exception:
            return False

    def confirm(self, prompt: str) -> bool:
        """ConfirmFn for Agent(confirm=bridge.confirm). Always fails closed."""
        if is_high_risk_confirm_prompt(prompt):
            return self._verify_high_risk(prompt)

        question = format_confirm_question(prompt)
        with self._lock:
            if self._pending is not None:
                self._pending.decision = False
                self._pending.event.set()
            self._seq += 1
            req = _PendingAgentConfirm(
                request_id=self._seq,
                prompt=prompt,
                question=question,
                created_at=time.monotonic(),
            )
            self._pending = req

        if self._on_prompt is not None:
            try:
                self._on_prompt(question)
            except Exception:
                with self._lock:
                    if self._pending is req:
                        self._pending = None
                return False

        signaled = req.event.wait(timeout=self.timeout_s)
        with self._lock:
            if self._pending is req:
                self._pending = None
        if not signaled:
            if self._on_resolved is not None:
                try:
                    self._on_resolved(False)
                except Exception:
                    pass
            return False
        return req.decision is True


def _mode_switch_response(raw: str, base: Path) -> dict[str, Any] | None:
    target = detect_mode_switch_intent(raw)
    if target is None:
        return None
    from sios.core.dialogue_state import clear_dialogue_state
    from sios.core.mode_bridge import switch_mode

    clear_dialogue_state(base)
    state = switch_mode(target, reason="chat", sios_home=base)
    if target == "manual":
        return {
            "ok": True,
            "action": "switch_manual",
            "interface_mode": "manual",
            "intent": "interface_mode_switch",
            "reply": "Switching to Manual Mode. Say or click 'Back to Breath' anytime.",
            "data": state,
            "handled_by": "mode_bridge",
            "pending_proposal": False,
        }
    if target == "hybrid":
        return {
            "ok": True,
            "action": "switch_hybrid",
            "interface_mode": "hybrid",
            "intent": "interface_mode_switch",
            "reply": "Switched to Hybrid mode — you can talk to SiOS or open apps directly.",
            "data": state,
            "handled_by": "mode_bridge",
            "pending_proposal": False,
        }
    return {
        "ok": True,
        "action": "switch_breath",
        "interface_mode": "talk",
        "intent": "interface_mode_switch",
        "reply": "Welcome back to Breath mode.",
        "data": state,
        "handled_by": "mode_bridge",
        "pending_proposal": False,
    }


def _friendly_error_reply(exc: BaseException, context: str, base: Path) -> dict[str, Any]:
    try:
        from sios.core.human_errors import record_friendly_error

        friendly = record_friendly_error(exc, context=context[:80], source="native_desktop", sios_home=base)
        msg = str(friendly.get("human_message") or "Something hit a small snag. Nothing was lost.")
        why = str(friendly.get("why_it_happened") or "")
        reply = f"{msg} {why}".strip() if why and why not in msg else msg
        return {
            "ok": False,
            "action": "reply",
            "intent": "friendly_error",
            "reply": reply,
            "data": {"friendly_error": friendly},
            "handled_by": "human_errors",
            "pending_proposal": False,
        }
    except Exception:
        return {
            "ok": False,
            "action": "reply",
            "intent": "friendly_error",
            "reply": "Something hit a small snag, and nothing was lost. Please try again in a moment.",
            "data": {},
            "handled_by": "human_errors",
            "pending_proposal": False,
        }


def _honest_empty_reply(tools_used: list[str]) -> str:
    if tools_used:
        joined = ", ".join(tools_used[:3])
        return f"I ran {joined}, but didn't get a summary back. Please check if it did what you expected."
    return "I didn't get a response back, so nothing was changed. Try asking again or rephrasing."


def _handle_native_chat_uncorrected(
    text: str,
    *,
    base_dir: Path | str | None = None,
    lang: str = "en",
    agent: Any = None,
    confirm_fn: Callable[[str], bool] | None = None,
    input_style: str = "text",
    context: Any = None,
    on_progress: Callable[[int, int, dict[str, Any]], None] | None = None,
    home_dir: Path | str | None = None,
    enable_ai_planner: bool = True,
    ai_backend_factory: Any = None,
    llm_planner_fn: Any = None,
    stt_confidence: float | None = None,
) -> dict[str, Any]:
    """Process one native GTK4 Breath desktop prompt through the shared backend."""
    raw = (text or "").strip()
    base = Path(base_dir) if base_dir is not None else sios_home()
    style = "voice" if input_style == "voice" else "text"
    if not raw:
        return {
            "ok": True,
            "action": "reply",
            "intent": "empty",
            "reply": "",
            "data": {},
            "handled_by": "native_chat",
            "pending_proposal": False,
        }

    try:
        mode_resp = _mode_switch_response(raw, base)
        if mode_resp is not None:
            return mode_resp

        from sios.core.chat_router import route_chat_message
        from sios.core.pending_confirm import get_pending_proposal

        routed = route_chat_message(
            raw,
            base_dir=base,
            lang=lang,
            record_continuity=True,
            input_style=style,
            confirm_fn=confirm_fn,
            context=context,
            home_dir=home_dir,
            on_progress=on_progress,
            enable_ai_planner=enable_ai_planner,
            ai_backend_factory=ai_backend_factory,
            llm_planner_fn=llm_planner_fn,
        )
        if routed.handled:
            action = "reply"
            iface_mode = None
            if routed.intent == "interface_mode_switch":
                action = str(routed.data.get("action") or "reply")
                iface_mode = str(routed.data.get("mode") or "")
            if agent is not None and hasattr(agent, "record_router_turn"):
                try:
                    agent.record_router_turn(raw, str(routed.reply))
                except Exception:
                    pass
            out: dict[str, Any] = {
                "ok": True,
                "action": action,
                "reply": str(routed.reply),
                "intent": routed.intent,
                "suggested_tab": routed.suggested_tab,
                "data": routed.data,
                "handled_by": "chat_router",
                "pending_proposal": get_pending_proposal(base) is not None,
            }
            if iface_mode:
                out["interface_mode"] = iface_mode
            return out

        if routed.intent == "router_error" and isinstance(routed.data, dict):
            human_msg = str(routed.data.get("human_message") or "Something hit a small snag. Nothing was lost.")
            return {
                "ok": False,
                "action": "reply",
                "intent": "friendly_error",
                "reply": human_msg,
                "data": routed.data,
                "handled_by": "human_errors",
                "pending_proposal": False,
            }

        # Fallback to Agent for general conversation / LLM tool calls.
        # Never use blocking stdin default_confirm in the GUI process.
        if agent is None:
            from sios.agent import Agent, never_confirm

            agent = Agent(confirm=confirm_fn or never_confirm, base_dir=base)
        elif hasattr(agent, "base_dir") and getattr(agent, "base_dir", None) is None:
            agent.base_dir = base
        turn = agent.handle(raw)
        tools_used = list(getattr(turn, "tools_used", []) or [])
        reply_text = str(getattr(turn, "reply", turn) or "").strip()
        if not reply_text:
            reply_text = _honest_empty_reply(tools_used)
        try:
            from sios.core.continuity_engine import record_activity_safe

            record_activity_safe("intent", raw[:100], intent="agent_chat", input_style=style, resumable=False, sios_home=base)
        except Exception:
            pass
        return {
            "ok": True,
            "action": "reply",
            "intent": "agent_chat",
            "reply": reply_text,
            "data": {
                "tools_used": tools_used,
                "backend": str(getattr(turn, "backend", "") or ""),
            },
            "handled_by": "agent",
            "pending_proposal": False,
        }
    except Exception as exc:
        return _friendly_error_reply(exc, raw, base)



_VOICE_CLARIFY_PENDING: dict[str, dict[str, Any]] = {}


def handle_native_chat(
    text: str,
    *,
    base_dir: Path | str | None = None,
    lang: str = "en",
    agent: Any = None,
    confirm_fn: Callable[[str], bool] | None = None,
    input_style: str = "text",
    context: Any = None,
    on_progress: Callable[[int, int, dict[str, Any]], None] | None = None,
    home_dir: Path | str | None = None,
    enable_ai_planner: bool = True,
    ai_backend_factory: Any = None,
    llm_planner_fn: Any = None,
    stt_confidence: float | None = None,
) -> dict[str, Any]:
    """Process one native GTK4 Breath desktop prompt through the shared backend.

    Conversational corrections and references (ADR 0192) are resolved first against
    the in-memory short-term context shared by typed chat, desktop voice and web voice.
    """
    kwargs: dict[str, Any] = dict(
        base_dir=base_dir,
        lang=lang,
        agent=agent,
        confirm_fn=confirm_fn,
        input_style=input_style,
        context=context,
        on_progress=on_progress,
        home_dir=home_dir,
        enable_ai_planner=enable_ai_planner,
        ai_backend_factory=ai_backend_factory,
        llm_planner_fn=llm_planner_fn,
    )
    base = Path(base_dir) if base_dir is not None else sios_home()
    raw = (text or "").strip()
    if input_style == "voice":
        try:
            from sios.voice.asr_enhance import classify_clarify_reply

            _vc = _VOICE_CLARIFY_PENDING.get(str(base))
            if _vc is not None:
                if time.time() - float(_vc.get("ts", 0.0)) > 60.0:
                    _VOICE_CLARIFY_PENDING.pop(str(base), None)
                else:
                    verdict = classify_clarify_reply(raw)
                    if verdict == "yes":
                        _VOICE_CLARIFY_PENDING.pop(str(base), None)
                        raw = str(_vc.get("suggested_text") or "")
                        text = raw
                    elif verdict in ("no", "silence"):
                        _VOICE_CLARIFY_PENDING.pop(str(base), None)
                        cancel_msg = {
                            "fr": "D'accord, je ne fais rien.",
                            "ru": "Хорошо, ничего не делаю.",
                        }.get(str(_vc.get("lang") or lang), "Okay, I won't do anything.")
                        return {"intent": "voice_clarify_cancelled", "reply": cancel_msg, "ok": True}
        except Exception:
            pass
    if raw and input_style == "voice":
        try:
            from sios.core.spoken_normalize import normalize_spoken_transcript

            raw = normalize_spoken_transcript(raw) or raw
            from sios.core.spoken_normalize import repair_spoken_file_names

            raw = repair_spoken_file_names(raw, Path(home_dir) if home_dir is not None else Path.home()) or raw
            text = raw
            lang = _spoken_language_with_memory(raw, base, lang)
        except Exception:
            pass

    def _route_plain(rewritten: str) -> dict[str, Any]:
        return _handle_native_chat_uncorrected(rewritten, **kwargs)

    follow: dict[str, Any] | None = None
    if raw:
        try:
            from sios.core.conversation_context import resolve_followup

            follow = resolve_followup(raw, base_dir=base, route=_route_plain)
        except Exception:
            follow = None
    res = follow if follow is not None else _handle_native_chat_uncorrected(text, **kwargs)
    if input_style == "voice" and raw and isinstance(res, dict):
        rep_low = str(res.get("reply") or "").lower()
        is_generic = "i can check this machine, list or read files" in rep_low
        low_conf = stt_confidence is not None and stt_confidence < -0.75
        if (is_generic or (low_conf and res.get("intent") == "agent_chat")) and not res.get("pending_proposal"):
            try:
                from sios.voice.asr_enhance import suggest_spoken_clarification

                sugg = suggest_spoken_clarification(
                    raw,
                    language=lang,
                    home_dir=Path(home_dir) if home_dir is not None else Path.home(),
                )
                if sugg:
                    res = dict(
                        res,
                        intent="voice_clarify_confirm",
                        reply=sugg["prompt"],
                        pending_proposal={
                            "kind": "voice_clarify",
                            "suggested_text": sugg["suggested_text"],
                            "lang": lang,
                        },
                    )
                    _VOICE_CLARIFY_PENDING[str(base)] = {
                        "suggested_text": sugg["suggested_text"],
                        "lang": lang,
                        "ts": time.time(),
                    }
            except Exception:
                pass
    if input_style == "voice" and isinstance(res, dict) and res.get("pending_proposal"):
        reply = str(res.get("reply") or "")
        if reply and "silence" not in reply.lower() and "rien" not in reply.lower():
            spoken_hint = {
                "fr": " Dites oui ou non. Si vous ne dites rien, je ne fais rien.",
                "ru": " Скажите да или нет. Если вы промолчите, я ничего не сделаю.",
            }.get(lang, " Say yes or no. If you say nothing, I won't do it.")
            res = dict(res, reply=reply.rstrip() + spoken_hint)
    if raw:
        try:
            from sios.core.conversation_context import remember_turn

            remember_turn(raw, res, base_dir=base)
        except Exception:
            pass
    return res

def resolve_native_goal_plan(
    text: str,
    *,
    app_name: str = "",
    system: Any = None,
    answers: dict[str, str] | None = None,
) -> Any | None:
    """Resolve a real, non-empty GoalEngine plan for an app/game goal (off the GTK main thread).

    Returns None for unrelated chat, empty custom_goal plans, or blocked plans so
    the normal chat/concierge path handles them cleanly.
    """
    from sios.goals.engine import GoalEngine
    from sios.goals.intents import parse_goal_intent

    candidates: list[str] = []
    raw = (text or "").strip()
    if raw:
        candidates.append(raw)
    clean_app = (app_name or "").strip()
    if clean_app:
        if f"play {clean_app}".lower() not in raw.lower():
            candidates.append(f"I wanna play {clean_app}")
        if f"install {clean_app}".lower() not in raw.lower():
            candidates.append(f"install {clean_app}")

    engine = GoalEngine(system=system)
    for cand in candidates:
        intent = parse_goal_intent(cand)
        if intent is None or intent.goal_id in {"custom_goal", "impossible_goal", "unsafe_goal"}:
            continue
        plan = engine.resolve(intent, answers=answers)
        if plan.pending_question is not None:
            return plan
        if plan.steps and not plan.blockers:
            return plan
    return None
