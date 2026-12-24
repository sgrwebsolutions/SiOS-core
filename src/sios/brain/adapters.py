"""Per-model-family prompt adapters for SiOS (ADR 0021 / ADR 0036).

SiOS can swap its local AI brain across different model families (Qwen, Llama,
Gemma, Phi, Mistral, SmolLM, etc.) without changing user knowledge or breaking
JSON / tool-calling behavior. Each family gets a small adapter describing:
- system prompt framing & JSON strictness hint
- native tool-calling vs JSON-block preference
- default temperature & stop tokens
- output cleanup (markdown fences, stray prose around JSON, thinking blocks)
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class ModelPromptAdapter:
    family: str
    system_prefix: str = ""
    json_instruction: str = "Respond with a single valid JSON object only, with no markdown fences or extra text."
    tool_style: str = "native"  # "native" | "json_block"
    supports_native_tools: bool = True
    temperature: float = 0.1
    stop_tokens: tuple[str, ...] = ()
    strip_markdown_fences: bool = True

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["stop_tokens"] = list(self.stop_tokens)
        return d


_ADAPTERS: dict[str, ModelPromptAdapter] = {
    "qwen": ModelPromptAdapter(
        family="qwen",
        system_prefix="",
        json_instruction="Return ONLY valid JSON with no markdown fences or commentary.",
        tool_style="native",
        supports_native_tools=True,
        temperature=0.1,
        stop_tokens=("<|im_end|>",),
    ),
    "llama": ModelPromptAdapter(
        family="llama",
        system_prefix="Follow instructions concisely. When asked for JSON, output raw JSON only without code fences.",
        json_instruction="Output ONLY a raw JSON object starting with { and ending with }. Do NOT wrap in ```json fences.",
        tool_style="json_block",
        supports_native_tools=False,
        temperature=0.1,
        stop_tokens=("<|eot_id|>",),
    ),
    "gemma": ModelPromptAdapter(
        family="gemma",
        system_prefix="Be concise and direct. Never wrap JSON responses in markdown code blocks.",
        json_instruction="Return ONLY a valid JSON object without ```json fences or explanation.",
        tool_style="json_block",
        supports_native_tools=False,
        temperature=0.1,
        stop_tokens=("<end_of_turn>",),
    ),
    "phi": ModelPromptAdapter(
        family="phi",
        system_prefix="Answer directly and concisely.",
        json_instruction="Output ONLY one valid JSON object, no markdown fences, no extra lines.",
        tool_style="json_block",
        supports_native_tools=False,
        temperature=0.1,
        stop_tokens=("<|end|>",),
    ),
    "mistral": ModelPromptAdapter(
        family="mistral",
        system_prefix="",
        json_instruction="Return ONLY valid JSON, with no markdown code fences.",
        tool_style="native",
        supports_native_tools=True,
        temperature=0.1,
        stop_tokens=("</s>",),
    ),
    "smollm": ModelPromptAdapter(
        family="smollm",
        system_prefix="Keep replies very short and structured.",
        json_instruction="Reply with a single valid JSON object only.",
        tool_style="json_block",
        supports_native_tools=False,
        temperature=0.05,
        stop_tokens=("<|im_end|>",),
    ),
    "generic": ModelPromptAdapter(
        family="generic",
        system_prefix="",
        json_instruction="Respond with valid JSON only, without markdown fences.",
        tool_style="json_block",
        supports_native_tools=False,
        temperature=0.1,
        stop_tokens=(),
    ),
}


def detect_model_family(model_id: str) -> str:
    """Detect the model family from an Ollama tag, HF repo, or GGUF filename."""
    s = (model_id or "").strip().lower()
    if "qwen" in s:
        return "qwen"
    if "llama" in s or "meta-llama" in s:
        return "llama"
    if "gemma" in s:
        return "gemma"
    if "phi" in s:
        return "phi"
    if "mistral" in s or "mixtral" in s:
        return "mistral"
    if "smollm" in s:
        return "smollm"
    return "generic"


def get_prompt_adapter(model_id: str) -> ModelPromptAdapter:
    """Return the prompt adapter tuned for *model_id*'s family."""
    return _ADAPTERS.get(detect_model_family(model_id), _ADAPTERS["generic"])


def adapt_messages(
    messages: list[dict[str, Any]],
    model_id: str,
    *,
    json_mode: bool = False,
    knowledge_context: str = "",
) -> list[dict[str, Any]]:
    """Apply model-family prompt framing and inject model-agnostic knowledge context."""
    adapter = get_prompt_adapter(model_id)
    out = [dict(m) for m in messages]

    extra_lines: list[str] = []
    if adapter.system_prefix:
        extra_lines.append(adapter.system_prefix)
    if knowledge_context.strip():
        extra_lines.append(knowledge_context.strip())
    if json_mode and adapter.json_instruction:
        extra_lines.append(adapter.json_instruction)

    if not extra_lines:
        return out

    addition = "\n\n".join(extra_lines)
    for idx, msg in enumerate(out):
        if msg.get("role") == "system":
            base = (msg.get("content") or "").strip()
            out[idx] = {**msg, "content": f"{base}\n\n{addition}" if base else addition}
            return out

    return [{"role": "system", "content": addition}] + out


_THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S | re.I)


def clean_model_output(raw: str, model_id: str, *, json_mode: bool = False) -> str:
    """Normalize family-specific formatting quirks (fences, thinking blocks, JSON extraction)."""
    adapter = get_prompt_adapter(model_id)
    text = _THINK_RE.sub("", raw or "").strip()
    if adapter.strip_markdown_fences:
        m = _FENCE_RE.match(text)
        if m:
            text = m.group(1).strip()
    if json_mode and text:
        try:
            json.loads(text)
            return text
        except json.JSONDecodeError:
            start = text.find("{")
            end = text.rfind("}")
            if start != -1 and end > start:
                candidate = text[start : end + 1]
                try:
                    json.loads(candidate)
                    return candidate
                except json.JSONDecodeError:
                    pass
    return text
