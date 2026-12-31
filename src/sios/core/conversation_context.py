"""Conversational corrections and short-term context (Upgrade 118, ADR 0192).

Keeps a small, bounded record of the last few chat turns in process memory only,
so follow-ups such as "actually make it 30%", "undo that", "the second one" or
"open it" amend or refer to what just happened instead of being treated as new,
unrelated commands. Nothing here is written to disk, and the record is cleared
when a voice conversation ends.

Deterministic rules do the work with SIOS_LLM=mock. When a local LLM is
available it may resolve a follow-up the rules could not, but its answer is only
accepted if it maps onto one of the same safe, checked actions.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

MAX_TURNS = 8
CONTEXT_TTL_S = 600.0
MAX_CANDIDATES = 12

_LOCK = threading.RLock()
_CONTEXTS: dict[str, "deque[dict[str, Any]]"] = {}

_SECRET_RE = re.compile(
    r"(?:\.ssh|\.gnupg|\.aws|\.kube|\.env\b|id_rsa|id_ed25519|/etc/shadow|keychain|wallet\.dat|credentials)",
    re.IGNORECASE,
)

_FOLDERS = ("Documents", "Downloads", "Desktop", "Pictures", "Music", "Videos")
_FOLDER_PAIRS = {"downloads": "Documents", "documents": "Downloads"}

_POLITE = r"(?:please\s+|ok\s+|okay\s+|hmm\s+|well\s+)?"

_CORRECTION_VALUE_RE = re.compile(
    r"^" + _POLITE + r"(?:(?:no|nope|wait|sorry|actually|rather|instead)[,!]?\s+)*"
    r"(?:(?:can\s+you\s+|could\s+you\s+)?(?:make|set|change)\s+(?:it|that|this)\s+(?:to\s+)?|i\s+meant\s+|let'?s\s+say\s+)"
    r"(\d{1,3})\s*(?:%|percent)?\s*(?:instead)?\s*[.!?]*$",
    re.IGNORECASE,
)
_CORRECTION_BARE_VALUE_RE = re.compile(
    r"^" + _POLITE + r"(?:no|nope|actually|sorry|wait)[,!]?\s+(?:to\s+)?(\d{1,3})\s*(?:%|percent)?\s*[.!?]*$",
    re.IGNORECASE,
)
_MORE_RE = re.compile(
    r"^" + _POLITE + r"(?:a\s+bit\s+|a\s+little\s+|a\s+little\s+bit\s+|slightly\s+|some\s+)?(?:more|higher)"
    r"(?:\s+(?:please|volume|sound))?\s*[.!?]*$"
    r"|^" + _POLITE + r"(?:a\s+bit\s+|a\s+little\s+)?(?:louder|brighter)\s*[.!?]*$",
    re.IGNORECASE,
)
_LESS_RE = re.compile(
    r"^" + _POLITE + r"(?:a\s+bit\s+|a\s+little\s+|a\s+little\s+bit\s+|slightly\s+)?(?:less|lower)"
    r"(?:\s+(?:please|volume|sound))?\s*[.!?]*$"
    r"|^" + _POLITE + r"(?:a\s+bit\s+|a\s+little\s+)?(?:quieter|softer|dimmer)\s*[.!?]*$",
    re.IGNORECASE,
)
_UNDO_RE = re.compile(
    r"^" + _POLITE + r"(?:undo\s+(?:that|it|this)|never\s*mind(?:\s+that)?|forget\s+(?:that|it)|"
    r"take\s+(?:that|it)\s+back|revert\s+(?:that|it)|cancel\s+that)\s*[.!?]*$",
    re.IGNORECASE,
)
_OTHER_ONE_RE = re.compile(
    r"^" + _POLITE + r"(?:no[,!]?\s+)?(?:the\s+other\s+(?:one|folder|file)|not\s+that\s+one[,!]?\s*(?:the\s+other\s+one)?)"
    r"(?:\s+please)?\s*[.!?]*$",
    re.IGNORECASE,
)
_ORDINALS = {
    "first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4,
    "fifth": 5, "5th": 5, "last": -1,
}
_ORDINAL_RE = re.compile(
    r"^" + _POLITE + r"(?:(?:open|show|pick|choose|take|use)\s+)?(?:the\s+)?(first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|last)"
    r"(?:\s+one)?(?:\s+please)?\s*[.!?]*$",
    re.IGNORECASE,
)
_OPEN_IT_RE = re.compile(
    r"^" + _POLITE + r"(?:open|show|launch|view)\s+(?:it|that|this|that\s+one|that\s+file)(?:\s+(?:for\s+me|please|now))*\s*[.!?]*$",
    re.IGNORECASE,
)
_SEND_THAT_RE = re.compile(
    r"^" + _POLITE + r"(?:send|share)\s+(?:it|that|this|that\s+one|that\s+file)\s+(?:to|with)\s+([\w .'-]{1,60}?)\s*[.!?]*$",
    re.IGNORECASE,
)
_SAME_OTHER_RE = re.compile(
    r"^" + _POLITE + r"(?:do\s+)?the\s+same\s+(?:for|with|to)\s+the\s+other\s+(?:file|one)(?:\s+please)?\s*[.!?]*$",
    re.IGNORECASE,
)
_RISKY_SWAP_RE = re.compile(
    r"^" + _POLITE + r"(?:(?:no|actually|wait|sorry)[,!]?\s+)+(?:please\s+)?(restart|reboot|shut\s*down|power\s*off|sleep)"
    r"(?:\s+(?:it|instead|rather))?\s*[.!?]*$",
    re.IGNORECASE,
)
_FOUND_LINE_RE = re.compile(r"^\s*-\s+(/[^\n]+?)\s+\(\d", re.MULTILINE)
_BYE_RE = re.compile(
    r"^(?:bye|goodbye|good\s+bye|see\s+you|that'?s\s+all|au\s+revoir|salut|пока|до\s+свидания)(?:\s+sios)?\s*[.!?]*$",
    re.IGNORECASE,
)


def _key(base_dir: Path | str | None) -> str:
    if base_dir is None:
        from sios.paths import sios_home

        base_dir = sios_home()
    try:
        return str(Path(base_dir).resolve())
    except OSError:
        return str(base_dir)


def _turns(key: str) -> "deque[dict[str, Any]]":
    dq = _CONTEXTS.get(key)
    if dq is None:
        dq = deque(maxlen=MAX_TURNS)
        _CONTEXTS[key] = dq
    now = time.monotonic()
    while dq and now - float(dq[0].get("t", now)) > CONTEXT_TTL_S:
        dq.popleft()
    return dq


def context_size(base_dir: Path | str | None = None) -> int:
    """Number of remembered turns for this SiOS home (bounded by MAX_TURNS)."""
    with _LOCK:
        return len(_turns(_key(base_dir)))


def clear_conversation_context(base_dir: Path | str | None = None) -> None:
    """Forget short-term conversation context (called when a conversation ends)."""
    with _LOCK:
        if base_dir is None:
            _CONTEXTS.clear()
        else:
            _CONTEXTS.pop(_key(base_dir), None)


def _safe_path(p: str) -> bool:
    return bool(p) and not _SECRET_RE.search(p)


def _reply(text: str, intent: str, data: dict[str, Any] | None = None, *, pending: bool = False) -> dict[str, Any]:
    payload = {"read_only": True, "mutated": False, "conversation_context": True}
    if data:
        payload.update(data)
    return {
        "ok": True,
        "action": "reply",
        "intent": intent,
        "reply": text,
        "data": payload,
        "handled_by": "conversation_context",
        "pending_proposal": pending,
    }


def _last(turns: "deque[dict[str, Any]]", pred: Callable[[dict[str, Any]], bool]) -> dict[str, Any] | None:
    for t in reversed(turns):
        if pred(t):
            return t
    return None


def _candidates(turns: "deque[dict[str, Any]]") -> list[str]:
    for t in reversed(turns):
        c = t.get("candidates") or []
        if c:
            return list(c)
    return []


def _last_opened_file(turns: "deque[dict[str, Any]]") -> str:
    t = _last(turns, lambda x: bool(x.get("opened_file")))
    return str(t.get("opened_file")) if t else ""


# --- recording -------------------------------------------------------------


def _extract_candidates(reply: str, data: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for key in ("hits", "results", "matches", "candidates"):
        val = data.get(key)
        if isinstance(val, list):
            for item in val:
                p = item if isinstance(item, str) else (item.get("path") if isinstance(item, dict) else "")
                if isinstance(p, str) and p.startswith("/") and _safe_path(p):
                    found.append(p)
    if not found:
        for m in _FOUND_LINE_RE.finditer(reply or ""):
            p = m.group(1).strip()
            if _safe_path(p):
                found.append(p)
    out: list[str] = []
    for p in found:
        if p not in out:
            out.append(p)
    return out[:MAX_CANDIDATES]


def remember_turn(
    user_text: str,
    result: dict[str, Any] | None,
    *,
    base_dir: Path | str | None = None,
) -> None:
    """Record one handled chat turn in memory (bounded, sanitized)."""
    raw = (user_text or "").strip()
    if not raw or _SECRET_RE.search(raw):
        return
    res = result if isinstance(result, dict) else {}
    data = res.get("data") if isinstance(res.get("data"), dict) else {}
    reply = str(res.get("reply") or "")
    intent = str(res.get("intent") or "")
    if _BYE_RE.match(raw):
        clear_conversation_context(base_dir)
        return
    turn: dict[str, Any] = {"t": time.monotonic(), "text": raw[:300], "intent": intent}
    control = data.get("control") if isinstance(data.get("control"), dict) else None
    if intent == "everyday_control_volume" and control is not None:
        prev = control.get("previous") if isinstance(control.get("previous"), dict) else {}
        turn.update(
            kind="volume",
            value=control.get("volume_pct"),
            previous=prev.get("volume_pct"),
            mutated=bool(control.get("mutated")),
        )
    elif intent == "everyday_control_brightness" and control is not None:
        prev = control.get("previous") if isinstance(control.get("previous"), dict) else {}
        turn.update(
            kind="brightness",
            value=control.get("brightness_pct"),
            previous=prev.get("brightness_pct"),
            mutated=bool(control.get("mutated")),
        )
    elif intent == "open_folder":
        turn.update(kind="folder", folder=str(data.get("folder") or ""), path=str(data.get("path") or ""))
    elif intent.startswith("everyday_control_") and intent.endswith("_proposal"):
        turn.update(kind="risky_proposal", target=str(data.get("target_id") or ""))
    cands = _extract_candidates(reply, data)
    if cands:
        turn["candidates"] = cands
    opened = ""
    m_open = re.match(r"^(?:Opened\s+(.+?)\s+(?:with|in)\b|Checked\s+(.+?):)", reply)
    if m_open:
        opened = (m_open.group(1) or m_open.group(2) or "").strip()
    resolved = data.get("resolved_reference")
    if intent == "open_anything" and isinstance(resolved, str) and resolved and _safe_path(resolved):
        opened = resolved
    elif not opened and intent == "open_anything" and isinstance(data.get("opened_file"), str):
        opened = data["opened_file"]
    if opened and _safe_path(opened):
        turn["opened_file"] = opened
        turn["kind"] = turn.get("kind") or "open_file"
    with _LOCK:
        _turns(_key(base_dir)).append(turn)


# --- actions ---------------------------------------------------------------


def _set_level(kind: str, base: Path, *, pct: int | None = None, action: str = "set") -> dict[str, Any]:
    from sios.core.everyday_controls import adjust_brightness, adjust_volume

    if kind == "brightness":
        res = adjust_brightness(action=action, pct=pct, base_dir=base)
        intent = "everyday_control_brightness"
    else:
        res = adjust_volume(action=action, pct=pct, base_dir=base)
        intent = "everyday_control_volume"
    msg = str(res.get("message") or "Done.")
    if res.get("mutated") and "undo" not in msg.lower():
        msg = f"{msg} Say 'undo' if that's not what you wanted."
    return {
        "ok": bool(res.get("ok")),
        "action": "reply",
        "intent": intent,
        "reply": msg,
        "data": {
            "read_only": not bool(res.get("mutated")),
            "mutated": bool(res.get("mutated")),
            "act_first": True,
            "control": res,
            "conversation_context": True,
            "correction": True,
        },
        "handled_by": "conversation_context",
        "pending_proposal": False,
    }


def _open_path(path: str, route: Callable[[str], dict[str, Any]] | None) -> dict[str, Any]:
    name = Path(path).name or path
    if route is not None:
        res = route(f"open {path}")
        if isinstance(res, dict) and res.get("reply"):
            data = dict(res.get("data") or {}) if isinstance(res.get("data"), dict) else {}
            data["resolved_reference"] = path
            data["conversation_context"] = True
            res = dict(res)
            res["data"] = data
            if "couldn't find" in str(res.get("reply")).lower() or "could not find" in str(res.get("reply")).lower():
                return _open_direct(path)
            return res
    return _open_direct(path)


def _open_direct(path: str) -> dict[str, Any]:
    import subprocess

    name = Path(path).name or path
    p = Path(path)
    if not _safe_path(path) or not p.exists():
        return _reply(f"I can't find {name} anymore.", "conversation_reference_missing")
    try:
        subprocess.Popen(
            ["xdg-open", str(p)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return _reply(f"I couldn't open {name} on this PC.", "conversation_reference_missing")
    return _reply(f"Opening {name}.", "conversation_reference_open", {"resolved_reference": path, "opened_file": name})


def _open_folder(folder: str, route: Callable[[str], dict[str, Any]] | None) -> dict[str, Any]:
    if route is not None and folder.lower() != "documents":
        res = route(f"open {folder.lower()}")
        if isinstance(res, dict) and res.get("intent") == "open_folder":
            return res
    # "open documents" is read as an app request by the normal router, so open the
    # user's Documents folder directly (same xdg-open route, no shell).
    target = Path.home() / folder
    if folder not in _FOLDERS or not target.is_dir():
        return _reply(f"I couldn't find your {folder} folder.", "conversation_reference_missing")
    import subprocess

    try:
        subprocess.Popen(
            ["xdg-open", str(target)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return _reply(f"I couldn't open your {folder} folder on this PC.", "conversation_reference_missing")
    return _reply(
        f"Opening your {folder} folder ({target}).",
        "open_folder",
        {"folder": folder, "path": str(target), "read_only": True, "mutated": False},
    )


def _last_control(turns: "deque[dict[str, Any]]") -> dict[str, Any] | None:
    t = _last(turns, lambda x: x.get("kind") in ("volume", "brightness") or _is_action_turn(x))
    if t is None or t.get("kind") not in ("volume", "brightness"):
        return None
    return t


def _is_action_turn(t: dict[str, Any]) -> bool:
    intent = str(t.get("intent") or "")
    if intent in ("agent_chat", "friendly_error", "empty", "conversation_clarify"):
        return False
    return bool(t.get("kind")) or intent.startswith(("everyday_control", "open_", "conversation_reference"))


def _resolve_rules(
    raw: str,
    turns: "deque[dict[str, Any]]",
    base: Path,
    route: Callable[[str], dict[str, Any]] | None,
) -> dict[str, Any] | None:
    m = _CORRECTION_VALUE_RE.match(raw) or _CORRECTION_BARE_VALUE_RE.match(raw)
    if m:
        ctrl = _last_control(turns)
        if ctrl is None:
            return None
        pct = max(0, min(100, int(m.group(1))))
        out = _set_level(str(ctrl["kind"]), base, pct=pct)
        out["reply"] = "Okay, " + str(out["reply"])[0].lower() + str(out["reply"])[1:]
        return out

    if _MORE_RE.match(raw) or _LESS_RE.match(raw):
        ctrl = _last_control(turns)
        if ctrl is None:
            word = raw.lower()
            if "louder" in word or "brighter" in word or "quieter" in word or "dimmer" in word or "softer" in word:
                return None
            return None
        direction = "up" if _MORE_RE.match(raw) else "down"
        return _set_level(str(ctrl["kind"]), base, action=direction)

    if _UNDO_RE.match(raw):
        ctrl = _last_control(turns)
        if ctrl is None or ctrl.get("previous") is None or not ctrl.get("mutated"):
            return None
        prev = int(ctrl["previous"])
        out = _set_level(str(ctrl["kind"]), base, pct=prev)
        label = "volume" if ctrl["kind"] == "volume" else "brightness"
        if out["data"].get("mutated") or True:
            out["reply"] = f"Okay, I put the {label} back to {prev}%."
        out["intent"] = "conversation_undo"
        return out

    m = _RISKY_SWAP_RE.match(raw)
    if m:
        last = _last(turns, lambda x: x.get("kind") == "risky_proposal")
        if last is None or route is None:
            return None
        verb = re.sub(r"\s+", "", m.group(1).lower())
        cmd = {"restart": "restart", "reboot": "restart", "shutdown": "shut down", "poweroff": "shut down", "sleep": "sleep"}[verb]
        res = route(cmd)
        if isinstance(res, dict) and res.get("reply"):
            return res
        return None

    m = _ORDINAL_RE.match(raw)
    if m:
        cands = _candidates(turns)
        if not cands:
            return None
        idx = _ORDINALS[m.group(1).lower()]
        try:
            chosen = cands[idx - 1] if idx > 0 else cands[-1]
        except IndexError:
            return _reply(
                f"I only found {len(cands)} {'file' if len(cands) == 1 else 'files'}, so there is no {m.group(1).lower()} one.",
                "conversation_clarify",
            )
        return _open_path(chosen, route)

    if _OPEN_IT_RE.match(raw):
        cands = _candidates(turns)
        opened = _last_opened_file(turns)
        if len(cands) == 1:
            return _open_path(cands[0], route)
        if len(cands) > 1:
            names = [Path(c).name for c in cands[:4]]
            listed = ", ".join(names[:-1]) + f", or {names[-1]}"
            return _reply(f"Which one should I open — {listed}? You can say 'the second one'.", "conversation_clarify")
        if opened:
            return _open_path(opened, route)
        return None

    if _OTHER_ONE_RE.match(raw):
        cands = _candidates(turns)
        opened = _last_opened_file(turns)
        if cands:
            current = ""
            if opened:
                current = next((c for c in cands if Path(c).name == Path(opened).name), "")
            if not current and len(cands) >= 1:
                current = ""
            others = [c for c in cands if c != current]
            if current and len(others) == 1:
                return _open_path(others[0], route)
            if not current and len(cands) == 2:
                return _open_path(cands[1], route)
            if current and len(others) > 1:
                names = [Path(c).name for c in others[:4]]
                return _reply("Which one did you mean — " + ", ".join(names) + "?", "conversation_clarify")
            if not current and len(cands) > 2:
                names = [Path(c).name for c in cands[:4]]
                return _reply("Which one did you mean — " + ", ".join(names) + "? You can say 'the second one'.", "conversation_clarify")
        folder_turn = _last(turns, lambda x: x.get("kind") == "folder")
        if folder_turn is not None:
            other = _FOLDER_PAIRS.get(str(folder_turn.get("folder") or "").lower())
            if other:
                return _open_folder(other, route)
        return None

    if _SAME_OTHER_RE.match(raw):
        cands = _candidates(turns)
        opened = _last_opened_file(turns)
        if not cands or not opened:
            return None
        others = [c for c in cands if Path(c).name != Path(opened).name]
        if len(others) == 1:
            return _open_path(others[0], route)
        if len(others) > 1:
            return _reply(
                "Which other file did you mean — " + ", ".join(Path(c).name for c in others[:4]) + "?",
                "conversation_clarify",
            )
        return None

    m = _SEND_THAT_RE.match(raw)
    if m:
        who = m.group(1).strip()
        cands = _candidates(turns)
        opened = _last_opened_file(turns)
        target = ""
        if len(cands) == 1:
            target = cands[0]
        elif opened:
            target = opened
        elif len(cands) > 1:
            names = [Path(c).name for c in cands[:4]]
            return _reply("Which one should I send to " + who + " — " + ", ".join(names) + "?", "conversation_clarify")
        if not target:
            return None
        name = Path(target).name
        return _reply(
            f"Send {name} to {who}? That would share a file outside this PC, so I'll only do it if you say yes. "
            "Say yes to continue, or no to cancel.",
            "conversation_share_confirm",
            {"resolved_reference": target, "recipient": who, "requires_confirmation": True, "proposed": True},
            pending=False,
        )
    return None


def _looks_like_followup(raw: str) -> bool:
    low = raw.lower()
    return bool(
        re.search(r"\b(?:actually|instead|i meant|the other|that one|it|that|second|first|third|undo|never mind|more|less)\b", low)
    ) and len(low.split()) <= 10


def _llm_available() -> bool:
    if os.environ.get("SIOS_LLM", "").strip().lower() == "mock":
        return False
    try:
        from sios.llm import select_backend

        backend = select_backend()
        # Only a local model may see conversation context; never a remote backend.
        return type(backend).__name__ == "OllamaLLM"
    except Exception:
        return False


def _resolve_with_llm(
    raw: str,
    turns: "deque[dict[str, Any]]",
    base: Path,
    route: Callable[[str], dict[str, Any]] | None,
) -> dict[str, Any] | None:
    """Ask the local LLM to map a follow-up onto a known safe action; rules stay the fail-safe."""
    if not _llm_available() or not turns or not _looks_like_followup(raw):
        return None
    try:
        from sios.llm import select_backend

        summary = "; ".join(
            f"{t.get('text', '')} -> {t.get('kind') or t.get('intent') or ''}" for t in list(turns)[-4:]
        )
        prompt = (
            "Recent conversation: " + summary + "\n"
            "Follow-up: " + raw + "\n"
            "If the follow-up corrects or refers to the recent conversation, answer with exactly one of: "
            "SET <kind> <0-100>, ADJUST <kind> <up|down>, UNDO, OPEN <number>, OTHER, NONE. "
            "Otherwise answer NONE."
        )
        backend = select_backend()
        resp = backend.complete([{"role": "user", "content": prompt}], [])
        text = str(getattr(resp, "text", resp) or "").strip().upper()
    except Exception:
        return None
    m = re.match(r"SET\s+(VOLUME|BRIGHTNESS)\s+(\d{1,3})", text)
    if m and _last_control(turns) is not None:
        return _set_level(m.group(1).lower(), base, pct=max(0, min(100, int(m.group(2)))))
    m = re.match(r"ADJUST\s+(VOLUME|BRIGHTNESS)\s+(UP|DOWN)", text)
    if m and _last_control(turns) is not None:
        return _set_level(m.group(1).lower(), base, action=m.group(2).lower())
    if text.startswith("UNDO"):
        return _resolve_rules("undo that", turns, base, route)
    m = re.match(r"OPEN\s+(\d{1,2})", text)
    if m:
        words = ["", "first", "second", "third", "fourth", "fifth"]
        n = int(m.group(1))
        if 1 <= n < len(words):
            return _resolve_rules(f"the {words[n]} one", turns, base, route)
    if text.startswith("OTHER"):
        return _resolve_rules("the other one", turns, base, route)
    return None


def resolve_followup(
    text: str,
    *,
    base_dir: Path | str | None = None,
    route: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Return a reply dict when *text* corrects or refers to recent conversation, else None."""
    raw = (text or "").strip()
    if not raw or len(raw) > 200:
        return None
    base = Path(_key(base_dir))
    try:
        from sios.core.pending_confirm import get_pending_proposal

        if get_pending_proposal(base) is not None and not _RISKY_SWAP_RE.match(raw):
            return None
    except Exception:
        pass
    with _LOCK:
        turns = deque(_turns(_key(base_dir)), maxlen=MAX_TURNS)
    try:
        res = _resolve_rules(raw, turns, base, route)
    except Exception:
        res = None
    if res is None:
        res = _resolve_with_llm(raw, turns, base, route)
    return res
