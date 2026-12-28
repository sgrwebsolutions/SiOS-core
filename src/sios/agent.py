"""Chat-driven agent that talks to the user and runs permitted actions."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from sios.config import run_first_boot
from sios.llm import LLMBackend, MockLLM, ToolCall, select_backend
from sios.core.preview import ActionPreview, ApplyPreviewResult, PlannedFileOp, apply_preview, build_file_preview
from sios.security.broker import PermissionBroker
from sios.tools import TOOLS, describe_action, tool_catalog

ConfirmFn = Callable[[str], bool]
PrintFn = Callable[[str], None]

MAX_STEPS = 6
MAX_HISTORY = 24

UNDO_PHRASES = re.compile(
    r"^\s*(please\s+)?(undo|undo that|undo it|undo the last( thing| action| change)?|revert( that)?|"
    r"put (it|that|everything) back|bring (it|that) back|restore that)\s*[.!]*\s*$",
    re.I,
)


def default_confirm(prompt: str) -> bool:
    try:
        answer = input(f"{prompt} [y/N] ").strip().lower()
    except EOFError:
        return False
    return answer in {"y", "yes"}


def always_confirm(_: str) -> bool:
    return True


def never_confirm(_: str) -> bool:
    return False


@dataclass
class AgentTurn:
    user: str
    reply: str
    tool_results: list[str] = field(default_factory=list)
    backend: str = "mock"
    tools_used: list[str] = field(default_factory=list)



DEFAULT_MAX_TURN_SECONDS = 45.0

_TOOL_TAG_RE = re.compile(r"<(?:tool_call|think|function_call)>.*?</(?:tool_call|think|function_call)>", re.S | re.I)
_FENCED_JSON_RE = re.compile(r"\x60\x60\x60(?:json)?\s*\{[\s\S]*?\}\s*\x60\x60\x60", re.I)


def _sanitize_agent_reply(text: str, tools_used: list[str] | None = None) -> str:
    """Ensure the user always gets calm plain English — never raw tool tags or JSON blobs."""
    cleaned = _TOOL_TAG_RE.sub("", text or "")
    cleaned = _FENCED_JSON_RE.sub("", cleaned).strip()
    if cleaned.startswith("{") and cleaned.endswith("}"):
        try:
            obj = json.loads(cleaned)
            if isinstance(obj, dict):
                if isinstance(obj.get("reply"), str) and obj["reply"].strip():
                    cleaned = obj["reply"].strip()
                elif isinstance(obj.get("message"), str) and obj["message"].strip():
                    cleaned = obj["message"].strip()
                elif "tool_calls" in obj or ("name" in obj and "arguments" in obj):
                    cleaned = ""
        except json.JSONDecodeError:
            pass
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if cleaned:
        return cleaned
    if tools_used:
        joined = ", ".join(tools_used[:3])
        return f"I finished running {joined}, and nothing else was changed."
    return "I am not sure how to help with that yet."


class Agent:
    def __init__(
        self,
        backend: LLMBackend | None = None,
        confirm: ConfirmFn | None = None,
        auto_confirm: bool = False,
        use_memory: bool = True,
        base_dir: Path | str | None = None,
        max_turn_seconds: float = DEFAULT_MAX_TURN_SECONDS,
    ) -> None:
        run_first_boot()
        self.backend = backend or select_backend()
        if auto_confirm:
            self.confirm = always_confirm
        else:
            self.confirm = confirm or default_confirm
        self.use_memory = use_memory
        self.base_dir = Path(base_dir) if base_dir is not None else None
        self.max_turn_seconds = max(1.0, float(max_turn_seconds))
        self.history: list[dict[str, Any]] = []
        self.broker = PermissionBroker(confirm=self.confirm)
        self.last_preview: ActionPreview | None = None

    # ------------------------------------------------------------ context

    def _sync_broker_taint_from_history(self) -> None:
        """Keep untrusted-content taint active as long as any untrusted tool output remains in history."""
        from sios.security.broker import UNTRUSTED_SOURCE_TOOLS

        self.broker._confirm = self.confirm
        has_untrusted = False
        for msg in self.history:
            if msg.get("role") == "tool" and msg.get("name") in UNTRUSTED_SOURCE_TOOLS:
                has_untrusted = True
                if not self.broker.untrusted_seen:
                    self.broker.observe_tool_output(str(msg.get("name") or ""), str(msg.get("content") or ""))
        if not has_untrusted:
            self.broker.reset_turn()

    def reset_history(self) -> None:
        """Explicitly clear conversation history and reset untrusted-content taint."""
        self.history.clear()
        self.broker.reset_turn()

    def record_router_turn(self, user_text: str, assistant_reply: str) -> None:
        """Record a short bounded summary of a router-handled turn without resetting taint."""
        u = (user_text or "").strip()[:400]
        a = (assistant_reply or "").strip()[:600]
        if not u and not a:
            return
        if u:
            self.history.append({"role": "user", "content": u})
        if a:
            self.history.append({"role": "assistant", "content": a})
        max_keep = MAX_HISTORY * 4
        if len(self.history) > max_keep:
            self.history = self.history[-max_keep:]
        self._sync_broker_taint_from_history()

    def _context(self) -> list[dict[str, Any]]:
        history = self.history[-MAX_HISTORY:]
        # Never start the window in the middle of a tool exchange.
        while history and history[0].get("role") == "tool":
            history = history[1:]
        if not self.use_memory:
            return list(history)
        from sios.memory import memory_context

        mem = memory_context(base_dir=self.base_dir)
        return ([{"role": "memory", "content": mem}] if mem else []) + list(history)

    # ------------------------------------------------------------ main loop

    def handle(self, user_text: str) -> AgentTurn:
        from contextlib import nullcontext

        guard: Any = nullcontext()
        try:
            from sios.comfort import enforce

            if enforce.enabled():
                guard = enforce.interactive()
        except (ImportError, OSError, RuntimeError):
            pass
        with guard:
            return self._handle(user_text)

    def _handle(self, user_text: str) -> AgentTurn:
        lowered = (user_text or "").strip().lower().rstrip(".!?")
        try:
            from sios.family.intents import handle_family_text

            fam = handle_family_text(user_text or "")
        except (ImportError, OSError, ValueError):
            fam = None
        if fam is not None:
            self.history.append({"role": "user", "content": user_text})
            reply = str(fam.get("message") or "")
            self.history.append({"role": "assistant", "content": reply})
            return AgentTurn(user=user_text, reply=reply)
        try:
            from sios.backup.intents import handle_backup_text

            bkp = handle_backup_text(user_text or "")
        except (ImportError, OSError, ValueError):
            bkp = None
        if bkp is not None:
            self.history.append({"role": "user", "content": user_text})
            reply = str(bkp.get("message") or "")
            self.history.append({"role": "assistant", "content": reply})
            return AgentTurn(user=user_text, reply=reply)
        try:
            from sios.hw_autopilot.peripherals import handle_peripheral_text

            peripheral = handle_peripheral_text(user_text or "")
            if peripheral is not None:
                from sios.hw_autopilot.peripherals import parse_peripheral_intent

                parsed = parse_peripheral_intent(user_text or "")
                if parsed and parsed[0] == "print":
                    peripheral = None
        except (ImportError, OSError, ValueError):
            peripheral = None
        if peripheral is not None:
            self.history.append({"role": "user", "content": user_text})
            reply = peripheral.message
            self.history.append({"role": "assistant", "content": reply})
            return AgentTurn(user=user_text, reply=reply)
        if lowered in {"redo setup", "redo the setup", "refaire la configuration", "recommencer la configuration", "повторить настройку", "заново настроить"}:
            from sios.first_boot import redo_setup

            redo_setup()
            self.history.append({"role": "user", "content": user_text})
            reply = "Setup will start again the next time SiOS opens."
            self.history.append({"role": "assistant", "content": reply})
            return AgentTurn(user=user_text, reply=reply)
        # Self-improvement journal & rollback intents (EN / FR / RU) work with any model.
        from sios.self_improve.journal import (
            format_improvement_journal,
            parse_improve_intent,
            update_improve_settings,
        )
        from sios.self_improve.apply import rollback_last_improvement

        imp_intent = parse_improve_intent(user_text or "")
        if imp_intent is not None:
            action, lang = imp_intent
            self.history.append({"role": "user", "content": user_text})
            if action == "show_journal":
                reply = format_improvement_journal(limit=10, lang=lang)
            elif action == "undo_last":
                _ok, reply = rollback_last_improvement(lang=lang)
            elif action == "pause":
                update_improve_settings(paused=True)
                reply = (
                    "Améliorations automatiques mises en pause." if lang == "fr"
                    else ("Самоулучшения приостановлены." if lang == "ru"
                          else "Self-improvements paused. Say 'resume improvements' anytime.")
                )
            else:
                update_improve_settings(paused=False)
                reply = (
                    "Améliorations automatiques reprises." if lang == "fr"
                    else ("Самоулучшения возобновлены." if lang == "ru"
                          else "Self-improvements resumed.")
                )
            self.history.append({"role": "assistant", "content": reply})
            self._log(user_text, reply, [f"self_improve:{action}"])
            return AgentTurn(user_text, reply, [reply], getattr(self.backend, "name", "unknown"), [f"self_improve:{action}"])

        # "Undo" must always work, whatever model is behind the chat.
        if UNDO_PHRASES.match(user_text or ""):
            from sios.journal import undo_last

            self.history.append({"role": "user", "content": user_text})
            reply = undo_last()
            self.history.append({"role": "assistant", "content": reply})
            self._log(user_text, reply, ["undo"])
            return AgentTurn(user_text, reply, [reply], getattr(self.backend, "name", "unknown"), ["undo"])

        self._sync_broker_taint_from_history()
        self.history.append({"role": "user", "content": user_text})
        native = bool(getattr(self.backend, "supports_native_tools", False))
        tool_results: list[str] = []
        tools_used: list[str] = []
        reply = ""
        seen: set[str] = set()

        deadline = time.monotonic() + self.max_turn_seconds
        for _step in range(MAX_STEPS):
            if _step > 0 and time.monotonic() > deadline:
                reply = tool_results[-1] if tool_results else "That took longer than expected, so I stopped safely without changing anything."
                break
            try:
                response = self.backend.complete(self._context(), tool_catalog())
            except Exception:
                reply = tool_results[-1] if tool_results else "The local AI had a brief hiccup, so nothing was changed. Please try again."
                break
            if not response.tool_calls:
                reply = response.text
                break
            if native:
                self.history.append(
                    {
                        "role": "assistant",
                        "content": response.text or "",
                        "tool_calls": [{"name": c.name, "arguments": c.arguments} for c in response.tool_calls],
                    }
                )
            repeated = False
            for call in response.tool_calls[:3]:
                key = call.name + json.dumps(call.arguments, sort_keys=True, default=str)
                if key in seen and call.name not in {"undo"}:
                    repeated = True
                    continue
                seen.add(key)
                result = self._run_tool(call)
                tool_results.append(result)
                tools_used.append(call.name)
                self.history.append({"role": "tool", "content": result, "name": call.name})
            if repeated and not tool_results[-1:] == []:
                # The model is looping on the same call: answer with what we have.
                reply = tool_results[-1] if tool_results else response.text
                break
        else:
            reply = tool_results[-1] if tool_results else ""

        reply = _sanitize_agent_reply(reply, tools_used)
        if reply == "I am not sure how to help with that yet." and tool_results:
            reply = _sanitize_agent_reply(tool_results[-1], tools_used)
        self.history.append({"role": "assistant", "content": reply})
        self._log(user_text, reply, tools_used)
        return AgentTurn(
            user=user_text,
            reply=reply,
            tool_results=tool_results,
            backend=getattr(self.backend, "name", "unknown"),
            tools_used=tools_used,
        )

    def _log(self, user: str, reply: str, tools: list[str]) -> None:
        if not self.use_memory:
            return
        try:
            from sios.memory import log_task

            failed = any(
                marker in reply.lower()
                for marker in ("not sure how to help", "that action failed", "i do not have a tool")
            )
            log_task(user, reply, tools, ok=not failed)
        except (ImportError, OSError, ValueError):
            pass

    def preview_planned_changes(
        self,
        ops: list[PlannedFileOp],
        *,
        title: str = "Planned file changes",
        rewind_base_dir: Path | None = None,
    ) -> ActionPreview:
        """Build a strictly read-only dry-run diff + Rewind readiness summary before approval."""
        preview = build_file_preview(ops, title=title, rewind_base_dir=rewind_base_dir)
        self.last_preview = preview
        return preview

    def apply_planned_changes(
        self,
        ops: list[PlannedFileOp],
        *,
        title: str = "Planned file changes",
        rewind_base_dir: Path | None = None,
        create_rewind_point: bool = True,
    ) -> ApplyPreviewResult:
        """Preview changes read-only, gate with PermissionBroker, snapshot Rewind, then apply."""
        preview = self.preview_planned_changes(ops, title=title, rewind_base_dir=rewind_base_dir)
        self.broker._confirm = self.confirm
        return apply_preview(
            preview,
            ops,
            broker=self.broker,
            create_rewind_point=create_rewind_point,
            rewind_base_dir=rewind_base_dir,
        )

    def _planned_ops_for_tool(self, tool_name: str, args: dict[str, Any]) -> list[PlannedFileOp]:
        if tool_name == "write_file":
            raw_path = str(args.get("path") or "").strip()
            if not raw_path:
                return []
            target = Path(raw_path).expanduser()
            op = "modify" if target.exists() else "create"
            return [
                PlannedFileOp(
                    op=op,  # type: ignore[arg-type]
                    path=str(target),
                    new_content=str(args.get("content") or ""),
                    reason="agent write_file",
                )
            ]
        if tool_name == "delete_file":
            raw_path = str(args.get("path") or "").strip()
            if not raw_path:
                return []
            return [PlannedFileOp(op="delete", path=str(Path(raw_path).expanduser()), reason="agent delete_file")]
        if tool_name == "move_file":
            src = str(args.get("source") or args.get("src") or args.get("path") or "").strip()
            dst = str(args.get("destination") or args.get("dst") or args.get("to") or "").strip()
            if not src or not dst:
                return []
            return [
                PlannedFileOp(
                    op="move",
                    path=str(Path(src).expanduser()),
                    destination=str(Path(dst).expanduser()),
                    reason="agent move_file",
                )
            ]
        return []

    def _run_tool(self, call: ToolCall) -> str:
        spec = TOOLS.get(call.name)
        if spec is None:
            return f"I do not have a tool called {call.name}."
        args = call.arguments if isinstance(call.arguments, dict) else {}
        desc = describe_action(call.name, args)
        planned_ops = self._planned_ops_for_tool(call.name, args)
        auth_desc = desc
        if planned_ops:
            preview = self.preview_planned_changes(planned_ops, title=desc)
            auth_desc = f"{desc}\n{preview.format_text()}"
        self.broker._confirm = self.confirm
        decision = self.broker.authorize(call.name, spec.risk, args, auth_desc)
        if not decision.allowed:
            return decision.reason
        if planned_ops and spec.risk == "confirm":
            try:
                from sios.rewind.engine import auto_snapshot_hook

                auto_snapshot_hook("pre_action", label=f"Before {call.name}: {desc[:50]}")
            except (ImportError, OSError, RuntimeError, ValueError):
                pass
        import sios.tools as tools_module
        prev_confirm = tools_module.OPEN_CONFIRM
        tools_module.OPEN_CONFIRM = self.confirm
        try:
            out = spec.handler(args)
            self.broker.observe_tool_output(call.name, out)
            return out
        except Exception as exc:  # Keep the chat alive if a tool fails.
            return f"That action failed: {exc}"
        finally:
            tools_module.OPEN_CONFIRM = prev_confirm

def build_agent(*, mock: bool = False, auto_confirm: bool = False) -> Agent:
    backend: LLMBackend = MockLLM() if mock else select_backend()
    return Agent(backend=backend, auto_confirm=auto_confirm)
