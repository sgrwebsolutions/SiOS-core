"""Shared chat/orchestration backend for the native GTK4 Breath desktop (Upgrade 76 / ADR 0152).

Routes the native desktop through the same sios.core.chat_router and
sios.core.mode_bridge pipeline as the web shell, with automatic local
continuity recording, zero-jargon friendly error translation, and safe
fallback to Agent without ever calling blocking stdin input() or
leaking raw AgentTurn(...) representations.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from sios.config import sios_home


def _mode_switch_response(raw: str, low: str, base: Path) -> dict[str, Any] | None:
    if re.search(r"\b(?:manual mode|screen|manual) helper\b", low):
        return None
    if re.search(
        r"i wanna use the pc manually|use the pc manually|manual mode|open desktop|show files|my files|"
        r"utiliser le pc manuellement|использовать пк вручную",
        low,
    ):
        from sios.core.mode_bridge import switch_mode

        state = switch_mode("manual", reason="chat", sios_home=base)
        return {
            "ok": True,
            "action": "switch_manual",
            "interface_mode": "manual",
            "intent": "interface_mode_switch",
            "reply": "Switching to Manual Mode. Say or click 'Back to Breath' anytime.",
            "data": state,
            "handled_by": "mode_bridge",
        }
    if re.search(r"\bhybrid mode\b|switch to hybrid|mode hybride|гибридный режим", low):
        from sios.core.mode_bridge import switch_mode

        state = switch_mode("hybrid", reason="chat", sios_home=base)
        return {
            "ok": True,
            "action": "switch_hybrid",
            "interface_mode": "hybrid",
            "intent": "interface_mode_switch",
            "reply": "Switched to Hybrid mode — you can talk to SiOS or open apps directly.",
            "data": state,
            "handled_by": "mode_bridge",
        }
    if re.search(r"back to breath|breath mode|\btalk mode\b|retour [àa] breath|вернуться в breath", low):
        from sios.core.mode_bridge import switch_mode

        state = switch_mode("talk", reason="chat", sios_home=base)
        return {
            "ok": True,
            "action": "switch_breath",
            "interface_mode": "talk",
            "intent": "interface_mode_switch",
            "reply": "Welcome back to Breath mode.",
            "data": state,
            "handled_by": "mode_bridge",
        }
    return None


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
        }
    except Exception:
        return {
            "ok": False,
            "action": "reply",
            "intent": "friendly_error",
            "reply": "Something hit a small snag, and nothing was lost. Please try again in a moment.",
            "data": {},
            "handled_by": "human_errors",
        }


def handle_native_chat(
    text: str,
    *,
    base_dir: Path | str | None = None,
    lang: str = "en",
    agent: Any = None,
) -> dict[str, Any]:
    """Process one native GTK4 Breath desktop prompt through the shared backend."""
    raw = (text or "").strip()
    base = Path(base_dir) if base_dir is not None else sios_home()
    if not raw:
        return {
            "ok": True,
            "action": "reply",
            "intent": "empty",
            "reply": "",
            "data": {},
            "handled_by": "native_chat",
        }
    low = raw.lower()

    try:
        mode_resp = _mode_switch_response(raw, low, base)
        if mode_resp is not None:
            return mode_resp

        from sios.core.chat_router import route_chat_message

        routed = route_chat_message(raw, base_dir=base, lang=lang, record_continuity=True)
        if routed.handled:
            action = "reply"
            iface_mode = None
            if routed.intent == "interface_mode_switch":
                action = str(routed.data.get("action") or "reply")
                iface_mode = str(routed.data.get("mode") or "")
            out: dict[str, Any] = {
                "ok": True,
                "action": action,
                "reply": str(routed.reply),
                "intent": routed.intent,
                "suggested_tab": routed.suggested_tab,
                "data": routed.data,
                "handled_by": "chat_router",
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
            }

        # Fallback to Agent for general conversation / LLM tool calls.
        # Never use blocking stdin default_confirm in the GUI process.
        if agent is None:
            from sios.agent import Agent, never_confirm

            agent = Agent(confirm=never_confirm)
        turn = agent.handle(raw)
        reply_text = str(getattr(turn, "reply", turn) or "").strip()
        if not reply_text:
            reply_text = "Done."
        try:
            from sios.core.continuity_engine import record_activity_safe

            record_activity_safe("intent", raw[:100], intent="agent_chat", input_style="text", sios_home=base)
        except Exception:
            pass
        return {
            "ok": True,
            "action": "reply",
            "intent": "agent_chat",
            "reply": reply_text,
            "data": {
                "tools_used": list(getattr(turn, "tools_used", []) or []),
                "backend": str(getattr(turn, "backend", "") or ""),
            },
            "handled_by": "agent",
        }
    except Exception as exc:
        return _friendly_error_reply(exc, raw, base)
