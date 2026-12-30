"""Pluggable language-model backends, including a no-model mock."""

from __future__ import annotations

import json
import os
import re
import time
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

    def _file_task_rules(self, text: str) -> LLMResponse | None:
        sum_match = re.match(r"^(?:please\s+)?(?:summarize|give\s+(?:me\s+)?a\s+summary\s+of)\s+(?:the\s+file\s+)?(.+)$", text, re.I)
        if sum_match:
            return LLMResponse(
                text="I will read that file to summarize it.",
                tool_calls=[ToolCall("read_file", {"path": sum_match.group(1).strip(" .?!\"'")})],
                backend=self.name,
            )

        read_match = re.search(r"^(?:please\s+)?(?:read|show|cat)\s+(?:the\s+file\s+)?((?:~|/)\S+|\S+\.\w+)\s*[?.!]*$", text, re.I)
        if not read_match:
            read_match = re.search(r"(?:read|show|open) (?:the )?file (.+)$", text, re.I)
        if read_match:
            return LLMResponse(
                text="I will read that file.",
                tool_calls=[ToolCall("read_file", {"path": read_match.group(1).strip(" .?!\"'")})],
                backend=self.name,
            )

        count_match = re.search(
            r"count\s+(?:how\s+many\s+)?(?:\.?([a-z0-9]+?)s?\s+)?(?:files?\s+)?(?:are\s+)?in\s+(?:my\s+)?(.+?)[?.!]*$",
            text,
            re.I,
        )
        if count_match:
            ext_raw = (count_match.group(1) or "").strip().lower()
            folder_raw = count_match.group(2).strip(" .?!\"'")
            if folder_raw.lower() in {"documents", "downloads", "desktop", "pictures", "music", "videos"}:
                folder_raw = f"~/{folder_raw.capitalize()}"
            args_c: dict[str, Any] = {"path": folder_raw}
            if ext_raw and ext_raw not in {"all", "total", "any"}:
                args_c["extension"] = ext_raw
            return LLMResponse(
                text="I will count those files.",
                tool_calls=[ToolCall("count_files", args_c)],
                backend=self.name,
            )

        ren_match = re.search(
            r"rename\s+(?:all\s+)?(\.[a-z0-9]+)\s+files?\s+in\s+(.+?)\s+to\s+add\s+(\S+)",
            text,
            re.I,
        )
        if ren_match:
            return LLMResponse(
                text="Renaming files needs your confirmation.",
                tool_calls=[
                    ToolCall(
                        "batch_rename",
                        {
                            "extension": ren_match.group(1).strip(),
                            "path": ren_match.group(2).strip(" .?!\"'"),
                            "suffix": ren_match.group(3).strip(" .?!\"'"),
                        },
                    )
                ],
                backend=self.name,
            )

        return None

    def complete(self, messages: list[dict[str, str]], tools: list[dict[str, Any]]) -> LLMResponse:
        user = ""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                user = msg.get("content") or ""
                break
        # If the last message is a tool result, summarize it.
        if messages and messages[-1].get("role") == "tool":
            result = (messages[-1].get("content") or "").strip()
            tool_name = str(messages[-1].get("name") or "")
            if tool_name == "read_file" and user.lower().startswith(("summarize", "summary of")):
                if result.lower().startswith(("i will not read", "refused:", "i cannot read")):
                    return LLMResponse(text=result, backend=self.name)
                lines = [ln.strip() for ln in result.splitlines() if ln.strip()]
                snippet = " ".join(lines)[:280]
                if len(" ".join(lines)) > 280:
                    snippet = snippet.rstrip() + "..."
                return LLMResponse(text=f"Summary: {snippet}" if snippet else "That file is empty.", backend=self.name)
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

        file_rule = self._file_task_rules(text)
        if file_rule is not None:
            return file_rule

        if re.search(r"^(?:please\s+)?(?:run|execute|open|launch|start)\s+(?:this\s+|the\s+)?\S+\.(?:exe|msi|dmg|pkg|appimage|deb)\b", lower) \
                or re.search(r"^(?:please\s+)?(?:open|launch)\s+(?:this|that|it)\b", lower) \
                or re.search(r"^(?:please\s+)?open\s+(?!the file\b|https?://)\S+", lower) \
                or re.search(r"^(?:i\s+)?(?:need|want)\s+(?:to\s+use\s+)?(?!to\b|you\b).+", lower) and not re.search(r"help|undo", lower):
            return LLMResponse(
                text="",
                tool_calls=[ToolCall("open_anything", {"target": text})],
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

        if "ants" in lower or "ant " in lower or "hive" in lower or "honey" in lower or "left my pc" in lower:
            if re.search(r"\b(what .* send|what did ants send|left my pc|ledger|outgoing)\b", lower):
                return LLMResponse(text="", tool_calls=[ToolCall("hive_control", {"action": "ledger"})], backend=self.name)
            if re.search(r"\b(proof|prove|is ants private|privacy proof)\b", lower):
                return LLMResponse(text="", tool_calls=[ToolCall("hive_control", {"action": "proof"})], backend=self.name)
            if re.search(r"\b(peers|bootstrap|seeds)\b", lower):
                return LLMResponse(text="", tool_calls=[ToolCall("hive_control", {"action": "peers"})], backend=self.name)
            if re.search(r"\b(off|disable|turn off|stop|leave)\b", lower):
                return LLMResponse(text="", tool_calls=[ToolCall("hive_control", {"level": "off"})], backend=self.name)
            if re.search(r"\b(receive|just receive|pull only|receive only)\b", lower):
                return LLMResponse(text="", tool_calls=[ToolCall("hive_control", {"level": "receive"})], backend=self.name)
            if re.search(r"\b(full|full ant|full bee|join|turn .* on|enable)\b", lower):
                return LLMResponse(text="", tool_calls=[ToolCall("hive_control", {"level": "full"})], backend=self.name)
            if re.search(r"\b(what .* shared|did i share|shared)\b", lower):
                return LLMResponse(text="", tool_calls=[ToolCall("hive_control", {"action": "shared"})], backend=self.name)
            if re.search(r"\b(audit|privacy check|scan)\b", lower):
                return LLMResponse(text="", tool_calls=[ToolCall("hive_control", {"action": "audit"})], backend=self.name)
            if re.search(r"\b(impact|honey|rank|badge|genesis)\b", lower):
                return LLMResponse(text="", tool_calls=[ToolCall("hive_control", {"action": "impact"})], backend=self.name)
            return LLMResponse(text="", tool_calls=[ToolCall("hive_control", {"action": "status"})], backend=self.name)

        comfort_set = re.search(r"\b(quiet|balanced|turbo)(?: mode)?\b", lower)
        if comfort_set and re.search(r"\b(mode|comfort|no-lag|no lag|switch|set|use)\b", lower):
            from sios.comfort.budget import set_mode as _set_comfort

            _set_comfort(comfort_set.group(1))
            return LLMResponse(text=f"No-lag mode set to {comfort_set.group(1)}.", backend=self.name)
        if re.search(r"\b(comfort|no-lag|no lag|lagging|is it laggy|holding back)\b", lower) or lower in {"lag", "comfort"}:
            from sios.comfort.budget import compute, describe, get_mode
            from sios.comfort.sensors import sample

            return LLMResponse(text=describe(compute(sample(), get_mode())), backend=self.name)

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

        if re.search(r"^(uninstall|remove)\s+", lower) and "file" not in lower:
            pkg = re.sub(r"^(uninstall|remove)\s+(the\s+)?", "", text, flags=re.I).strip(" .!")
            return LLMResponse(
                text="Removing software needs your confirmation.",
                tool_calls=[ToolCall("remove_software", {"package": pkg})],
                backend=self.name,
            )

        if "install" in lower:
            pkg = text.split()[-1]
            return LLMResponse(
                text="Installing software needs your confirmation.",
                tool_calls=[ToolCall("install_software", {"package": pkg})],
                backend=self.name,
            )

        # ---- Milestone 1 rules: everyday tasks (checked before the generic fallback) ----
        rule = self._m1_rules(text, lower)
        if rule is not None:
            return rule

        return LLMResponse(
            text=(
                "I can check this machine, list or read files, switch improvement mode, "
                "or try a safe self-improvement. Tell me what you want in everyday language."
            ),
            backend=self.name,
        )

    def _m1_rules(self, text: str, lower: str) -> LLMResponse | None:
        def call(name: str, /, **args: Any) -> LLMResponse:
            return LLMResponse(text="", tool_calls=[ToolCall(name, args)], backend=self.name)

        def path_in(default: str = "") -> str:
            m = re.search(r"\b(downloads|documents|desktop|pictures|home)\b", lower)
            if m:
                return m.group(1)
            m = re.search(r"(?:in|from|of|inside)\s+(?:the\s+)?(?:folder\s+)?([~./][\w./~-]+)", text)
            return m.group(1) if m else default

        if re.search(r"\b(check my drivers|scan drivers|missing drivers|hardware autopilot|install drivers|fix drivers)\b", lower):
            return call("hardware_autopilot", action="scan")

        if re.search(r"\b(bring over my files|import my (?:old )?files|copy files from (?:windows|macos|old os)|old os import)\b", lower):
            return call("old_os_import", action="offer", old_os="Windows")

        if re.search(
            r"(go back to the (?:old|previous) (?:brain|model)|old brain|rollback (?:brain|model)|revert (?:brain|model)|previous (?:brain|model)|"
            r"reviens au mod[èe]le pr[ée]c[ée]dent|reviens [àa] l'ancien cerveau|annule le changement de mod[èe]le|"
            r"вернись к предыдущей модели|вернись к старому мозгу|откати модель)",
            lower,
        ):
            return call("brain_control", action="rollback")

        if re.search(
            r"(upgrade (?:my |your |the )?(?:brain|ai|model)|better model|scout models|check for new models|"
            r"mets [àa] jour ton cerveau|am[ée]liore ton (?:ia|mod[èe]le)|cherche un meilleur mod[èe]le|"
            r"обнови (?:свой )?(?:мозг|ии|модель)|найди лучшую модель)",
            lower,
        ):
            return call("brain_control", action="upgrade")

        if re.search(r"(unpin (?:the )?(?:brain|model)|d[ée]s[ée]pingle ce mod[èe]le|открепи модель)", lower):
            return call("brain_control", action="unpin")

        if re.search(r"(pin (?:this |the )?(?:brain|model)|[ée]pingle ce mod[èe]le|закрепи эту модель)", lower):
            return call("brain_control", action="pin")

        if re.search(
            r"(brain status|which (?:brain|ai|model)|what (?:ai|model) are you using|what model|"
            r"quel mod[èe]le utilises|quelle ia utilises|statut du cerveau|"
            r"какую модель ты используешь|какой ии ты используешь|статус мозга)",
            lower,
        ):
            return call("brain_control", action="status")

        if re.search(r"\b(remember|note that)\b", lower) and not lower.startswith("do you remember"):
            fact = re.sub(r"^.*?\b(remember( that)?|note that)\b[:,]?\s*", "", text, flags=re.I).strip()
            return call("remember", fact=fact)
        if re.search(r"what do you (remember|know) about me|what('s| is) my name|do you remember|my preferences", lower):
            q = "name" if "name" in lower else ""
            return call("recall", query=q)
        if lower.startswith("forget"):
            return call("forget", query=re.sub(r"^forget( about)?\s*", "", text, flags=re.I))

        m_ug = re.search(
            r"(?:undo\s+everything(?:\s+you\s+did)?\s+for|undo\s+goal|annule\s+tout(?:\s+ce\s+que\s+tu\s+as\s+fait)?\s+pour|отмени\s+вс[её](?:\s+что\s+ты\s+сделал)?\s+для)\s+(.+)",
            text,
            re.I,
        )
        if m_ug:
            return call("undo", goal=m_ug.group(1).strip(" .!?"))

        if re.search(r"recent changes|what did you change|what have you changed|history of changes", lower):
            return call("recent_changes")

        if re.search(r"disk space|taking (up )?(my |the )?(disk|space|storage)|biggest (files|folders)|large files|what.s using.*disk", lower):
            return call("disk_usage", path=path_in("home"))
        if re.search(r"\bram\b|memory do i have|how much memory", lower):
            return call("system_info", topic="memory")
        if re.search(r"\bcpu\b|processor", lower) and "hardware" not in lower:
            return call("system_info", topic="cpu")
        if re.search(r"battery", lower):
            return call("system_info", topic="battery")
        if re.search(r"free (disk )?space|disk free|storage left|how much (disk|storage)", lower):
            return call("system_info", topic="disk")

        if re.search(r"organi[sz]e|sort .* by type|tidy( up)?", lower):
            return call("organize_folder", path=path_in("Downloads"))

        m = re.search(r"(?:find|search for|where is|locate)\s+(?:the\s+|my\s+)?(?:file\s+)?(?:called\s+|named\s+)?(.+?)(?:\s+(?:in|inside)\s+.+)?[?.!]*$", text, re.I)
        if m and not re.search(r"\b(software|app|program|package|web|online|internet)\b", lower):
            return call("find_files", query=m.group(1).strip("'\""))

        m = re.search(r"(?:move|rename)\s+(?:the\s+)?(?:file\s+)?(\S+)\s+(?:to|as|into)\s+(\S+)", text, re.I)
        if m:
            return call("move_file", source=m.group(1), destination=m.group(2))
        m = re.search(r"copy\s+(?:the\s+)?(?:file\s+)?(\S+)\s+(?:to|into)\s+(\S+)", text, re.I)
        if m:
            return call("copy_file", source=m.group(1), destination=m.group(2))
        m = re.search(r"(?:delete|remove)\s+(?:the\s+)?file\s+(\S+)", text, re.I)
        if m:
            return call("delete_file", path=m.group(1).rstrip(".?!"))
        m = re.search(r"(?:create|make)\s+(?:a\s+)?folder\s+(?:called\s+|named\s+)?(\S+)", text, re.I)
        if m:
            return call("make_folder", path=m.group(1).rstrip(".?!"))

        m = re.search(r"(?:search|look)\s+(?:the\s+web\s+)?(?:for\s+)?(?:software|apps?|programs?|packages?)\s+(?:for\s+|called\s+)?(.+)", text, re.I)
        if m:
            return call("search_software", query=m.group(1).strip("?.! "))
        if re.search(r"^(uninstall|remove)\s+", lower) and "file" not in lower:
            pkg = re.sub(r"^(uninstall|remove)\s+(the\s+)?", "", text, flags=re.I).strip(" .!")
            return call("remove_software", package=pkg)
        if re.search(r"is .* installed|what.*installed|installed (software|packages|apps)", lower):
            m = re.search(r"is\s+(.+?)\s+installed", text, re.I)
            return call("list_installed", query=m.group(1).strip() if m else "")
        if "install" in lower:
            pkg = re.sub(r"^.*?\binstall\s+(the\s+)?", "", text, flags=re.I).strip(" .!?")
            return call("install_software", package=pkg)

        m = re.search(r"(?:search|google|look up)\s+(?:the web |online |the internet )?(?:for\s+)?(.+)", text, re.I)
        if m:
            return call("web_search", query=m.group(1).strip("?.! "))

        from sios.goals.intents import parse_goal_intent

        goal_intent = parse_goal_intent(text)
        if goal_intent is not None and goal_intent.goal_id != "open_file":
            return call("run_goal", goal=text)
        return None


class LocalOnlyRefusalLLM(LLMBackend):
    """Fail-closed local-only backend returned when cloud LLM is requested in Local mode."""

    name = "local_only"
    supports_native_tools = False

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
        return LLMResponse(
            text="Local mode is active: cloud AI backends (like OpenAI) are blocked. Start Ollama locally or switch to Hybrid/Cloud mode explicitly.",
            tool_calls=[],
            backend=self.name,
        )


def _is_remote_url(url: str) -> bool:
    low = (url or "").strip().lower()
    return not (low.startswith("http://127.0.0.1") or low.startswith("http://localhost") or low.startswith("http://[::1]"))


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


OLLAMA_BASE = "http://127.0.0.1:11434"

# Model choice per hardware tier size (see hardware.adapt).
MODEL_PREFERENCES: dict[str, list[str]] = {
    "tiny": ["qwen2.5:1.5b", "qwen2.5:0.5b", "llama3.2:1b", "qwen2.5:3b"],
    "small": ["qwen2.5:3b", "qwen2.5:1.5b", "llama3.2", "llama3.2:1b"],
    "medium": ["qwen2.5:7b", "qwen2.5:3b", "llama3.1", "qwen2.5:1.5b"],
}

AGENT_SYSTEM_PROMPT = """You are SiOS, a calm and friendly assistant that runs this Linux computer for the user.
Rules:
- You have working local tools (read_file, count_files, list_dir, find_files, disk_usage, batch_rename, personal_recipe, hardware_info, remember, recall, forget). Always call the matching tool instead of saying you cannot access files. Never guess facts about the computer or files; call a tool.
- Use one tool at a time, then look at its result.
- When the tool result answers the request, reply to the user in one or two short, plain sentences. No jargon.
- If a tool says something failed or was refused, tell the user simply and suggest what to do next.
- If the user tells you something about themselves (name, preferences), call remember.
- Reply in the user's language.
"""


def _maybe_start_local_ollama(base: str) -> None:
    """Start a user-owned ollama serve once, only when local AI is actually requested.

    Weak PCs do not start ollama at boot. The model store is writable by the
    desktop user so this does not need sudo. No-op for mock backends, remote
    bases, or when the binary is absent.
    """
    if os.environ.get("SIOS_LLM", "").strip().lower() == "mock":
        return
    if os.environ.get("SIOS_OLLAMA_ON_DEMAND", "1").strip().lower() in {"0", "false", "no"}:
        return
    if "127.0.0.1" not in base and "localhost" not in base:
        return
    import shutil
    import subprocess

    binary = shutil.which("ollama") or ("/usr/local/bin/ollama" if os.path.isfile("/usr/local/bin/ollama") else "")
    if not binary:
        return
    env = dict(os.environ)
    env.setdefault("OLLAMA_HOST", "127.0.0.1:11434")
    env.setdefault("OLLAMA_MODELS", "/var/lib/ollama/models")
    try:
        subprocess.Popen(
            [binary, "serve"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return


def ollama_models(base: str = OLLAMA_BASE, timeout: float = 0.8) -> list[str] | None:
    """Installed Ollama model names, or None if Ollama is not running."""
    try:
        with urllib.request.urlopen(base + "/api/tags", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return None
    names = []
    for m in data.get("models") or []:
        name = m.get("name") or m.get("model")
        if name:
            names.append(str(name))
    return names


def _ollama_available(base: str = OLLAMA_BASE) -> bool:
    return ollama_models(base) is not None


def choose_ollama_model(installed: list[str], size: str | None, override: str | None = None) -> str | None:
    """Pick the best installed model for the hardware size."""
    have = set(installed) | {n.split(":")[0] for n in installed if n.endswith(":latest")}
    if override:
        return override if (override in have or f"{override}:latest" in installed) else None
    for candidate in MODEL_PREFERENCES.get(size or "small", MODEL_PREFERENCES["small"]):
        if candidate in have:
            return candidate
    # Fall back to any installed model, smallest name first.
    if installed:
        return sorted(installed)[0]
    return None


def choose_planner_model(
    installed: list[str],
    tier_or_size: str | None = None,
    override: str | None = None,
) -> str | None:
    """Pick the best installed local planner model for the hardware tier (1.5b on weak tiers)."""
    key = (tier_or_size or "small").strip().lower()
    if key in {"nano", "lite", "weak", "tiny"}:
        size = "tiny"
    elif key in {"performance", "strong", "medium"}:
        size = "medium"
    else:
        size = "small"
    return choose_ollama_model(installed, size, override=override)


def unload_ollama_model(
    model: str,
    base: str = OLLAMA_BASE,
    timeout: float = 2.0,
) -> bool:
    """Ask Ollama to unload a model immediately (keep_alive=0) when idle."""
    name = (model or "").strip()
    if not name:
        return False
    body = {"model": name, "messages": [], "keep_alive": 0, "stream": False}
    req = urllib.request.Request(
        base.rstrip("/") + "/api/chat",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
        return True
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _tools_payload(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for t in tools:
        params = json.loads(json.dumps(t.get("parameters") or {"type": "object", "properties": {}}))
        for prop in (params.get("properties") or {}).values():
            if isinstance(prop.get("description"), str):
                prop["description"] = prop["description"].lstrip("!")
        out.append(
            {
                "type": "function",
                "function": {"name": t["name"], "description": t.get("description", ""), "parameters": params},
            }
        )
    return out


def _native_messages(messages: list[dict[str, Any]], system: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for m in messages:
        role = m.get("role", "user")
        item: dict[str, Any] = {"role": role, "content": m.get("content") or ""}
        if role == "assistant" and m.get("tool_calls"):
            item["tool_calls"] = [
                {"type": "function", "function": {"name": c["name"], "arguments": c.get("arguments") or {}}}
                for c in m["tool_calls"]
            ]
        out.append(item)
    return out



@dataclass
class HardwareLLMProfile:
    """Bounded local LLM tuning profile sized to the machine's hardware tier."""

    tier_label: str  # "weak" | "mid" | "strong"
    num_ctx: int
    num_thread: int
    num_predict: int
    timeout_s: float
    keep_alive: str
    use_mmap: bool
    num_gpu: int
    plain_summary: str

    def ollama_options(self) -> dict[str, Any]:
        return {
            "temperature": 0.1,
            "num_ctx": self.num_ctx,
            "num_thread": self.num_thread,
            "num_predict": self.num_predict,
            "num_gpu": self.num_gpu,
            "use_mmap": self.use_mmap,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier_label": self.tier_label,
            "num_ctx": self.num_ctx,
            "num_thread": self.num_thread,
            "num_predict": self.num_predict,
            "timeout_s": self.timeout_s,
            "keep_alive": self.keep_alive,
            "use_mmap": self.use_mmap,
            "num_gpu": self.num_gpu,
            "plain_summary": self.plain_summary,
        }


def hardware_llm_profile(hw: Any = None, *, tier: str | None = None) -> HardwareLLMProfile:
    """Compute a responsive, hardware-tiered Ollama profile for weak, mid, or strong PCs."""
    if hw is None:
        try:
            from sios.hardware import detect_hardware

            hw = detect_hardware()
        except (ImportError, OSError, ValueError):
            hw = None
    ram_mb = int(getattr(hw, "ram_mb", 0) or (hw.get("ram_mb", 0) if isinstance(hw, dict) else 0) or 0)
    cores = int(getattr(hw, "cpu_cores", 0) or (hw.get("cpu_cores", 0) if isinstance(hw, dict) else 0) or 2)
    gpus = getattr(hw, "gpus", None) if hw is not None and not isinstance(hw, dict) else (hw.get("gpus") if isinstance(hw, dict) else None)
    has_discrete_gpu = False
    for g in gpus or []:
        name = str(getattr(g, "name", "") if not isinstance(g, dict) else g.get("name", "")).lower()
        vram = int(getattr(g, "vram_mb", 0) or getattr(g, "memory_mb", 0) or (g.get("vram_mb", 0) or g.get("memory_mb", 0) if isinstance(g, dict) else 0) or 0)
        if vram >= 3500 or any(k in name for k in ("nvidia", "rtx", "gtx", "radeon rx")):
            has_discrete_gpu = True
            break

    norm_tier = (tier or "").strip().lower()
    if norm_tier in {"weak", "nano", "lite"} or (not norm_tier and ((ram_mb and ram_mb <= 4500) or cores <= 2)):
        threads = max(1, min(2, cores - 1 if cores > 1 else 1))
        return HardwareLLMProfile(
            tier_label="weak",
            num_ctx=2048,
            num_thread=threads,
            num_predict=256,
            timeout_s=45.0,
            keep_alive="2m",
            use_mmap=True,
            num_gpu=0,
            plain_summary="Light mode for this PC: compact memory use so the desktop stays smooth.",
        )
    if norm_tier in {"strong", "performance", "workstation", "ultra"} or (
        not norm_tier and (has_discrete_gpu or (ram_mb >= 12288 and cores >= 8))
    ):
        threads = max(4, min(12, cores - 2 if cores > 4 else cores))
        return HardwareLLMProfile(
            tier_label="strong",
            num_ctx=8192,
            num_thread=threads,
            num_predict=1024,
            timeout_s=150.0,
            keep_alive="30m",
            use_mmap=True,
            num_gpu=99 if has_discrete_gpu else 0,
            plain_summary="Full-speed mode for this PC: larger context and parallel processing.",
        )
    threads = max(2, min(6, cores - 2 if cores > 3 else max(1, cores - 1)))
    return HardwareLLMProfile(
        tier_label="mid",
        num_ctx=4096,
        num_thread=threads,
        num_predict=512,
        timeout_s=90.0,
        keep_alive="10m",
        use_mmap=True,
        num_gpu=0,
        plain_summary="Balanced mode for this PC: quick replies with room for longer tasks.",
    )


class OllamaLLM:
    """Local Ollama backend using native tool calling (/api/chat with tools)."""

    name = "ollama"
    supports_native_tools = True

    def __init__(
        self,
        model: str,
        base: str = OLLAMA_BASE,
        timeout: float | None = None,
        num_ctx: int | None = None,
        hw_profile: HardwareLLMProfile | None = None,
    ):
        self.model = model
        self.base = base.rstrip("/")
        self.hw_profile = hw_profile or hardware_llm_profile()
        self.timeout = float(timeout) if timeout is not None else self.hw_profile.timeout_s
        self.num_ctx = int(num_ctx) if num_ctx is not None else self.hw_profile.num_ctx
        self.num_ctx_fixed = "SIOS_NUM_CTX" in os.environ or num_ctx is not None
        if "SIOS_NUM_CTX" in os.environ:
            try:
                self.num_ctx = int(os.environ["SIOS_NUM_CTX"])
            except ValueError:
                pass
        self.last_stats: dict[str, Any] = {}
        self.last_budget: dict[str, Any] = {}
        self.last_placement: dict[str, Any] = {}
        self.model_pinned = False

    on_token: Any = None  # optional callback(str) for streamed replies

    def _plan(self) -> tuple[dict[str, Any], str]:
        """Comfort-budget options for this call: threads, context, GPU layers, mmap, keep_alive."""
        options: dict[str, Any] = self.hw_profile.ollama_options()
        options["num_ctx"] = self.num_ctx
        keep_alive = self.hw_profile.keep_alive
        try:
            from sios.comfort import enforce

            if not enforce.enabled():
                return options, keep_alive
            from sios.comfort.budget import compute, get_mode
            from sios.comfort.placement import choose, detect_accelerators
            from sios.comfort.sensors import sample

            reading = sample()
            budget = compute(reading, get_mode())
            tier = None
            try:
                from sios.config import load_config

                tier = (load_config().get("adaptive") or {}).get("tier")
            except (ImportError, OSError, ValueError):
                tier = None
            installed = ollama_models(self.base) or [self.model]
            placement = choose(
                reading, budget, installed, preferred=self.model, tier=tier, accel=detect_accelerators()
            )
            # Live placement may pick a smaller installed model when RAM is short,
            # or a bigger one in turbo on a strong, idle machine. An explicit model choice is kept.
            if (
                placement.model
                and placement.model != self.model
                and not os.environ.get("SIOS_LLM_MODEL")
                and not getattr(self, "model_pinned", False)
            ):
                self.model = placement.model
            if not self.num_ctx_fixed:
                options["num_ctx"] = placement.num_ctx
            options["num_thread"] = placement.num_thread
            options["num_gpu"] = placement.num_gpu
            options["use_mmap"] = placement.use_mmap
            keep_alive = placement.keep_alive
            self.last_budget = budget.to_dict()
            self.last_placement = placement.to_dict()
            enforce.tune_ollama(budget, self.base)
        except (ImportError, OSError, RuntimeError):
            pass
        return options, keep_alive

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        json_mode: bool = False,
        json_schema: dict[str, Any] | None = None,
        max_tokens: int | None = None,
        keep_alive: str | int | None = None,
        temperature: float | None = None,
        timeout: float | None = None,
        num_ctx: int | None = None,
    ) -> LLMResponse:
        caller_system = next((m.get("content") or "" for m in messages if m.get("role") == "system"), None)
        if caller_system is not None and not tools:
            system = caller_system
            convo = [m for m in messages if m.get("role") not in ("memory", "system")]
        else:
            system = AGENT_SYSTEM_PROMPT
            extra = [m for m in messages if m.get("role") == "memory"]
            if extra:
                system += "\nWhat you know about the user:\n" + "\n".join(m.get("content", "") for m in extra)
            convo = [m for m in messages if m.get("role") != "memory"]
        if tools:
            try:
                from sios.comfort.toolpick import pick

                tools = pick(convo, tools)
            except (ImportError, OSError, ValueError):
                pass
        options, planned_keep_alive = self._plan()
        eff_keep_alive = planned_keep_alive if keep_alive is None else keep_alive
        if max_tokens is not None or temperature is not None or num_ctx is not None:
            options = dict(options)
            if max_tokens is not None:
                options["num_predict"] = int(max_tokens)
            if temperature is not None:
                options["temperature"] = float(temperature)
            if num_ctx is not None:
                options["num_ctx"] = max(256, int(num_ctx))
        structured = bool(json_mode or json_schema is not None)
        stream = (not structured) and self.on_token is not None and os.environ.get("SIOS_STREAM", "on") != "off"
        body: dict[str, Any] = {
            "model": self.model,
            "messages": _native_messages(convo, system),
            "stream": stream,
            "keep_alive": eff_keep_alive,
            "options": options,
        }
        if tools:
            body["tools"] = _tools_payload(tools)
        if json_schema is not None:
            body["format"] = json_schema
        elif json_mode:
            body["format"] = "json"
        started = time.monotonic()
        first_token_s: float | None = None

        def _make_req(payload: dict[str, Any]) -> urllib.request.Request:
            return urllib.request.Request(
                self.base + "/api/chat",
                data=json.dumps(payload).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json"},
            )

        eff_timeout = self.timeout if timeout is None else max(0.5, float(timeout))

        def _open_chat() -> Any:
            try:
                return urllib.request.urlopen(_make_req(body), timeout=eff_timeout)
            except urllib.error.HTTPError as exc:
                if exc.code == 400 and json_schema is not None:
                    fallback_body = dict(body)
                    fallback_body["format"] = "json"
                    return urllib.request.urlopen(_make_req(fallback_body), timeout=eff_timeout)
                raise

        try:
            with _open_chat() as resp:
                if stream:
                    raw: dict[str, Any] = {"message": {"content": "", "tool_calls": []}}
                    parts: list[str] = []
                    shown = False
                    for line in resp:
                        if not line.strip():
                            continue
                        chunk = json.loads(line.decode("utf-8"))
                        msg = chunk.get("message") or {}
                        piece = msg.get("content") or ""
                        if piece:
                            if first_token_s is None:
                                first_token_s = time.monotonic() - started
                            parts.append(piece)
                            # Stream only plain replies; hide tool-call JSON from the user.
                            joined = "".join(parts).lstrip()
                            if not joined.startswith("{") and "<tool_call>" not in joined:
                                self.on_token(piece)
                                shown = True
                        if msg.get("tool_calls"):
                            raw["message"]["tool_calls"].extend(msg["tool_calls"])
                        if chunk.get("done"):
                            raw.update({k: v for k, v in chunk.items() if k != "message"})
                    raw["message"]["content"] = "".join(parts)
                    raw["_shown"] = shown
                else:
                    raw = json.loads(resp.read().decode("utf-8"))
                    first_token_s = time.monotonic() - started
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
            # Friendly fallback: the rule-based planner keeps the chat working.
            fallback = MockLLM().complete(convo, tools)
            fallback.backend = "mock (ollama unavailable)"
            return fallback
        self.last_stats = {
            k: raw.get(k)
            for k in ("total_duration", "load_duration", "prompt_eval_count", "prompt_eval_duration",
                      "eval_count", "eval_duration")
        }
        self.last_stats["first_token_s"] = first_token_s
        self.last_stats["wall_s"] = time.monotonic() - started
        self.last_stats["tools_sent"] = len(tools)
        self.last_stats["streamed"] = bool(stream and raw.get("_shown"))
        message = raw.get("message") or {}
        calls: list[ToolCall] = []
        for c in message.get("tool_calls") or []:
            fn = c.get("function") or {}
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            if fn.get("name"):
                calls.append(ToolCall(name=str(fn["name"]), arguments=args if isinstance(args, dict) else {}))
        content = (message.get("content") or "").strip()
        try:
            from sios.brain.adapters import clean_model_output

            content = clean_model_output(content, self.model, json_mode=json_mode)
        except (ImportError, OSError, ValueError):
            pass
        if not calls and content.startswith("{") and "tool_calls" in content:
            return _parse_model_json(content, self.name)
        if not calls and "<tool_call>" in content:
            for block in re.findall(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", content, re.S):
                try:
                    obj = json.loads(block)
                    calls.append(ToolCall(str(obj.get("name")), obj.get("arguments") or {}))
                except (json.JSONDecodeError, AttributeError):
                    continue
            content = re.sub(r"<tool_call>.*?</tool_call>", "", content, flags=re.S).strip()
        return LLMResponse(text=content, tool_calls=calls, backend=self.name)


def describe_backend(backend: LLMBackend) -> str:
    model = getattr(backend, "model", "")
    return f"{backend.name}{f' ({model})' if model else ''}"


def select_backend(force: str | None = None) -> LLMBackend:
    cfg = load_config()
    choice = (force or os.environ.get("SIOS_LLM") or cfg.get("llm_backend") or "auto").lower()
    adaptive = cfg.get("adaptive") or {}

    if choice == "mock":
        return MockLLM()

    api_key = os.environ.get("SIOS_LLM_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
    base_url = os.environ.get("SIOS_LLM_BASE_URL") or cfg.get("llm_base_url") or ""
    model = os.environ.get("SIOS_LLM_MODEL") or cfg.get("llm_model") or ""
    if not model:
        try:
            from sios.brain.manager import brain_state_path, load_brain_state

            if brain_state_path().is_file():
                bstate = load_brain_state()
                model = str(bstate.get("pinned_model") or bstate.get("active_model") or "")
        except (ImportError, OSError, ValueError):
            pass
    ollama_base = base_url.removesuffix("/v1") if base_url and choice == "ollama" else OLLAMA_BASE

    def ollama_backend(require_enabled: bool) -> LLMBackend | None:
        installed = ollama_models(ollama_base)
        if installed is None:
            _maybe_start_local_ollama(ollama_base)
            for _ in range(12):
                time.sleep(0.25)
                installed = ollama_models(ollama_base)
                if installed is not None:
                    break
        if installed is None:
            return None
        if require_enabled and not adaptive.get("enable_local_llm", True):
            # Allow tiny offline fallback models (e.g. 0.5b) even on nano hardware
            tiny = [m for m in installed if "0.5b" in m.lower() or "tiny" in m.lower()]
            if not tiny:
                return None
            installed = tiny
        picked = choose_ollama_model(installed, adaptive.get("local_model_size"), model or None)
        if not picked:
            return None
        backend = OllamaLLM(picked, base=ollama_base)
        backend.model_pinned = bool(model)
        return backend

    local_only = str(cfg.get("mode") or "local").strip().lower() == "local"

    if choice in {"openai", "remote"}:
        url = base_url or "https://api.openai.com/v1"
        if local_only and _is_remote_url(url):
            return LocalOnlyRefusalLLM()
        return OpenAICompatLLM(url, model or "gpt-4o-mini", api_key=api_key, name="openai")

    if choice == "ollama":
        backend = ollama_backend(require_enabled=False)
        if backend:
            return backend
        if local_only:
            return LocalOnlyRefusalLLM() if api_key else MockLLM()
        if api_key:
            return OpenAICompatLLM(base_url or "https://api.openai.com/v1", model or "gpt-4o-mini", api_key=api_key, name="openai")
        return MockLLM()

    # auto: local model sized for this hardware tier -> (remote API ONLY if not in local mode) -> mock
    if not adaptive:
        try:
            from sios.hardware import adapt, detect_hardware

            adaptive = adapt(detect_hardware()).to_dict()
        except (ImportError, OSError, ValueError):
            adaptive = {}
    backend = ollama_backend(require_enabled=True)
    if backend:
        return backend
    if api_key and not local_only:
        url = base_url or "https://api.openai.com/v1"
        return OpenAICompatLLM(url, model or "gpt-4o-mini", api_key=api_key, name="openai")
    return LocalOnlyRefusalLLM() if (api_key and local_only) else MockLLM()
