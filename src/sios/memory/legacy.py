"""Simple persistent memory: facts and preferences about the user, plus past tasks.

Stored locally in $SIOS_HOME/memory.json and $SIOS_HOME/history.jsonl.
Nothing leaves the machine.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from sios.paths import ensure_home, sios_home

MAX_FACTS = 200


def memory_path() -> Path:
    ensure_home()
    return sios_home() / "memory.json"


def history_path() -> Path:
    ensure_home()
    return sios_home() / "history.jsonl"


def load_memory() -> dict[str, Any]:
    path = memory_path()
    data: dict[str, Any] = {"facts": [], "preferences": {}}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data.update(loaded)
        except (OSError, json.JSONDecodeError):
            pass
    data.setdefault("facts", [])
    data.setdefault("preferences", {})
    return data


def save_memory(data: dict[str, Any]) -> None:
    path = memory_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def remember(text: str, key: str | None = None) -> str:
    text = (text or "").strip()
    if not text and not key:
        return "What should I remember?"
    data = load_memory()
    if key:
        data["preferences"][key.strip().lower()] = text
        save_memory(data)
        return f"Got it. I'll remember that your {key.strip()} is {text}."
    # "my name is X" style becomes a preference automatically.
    m = re.match(r"(?:my|the user's)\s+([\w ]{2,30}?)\s+(?:is|are)\s+(.+)", text, re.I)
    if m:
        data["preferences"][m.group(1).strip().lower()] = m.group(2).strip().rstrip(".")
    if text.lower() not in {f.get("text", "").lower() for f in data["facts"]}:
        data["facts"].append({"text": text, "time": datetime.now().isoformat(timespec="seconds")})
        data["facts"] = data["facts"][-MAX_FACTS:]
    save_memory(data)
    return f"Got it. I'll remember: {text}"


def forget(text: str) -> str:
    needle = (text or "").strip().lower()
    if not needle:
        return "What should I forget?"
    data = load_memory()
    before = len(data["facts"])
    data["facts"] = [f for f in data["facts"] if needle not in f.get("text", "").lower()]
    removed = before - len(data["facts"])
    for key in list(data["preferences"]):
        if needle in key or needle in str(data["preferences"][key]).lower():
            del data["preferences"][key]
            removed += 1
    save_memory(data)
    return f"Forgot {removed} thing(s) about '{text}'." if removed else f"I had nothing saved about '{text}'."


def recall(query: str = "") -> str:
    data = load_memory()
    q = (query or "").strip().lower()
    prefs = {k: v for k, v in data["preferences"].items() if not q or q in k or q in str(v).lower()}
    facts = [f["text"] for f in data["facts"] if not q or q in f.get("text", "").lower()]
    if not prefs and not facts:
        return "I don't have anything saved about that yet." if q else "I don't have anything saved about you yet."
    lines = [f"{k}: {v}" for k, v in prefs.items()]
    lines += [
        f
        for f in facts
        if f.lower() not in {f"{k}: {v}".lower() for k, v in prefs.items()}
        and not any(f.lower().startswith("my " + k) for k in prefs)
    ]
    return "Here's what I remember:\n" + "\n".join(f"- {line}" for line in lines)


def log_task(user: str, reply: str, tools: list[str], ok: bool = True) -> None:
    entry = {
        "time": datetime.now().isoformat(timespec="seconds"),
        "user": user[:500],
        "reply": reply[:500],
        "tools": tools,
        "ok": ok,
    }
    with history_path().open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def read_history(limit: int = 20) -> list[dict[str, Any]]:
    path = history_path()
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines()[-limit:]:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def memory_context(max_chars: int = 1200) -> str:
    """Short read-only text block injected into the model's context."""
    data = load_memory()
    parts: list[str] = []
    if data["preferences"]:
        parts.append("User preferences: " + "; ".join(f"{k} = {v}" for k, v in data["preferences"].items()))
    if data["facts"]:
        parts.append("Known facts: " + "; ".join(f["text"] for f in data["facts"][-15:]))
    hist = read_history(5)
    if hist:
        parts.append("Recent requests: " + " | ".join(h.get("user", "") for h in hist))
    try:
        from sios.memory.adaptive import AdaptiveMemoryStore

        db_file = sios_home() / "adaptive_memory.db"
        if db_file.is_file():
            store = AdaptiveMemoryStore(base_dir=sios_home())
            adaptive_block = store.context_summary(max_chars=max(200, max_chars // 2))
            if adaptive_block:
                parts.append(adaptive_block)
    except (ImportError, OSError, sqlite3.Error, ValueError):
        pass
    text = "\n".join(parts)
    return text[:max_chars]
