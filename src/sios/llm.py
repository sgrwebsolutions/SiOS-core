"""Pluggable language-model backends, including a no-model mock."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol

from sios.config import load_config


@dataclass
class ToolCall:
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class LLMResponse:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    backend: str = "mock"


class LLMBackend(Protocol):
    name: str

    def complete(self, messages: list[dict[str, str]], tools: list[dict[str, Any]]) -> LLMResponse:
        ...


SYSTEM_PROMPT = """You are SiOS, a calm, simple assistant that runs the computer for the user.
Speak plainly. Avoid technical jargon unless the user asks for it.
You can use tools to inspect hardware, work with files, change SiOS settings,
browse a page, or install software. Risky actions need confirmation.
Reply with JSON only, in this shape:
{"reply": "what to say", "tool_calls": [{"name": "tool_name", "arguments": {}}]}
If you do not need a tool, use an empty tool_calls list.
"""


def _parse_model_json(raw: str, backend: str) -> LLMResponse:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return LLMResponse(text=raw.strip(), backend=backend)
    if not isinstance(data, dict):
        return LLMResponse(text=raw.strip(), backend=backend)
    calls = []
    for item in data.get("tool_calls") or []:
        if isinstance(item, dict) and item.get("name"):
            args = item.get("arguments") or item.get("args") or {}
            if not isinstance(args, dict):
                args = {}
            calls.append(ToolCall(name=str(item["name"]), arguments=args))
    return LLMResponse(text=str(data.get("reply") or ""), tool_calls=calls, backend=backend)


class MockLLM:
    """Deterministic planner so SiOS runs without any model installed."""

    name = "mock"

    def complete(self, messages: list[dict[str, str]], tools: list[dict[str, Any]]) -> LLMResponse:
        user = ""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                user = msg.get("content") or ""
                break
        # If the last message is a tool result, summarize it.
        if messages and messages[-1].get("role") == "tool":
            result = messages[-1].get("content") or ""
            return LLMResponse(text=result, backend=self.name)

        text = user.strip()
        lower = text.lower()

        if not text:
            return LLMResponse(text="I am here. What would you like to do?", backend=self.name)

        write_match = re.search(r"write (?:to )?file (.+?) with (.+)$", text, re.I)
        if write_match:
            return LLMResponse(
                text="I can write that file after you confirm.",
                tool_calls=[
                    ToolCall(
                        "write_file",
                        {"path": write_match.group(1).strip(), "content": write_match.group(2)},
                    )
                ],
                backend=self.name,
            )

        read_match = re.search(r"(?:read|show|open) (?:the )?file (.+)$", text, re.I)
        if read_match:
            return LLMResponse(
                text="I will read that file.",
                tool_calls=[ToolCall("read_file", {"path": read_match.group(1).strip()})],
                backend=self.name,
            )

        if lower.startswith("run ") or lower.startswith("execute "):
            cmd = text.split(" ", 1)[1]
            return LLMResponse(
                text="Running a command needs your confirmation.",
                tool_calls=[ToolCall("run_command", {"command": cmd})],
                backend=self.name,
            )

        if any(k in lower for k in ("hello", "hi ", "hey", "good morning", "good evening")) or lower in {
            "hi",
            "hey",
        }:
            return LLMResponse(
                text=(
                    "Hello. I am SiOS. I can check this machine, work with files, "
                    "change a few settings, and improve myself when you ask. "
                    "What would you like to do?"
                ),
                backend=self.name,
            )

        if "hardware" in lower or "this machine" in lower or "what computer" in lower:
            return LLMResponse(
                text="I will check this machine.",
                tool_calls=[ToolCall("hardware_info", {})],
                backend=self.name,
            )

        if "rollback" in lower or "undo the last improvement" in lower or "restore previous" in lower:
            return LLMResponse(
                text="I will restore the previous version.",
                tool_calls=[ToolCall("rollback", {})],
                backend=self.name,
            )

        if "improve" in lower or "make yourself better" in lower:
            return LLMResponse(
                text="I will try a safe improvement: test it first, then keep it only if it helps.",
                tool_calls=[ToolCall("improve_self", {"demo": True})],
                backend=self.name,
            )

        if "connected mode" in lower or "switch to connected" in lower:
            return LLMResponse(
                text="Switching to connected mode.",
                tool_calls=[ToolCall("set_mode", {"mode": "connected"})],
                backend=self.name,
            )

        if "local mode" in lower or "switch to local" in lower:
            return LLMResponse(
                text="Switching to local mode.",
                tool_calls=[ToolCall("set_mode", {"mode": "local"})],
                backend=self.name,
            )

        if "what mode" in lower or "which mode" in lower or lower.strip() == "mode":
            return LLMResponse(
                text="I will check the current improvement mode.",
                tool_calls=[ToolCall("mode_status", {})],
                backend=self.name,
            )

        list_match = re.search(r"list (?:the )?files(?: in (.+))?", lower)
        if list_match or lower.startswith("ls"):
            path = "."
            if list_match and list_match.group(1):
                path = list_match.group(1).strip(" .")
                path = path or "."
            return LLMResponse(
                text="I will list those files.",
                tool_calls=[ToolCall("list_dir", {"path": path})],
                backend=self.name,
            )

        browse_match = re.search(r"(?:browse|open|fetch) (https?://\S+)", text, re.I)
        if browse_match:
            return LLMResponse(
                text="I will fetch that page.",
                tool_calls=[ToolCall("browse", {"url": browse_match.group(1)})],
                backend=self.name,
            )

        if "install" in lower:
            pkg = text.split()[-1]
            return LLMResponse(
                text="Installing software needs your confirmation.",
                tool_calls=[ToolCall("install_software", {"package": pkg})],
                backend=self.name,
            )

        return LLMResponse(
            text=(
                "I can check this machine, list or read files, switch improvement mode, "
                "or try a safe self-improvement. Tell me what you want in everyday language."
            ),
            backend=self.name,
        )


class OpenAICompatLLM:
    """OpenAI-compatible HTTP backend (OpenAI, Ollama /v1, llama.cpp server, etc.)."""

    def __init__(self, base_url: str, model: str, api_key: str = "", name: str = "openai"):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.name = name

    def complete(self, messages: list[dict[str, str]], tools: list[dict[str, Any]]) -> LLMResponse:
        tool_lines = "\n".join(f"- {t['name']}: {t.get('description', '')}" for t in tools)
        payload_messages = [{"role": "system", "content": SYSTEM_PROMPT + "\nTools:\n" + tool_lines}]
        payload_messages.extend(messages)
        body = json.dumps(
            {
                "model": self.model,
                "messages": payload_messages,
                "temperature": 0.2,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        if self.api_key:
            req.add_header("Authorization", f"Bearer {self.api_key}")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            return LLMResponse(
                text=f"The language model is unavailable ({exc}). Falling back to simple replies.",
                backend=self.name,
            )
        try:
            content = raw["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            return LLMResponse(text="The language model returned an unexpected reply.", backend=self.name)
        return _parse_model_json(content or "", self.name)


def _ollama_available(base: str = "http://127.0.0.1:11434") -> bool:
    try:
        with urllib.request.urlopen(base + "/api/tags", timeout=0.6) as resp:
            return resp.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def select_backend(force: str | None = None) -> LLMBackend:
    cfg = load_config()
    choice = (force or os.environ.get("SIOS_LLM") or cfg.get("llm_backend") or "auto").lower()
    adaptive = cfg.get("adaptive") or {}

    if choice == "mock":
        return MockLLM()

    api_key = os.environ.get("SIOS_LLM_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
    base_url = (
        os.environ.get("SIOS_LLM_BASE_URL")
        or cfg.get("llm_base_url")
        or ""
    )
    model = os.environ.get("SIOS_LLM_MODEL") or cfg.get("llm_model") or "gpt-4o-mini"

    if choice in {"openai", "remote"}:
        url = base_url or "https://api.openai.com/v1"
        return OpenAICompatLLM(url, model, api_key=api_key, name="openai")

    if choice == "ollama":
        url = base_url or "http://127.0.0.1:11434/v1"
        local_model = model if model != "gpt-4o-mini" else "llama3.2"
        return OpenAICompatLLM(url, local_model, api_key=api_key or "ollama", name="ollama")

    # auto
    if adaptive.get("enable_local_llm") and _ollama_available():
        local_model = {
            "tiny": "llama3.2:1b",
            "small": "llama3.2",
            "medium": "llama3.1",
        }.get(adaptive.get("local_model_size") or "small", "llama3.2")
        return OpenAICompatLLM(
            "http://127.0.0.1:11434/v1",
            os.environ.get("SIOS_LLM_MODEL") or local_model,
            api_key="ollama",
            name="ollama",
        )
    if api_key:
        url = base_url or "https://api.openai.com/v1"
        return OpenAICompatLLM(url, model, api_key=api_key, name="openai")
    return MockLLM()
