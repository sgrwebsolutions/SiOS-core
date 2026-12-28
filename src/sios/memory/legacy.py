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


def _has_secret_path_or_token(text: str) -> bool:
    if not text:
        return False
    try:
        from sios.memory.adaptive import contains_secret
        if contains_secret(text)[0]:
            return True
    except ImportError:
        pass
    try:
        from sios.security.guard import is_secret_path
        if is_secret_path(text)[0]:
            return True
        for tok in re.findall(r"(?:~|/)[\w./~_-]+|\.[a-z0-9_-]+(?:/[\w./_-]+)+", text, re.I):
            if is_secret_path(tok)[0]:
                return True
    except ImportError:
        pass
    return False


def _load_memory_from(root: Path) -> dict[str, Any]:
    path = root / "memory.json"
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


def _save_memory_to(root: Path, data: dict[str, Any]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "memory.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def forget(text: str, *, base_dir: Path | str | None = None) -> str:
    cleaned = re.sub(r"^(?:that|about|to)\s+", "", (text or "").strip(), flags=re.I).strip(" .!?\"'")
    needle = cleaned.lower()
    if not needle:
        return "What should I forget?"
    root = Path(base_dir) if base_dir is not None else sios_home()
    data = _load_memory_from(root)
    before = len(data["facts"])
    data["facts"] = [f for f in data["facts"] if needle not in f.get("text", "").lower()]
    removed = before - len(data["facts"])
    for key in list(data["preferences"]):
        if needle in key or needle in str(data["preferences"][key]).lower():
            del data["preferences"][key]
            removed += 1
    if removed:
        _save_memory_to(root, data)
    try:
        from sios.memory.adaptive import AdaptiveMemoryStore

        db_file = root / "adaptive_memory.db"
        if db_file.is_file():
            removed += AdaptiveMemoryStore(base_dir=root).forget_matching(cleaned)
    except (ImportError, OSError, sqlite3.Error, ValueError):
        pass
    return f"Forgot {removed} thing(s) about '{cleaned}'." if removed else f"I had nothing saved about '{cleaned}'."


def recall(query: str = "", *, base_dir: Path | str | None = None) -> str:
    root = Path(base_dir) if base_dir is not None else sios_home()
    data = _load_memory_from(root)
    q = (query or "").strip().lower()
    prefs = {k: v for k, v in data["preferences"].items() if not q or q in k or q in str(v).lower()}
    facts = [f["text"] for f in data["facts"] if not q or q in f.get("text", "").lower()]
    lines = [f"{k}: {v}" for k, v in prefs.items()]
    lines += [
        f
        for f in facts
        if f.lower() not in {f"{k}: {v}".lower() for k, v in prefs.items()}
        and not any(f.lower().startswith("my " + k) for k in prefs)
    ]
    seen_low = {line.lower() for line in lines}
    try:
        from sios.memory.adaptive import AdaptiveMemoryStore

        db_file = root / "adaptive_memory.db"
        if db_file.is_file():
            store = AdaptiveMemoryStore(base_dir=root)
            items = store.search(q, limit=20) if q else store.list_items(limit=20)
            for item in items:
                val = (item.content or item.title).strip()
                if val and val.lower() not in seen_low and not _has_secret_path_or_token(val):
                    seen_low.add(val.lower())
                    lines.append(val)
    except (ImportError, OSError, sqlite3.Error, ValueError):
        pass
    lines = [line for line in lines if not _has_secret_path_or_token(line)]
    if not lines:
        return "I don't have anything saved about that yet." if q else "I don't have anything saved about you yet."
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


def memory_context(max_chars: int = 1200, *, base_dir: Path | str | None = None) -> str:
    """Short read-only text block injected into the model's context (no secret leakage)."""
    root = Path(base_dir) if base_dir is not None else sios_home()
    data = _load_memory_from(root)
    parts: list[str] = []
    safe_prefs = [
        f"{k} = {v}" for k, v in data["preferences"].items()
        if not _has_secret_path_or_token(f"{k} {v}")
    ]
    if safe_prefs:
        parts.append("User preferences: " + "; ".join(safe_prefs))
    safe_facts = [
        f["text"] for f in data["facts"][-15:]
        if isinstance(f, dict) and f.get("text") and not _has_secret_path_or_token(str(f["text"]))
    ]
    if safe_facts:
        parts.append("Known facts: " + "; ".join(safe_facts))
    try:
        from sios.memory.adaptive import AdaptiveMemoryStore

        db_file = root / "adaptive_memory.db"
        if db_file.is_file():
            store = AdaptiveMemoryStore(base_dir=root)
            adaptive_block = store.context_summary(max_chars=max(240, max_chars // 2))
            if adaptive_block:
                parts.append(adaptive_block)
    except (ImportError, OSError, sqlite3.Error, ValueError):
        pass
    hist_path = root / "history.jsonl"
    if hist_path.is_file():
        hist_users: list[str] = []
        for line in hist_path.read_text(encoding="utf-8").splitlines()[-5:]:
            try:
                u = str(json.loads(line).get("user") or "")
                if u and not _has_secret_path_or_token(u):
                    hist_users.append(u[:120])
            except json.JSONDecodeError:
                continue
        if hist_users:
            parts.append("Recent requests: " + " | ".join(hist_users))
    text = "\n".join(parts)
    return text[:max_chars]
