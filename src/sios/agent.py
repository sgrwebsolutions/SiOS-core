"""Chat-driven agent that talks to the user and runs permitted actions."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from sios.config import load_config, run_first_boot
from sios.llm import LLMBackend, MockLLM, ToolCall, select_backend
from sios.tools import TOOLS, describe_action, tool_catalog

ConfirmFn = Callable[[str], bool]
PrintFn = Callable[[str], None]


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


class Agent:
    def __init__(
        self,
        backend: LLMBackend | None = None,
        confirm: ConfirmFn | None = None,
        auto_confirm: bool = False,
    ) -> None:
        run_first_boot()
        self.backend = backend or select_backend()
        if auto_confirm:
            self.confirm = always_confirm
        else:
            self.confirm = confirm or default_confirm
        self.history: list[dict[str, str]] = []

    def handle(self, user_text: str) -> AgentTurn:
        self.history.append({"role": "user", "content": user_text})
        response = self.backend.complete(self.history, tool_catalog())
        tool_results: list[str] = []

        for call in response.tool_calls:
            result = self._run_tool(call)
            tool_results.append(result)
            self.history.append({"role": "tool", "content": result, "name": call.name})

        if response.tool_calls:
            follow = self.backend.complete(self.history, tool_catalog())
            reply = follow.text or "\n".join(tool_results)
        else:
            reply = response.text or "I am not sure how to help with that yet."

        self.history.append({"role": "assistant", "content": reply})
        return AgentTurn(
            user=user_text,
            reply=reply,
            tool_results=tool_results,
            backend=getattr(self.backend, "name", "unknown"),
        )

    def _run_tool(self, call: ToolCall) -> str:
        spec = TOOLS.get(call.name)
        if spec is None:
            return f"I do not have a tool called {call.name}."
        cfg = load_config()
        needs_confirm = spec.risk == "confirm" and cfg.get("confirm_risky", True)
        if spec.risk == "deny":
            return f"I am not allowed to {describe_action(call.name, call.arguments)}."
        if needs_confirm:
            prompt = f"May I {describe_action(call.name, call.arguments)}?"
            if not self.confirm(prompt):
                return "Okay, I will not do that."
        try:
            return spec.handler(call.arguments)
        except Exception as exc:  # Keep the chat alive if a tool fails.
            return f"That action failed: {exc}"


def build_agent(*, mock: bool = False, auto_confirm: bool = False) -> Agent:
    backend: LLMBackend = MockLLM() if mock else select_backend()
    return Agent(backend=backend, auto_confirm=auto_confirm)
