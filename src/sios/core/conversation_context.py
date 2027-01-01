"""Conversational corrections and short-term context (Upgrades 118-119, ADR 0192, ADR 0193).

Keeps a small, bounded record of the last few chat turns so follow-ups such as
"actually make it 30%", "undo that", "the second one" or "open it" amend or refer
to what just happened instead of being treated as new, unrelated commands.

The record lives in process memory and is mirrored to one private (0600) file
under the same SiOS home, so the desktop and web processes of that home share
it. It expires after a short time and is cleared, for that SiOS home only, when
a conversation ends. Referenced files and folders are only ever opened through
the normal chat router and opener; nothing here launches a program itself.

Deterministic rules do the work with SIOS_LLM=mock, in English, French and
Russian. When a local LLM is available it may resolve a follow-up the rules
could not, but its answer is only accepted if it maps onto one of the same
safe, checked actions.
"""

from __future__ import annotations

import fcntl
import json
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
_PENDING: dict[str, dict[str, Any]] = {}
PENDING_TTL_S = 120.0
_STORE_NAME = "dialogue_recent.json"
_STORE_LOCK_NAME = "dialogue_recent.lock"

_SECRET_RE = re.compile(
    r"(?:\.ssh|\.gnupg|\.aws|\.kube|\.env\b|id_rsa|id_ed25519|/etc/shadow|keychain|wallet\.dat|credentials)",
    re.IGNORECASE,
)

_FOLDERS = ("Documents", "Downloads", "Desktop", "Pictures", "Music", "Videos")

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
    r"take\s+(?:that|it)\s+back|revert\s+(?:that|it)|cancel\s+that|"
    r"(?:change|put|switch|set)\s+(?:it|that|this)\s+back)\s*[.!?]*$",
    re.IGNORECASE,
)
_OTHER_ONE_RE = re.compile(
    r"^" + _POLITE + r"(?:(?:open|run|launch|start)\s+)?(?:no[,!]?\s+)?(?:the\s+other\s+(?:one|folder|file)|not\s+that\s+one[,!]?\s*(?:the\s+other\s+one)?)"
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
    r"^" + _POLITE + r"(?:open|show|launch|view|run|start)\s+(?:it|that|this|that\s+one|that\s+file)(?:\s+(?:for\s+me|please|now))*\s*[.!?]*$",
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


def _store_paths(key: str) -> tuple[Path, Path]:
    base = Path(key)
    return base / _STORE_NAME, base / _STORE_LOCK_NAME


class _StoreLock:
    """Exclusive lock on the per-home store so desktop and web processes do not race."""

    def __init__(self, key: str) -> None:
        self.key = key
        self.fd: int | None = None

    def __enter__(self) -> "_StoreLock":
        _store, lock = _store_paths(self.key)
        try:
            lock.parent.mkdir(parents=True, exist_ok=True)
            self.fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(self.fd, fcntl.LOCK_EX)
        except OSError:
            if self.fd is not None:
                os.close(self.fd)
            self.fd = None
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None


def _read_store(key: str) -> dict[str, Any]:
    store, _lock = _store_paths(key)
    try:
        if store.is_symlink() or not store.is_file():
            return {}
        raw = json.loads(store.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _write_store(key: str, turns: list[dict[str, Any]], pending: dict[str, Any] | None) -> None:
    store, _lock = _store_paths(key)
    if not turns and pending is None:
        try:
            store.unlink()
        except OSError:
            pass
        return
    payload = json.dumps({"turns": turns[-MAX_TURNS:], "pending": pending}, ensure_ascii=False)
    tmp = store.with_name(store.name + f".{os.getpid()}.tmp")
    try:
        store.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.chmod(tmp, 0o600)
        os.replace(tmp, store)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def _fresh_turns(items: Any) -> list[dict[str, Any]]:
    now = time.time()
    out: list[dict[str, Any]] = []
    if isinstance(items, list):
        for t in items:
            if isinstance(t, dict) and now - float(t.get("t", 0) or 0) <= CONTEXT_TTL_S:
                out.append(t)
    return out[-MAX_TURNS:]


def _load(key: str) -> "deque[dict[str, Any]]":
    """Load this home's shared turns from disk into memory (caller holds the locks)."""
    turns = _fresh_turns(_read_store(key).get("turns"))
    dq: "deque[dict[str, Any]]" = deque(turns, maxlen=MAX_TURNS)
    _CONTEXTS[key] = dq
    pend = _read_store(key).get("pending")
    if isinstance(pend, dict):
        _PENDING[key] = pend
    else:
        _PENDING.pop(key, None)
    return dq


def _save(key: str) -> None:
    dq = _CONTEXTS.get(key)
    turns = _fresh_turns(list(dq) if dq is not None else [])
    _write_store(key, turns, _PENDING.get(key))


def context_size(base_dir: Path | str | None = None) -> int:
    """Number of remembered turns for this SiOS home (bounded by MAX_TURNS)."""
    key = _key(base_dir)
    with _LOCK, _StoreLock(key):
        return len(_load(key))


def clear_conversation_context(base_dir: Path | str | None = None) -> None:
    """Forget short-term context for one SiOS home only (called when a conversation ends)."""
    key = _key(base_dir)
    with _LOCK, _StoreLock(key):
        _CONTEXTS.pop(key, None)
        _PENDING.pop(key, None)
        store, _lock = _store_paths(key)
        try:
            if store.is_file() and not store.is_symlink():
                store.unlink()
        except OSError:
            pass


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


_LISTING_HEAD_RE = re.compile(r"^(/[^\n]+?):\s*$")


def _listing_candidates(reply: str) -> list[str]:
    """Files shown by a folder listing such as '/home/alex/Documents:' followed by names."""
    lines = [ln.strip() for ln in reply.splitlines()]
    while lines and not lines[0]:
        lines.pop(0)
    if not lines:
        return []
    m = _LISTING_HEAD_RE.match(lines[0])
    if not m:
        return []
    folder = Path(m.group(1))
    if not _safe_path(str(folder)):
        return []
    out: list[str] = []
    for ln in lines[1:]:
        if not ln or ln.startswith("-") or "/" in ln or ln.startswith("."):
            continue
        cand = folder / ln
        try:
            if not cand.is_file():
                continue
        except OSError:
            continue
        if _safe_path(str(cand)) and str(cand) not in out:
            out.append(str(cand))
    return out[:MAX_CANDIDATES]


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
    if not found:
        found = _listing_candidates(reply or "")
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
    turn: dict[str, Any] = {"t": time.time(), "text": raw[:300], "intent": intent}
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
        folder_path = str(data.get("path") or "")
        turn.update(kind="folder", folder=str(data.get("folder") or ""), path=folder_path)
        sibs = _sibling_folders(folder_path)
        if sibs:
            turn["siblings"] = sibs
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
    elif opened:
        # Remember only that the last opened file was protected, never its path (Upgrade 121).
        turn["opened_protected"] = True
    key = _key(base_dir)
    with _LOCK, _StoreLock(key):
        dq = _load(key)
        dq.append(turn)
        # A new, unrelated request drops a pending follow-up question (single conversation thread).
        keep_archive = (
            isinstance(_PENDING.get(key), dict)
            and _PENDING[key].get("kind") == "archive_run"
            and "run it?" in reply.lower()
        )
        if intent not in ("conversation_share_confirm", "conversation_share_clarify") and not keep_archive:
            _PENDING.pop(key, None)
        _save(key)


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


def _open_failed(res: dict[str, Any]) -> bool:
    """True when the normal opener did not open the target (refused, blocked, missing, or only planned)."""
    reply = str(res.get("reply") or "").lower()
    intent = str(res.get("intent") or "")
    data = res.get("data") if isinstance(res.get("data"), dict) else {}
    if res.get("ok") is False or intent in ("blocked", "friendly_error") or intent.endswith("_proposal") or intent.endswith("_confirm"):
        return True
    if data.get("blocked") or data.get("refused") or data.get("pending_proposal") or res.get("pending_proposal"):
        return True
    markers = (
        "couldn't find", "could not find", "isn't in your folders", "blocked", "can't open", "cannot open",
        "couldn't open", "could not open", "nothing has been installed", "say yes",
    )
    return any(m in reply for m in markers)


def _open_via_router(path: str, route: Callable[[str], dict[str, Any]] | None) -> dict[str, Any]:
    """Open *path* only through the normal router/opener. Fail closed: never launch anything here."""
    name = Path(path).name or path
    if route is None or not _safe_path(path):
        return _reply(f"I can't open {name} from here.", "conversation_reference_missing")
    try:
        res = route(f"open {path}")
    except Exception:
        res = None
    if not isinstance(res, dict) or not res.get("reply"):
        return _reply(f"I couldn't open {name} on this PC.", "conversation_reference_missing")
    res = dict(res)
    data = dict(res.get("data") or {}) if isinstance(res.get("data"), dict) else {}
    data["conversation_context"] = True
    if not _open_failed(res):
        data["resolved_reference"] = path
    res["data"] = data
    return res


def _open_path(path: str, route: Callable[[str], dict[str, Any]] | None) -> dict[str, Any]:
    return _open_via_router(path, route)


def _sibling_folders(folder_path: str) -> list[str]:
    """Standard user folders that sit next to *folder_path* (a real listing, recorded for 'the other one')."""
    if not folder_path or not _safe_path(folder_path):
        return []
    parent = Path(folder_path).parent
    out: list[str] = []
    for name in _FOLDERS:
        cand = parent / name
        try:
            if cand.is_dir() and not cand.is_symlink() and _safe_path(str(cand)):
                out.append(str(cand))
        except OSError:
            continue
    return out


def _open_folder_path(path: str, route: Callable[[str], dict[str, Any]] | None) -> dict[str, Any]:
    name = Path(path).name
    if name not in _FOLDERS:
        return _reply("I couldn't find that folder.", "conversation_reference_missing")
    res = _open_via_router(path, route)
    data = res.get("data") if isinstance(res.get("data"), dict) else {}
    if data.get("resolved_reference") == path:
        res = dict(res)
        data = dict(data)
        data.update(folder=name, path=path)
        res["data"] = data
        res["intent"] = "open_folder"
    return res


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
            try:
                from sios.core.maintenance_actions import execute_rewind_hub_undo_immediate

                rw_reply, rw_data = execute_rewind_hub_undo_immediate(base)
                if rw_data.get("mutated"):
                    return {
                        "ok": True,
                        "action": "reply",
                        "intent": "rewind_hub_undo_execute",
                        "reply": rw_reply,
                        "data": rw_data,
                        "handled_by": "conversation_context",
                        "pending_proposal": False,
                    }
            except Exception:
                pass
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
            sibs = [str(x) for x in (folder_turn.get("siblings") or []) if isinstance(x, str)]
            here = str(folder_turn.get("path") or "")
            others = [x for x in sibs if x != here]
            if len(others) == 1:
                return _open_folder_path(others[0], route)
            if len(others) > 1:
                names = [Path(x).name for x in others[:6]]
                return _reply("Which folder did you mean — " + ", ".join(names) + "?", "conversation_clarify")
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
            if not target.startswith("/"):
                target = next((c for c in cands if Path(c).name == Path(opened).name), "")
        elif len(cands) > 1:
            names = [Path(c).name for c in cands[:4]]
            return _reply("Which one should I send to " + who + " — " + ", ".join(names) + "?", "conversation_clarify")
        if not target:
            if _last(turns, lambda x: bool(x.get("opened_protected"))) is not None:
                return _reply(
                    f"I won't send that file to {who}: it is a protected or secret file. Nothing was sent.",
                    "conversation_share_refused",
                    {"recipient": who, "refused": True, "sent": False},
                )
            return None
        return _prepare_share(target, who, base)
    return None


def _prepare_share(target: str, who: str, base: Path) -> dict[str, Any]:
    """Check the file, choose a channel, and store one pending send question (Upgrade 121)."""
    from sios.core.send_to_people import check_sendable, choose_channel, confirmation_question

    name = Path(target).name
    if not _safe_path(target):
        return _reply(
            f"I won't send {name} to {who}: it is a protected or secret file. Nothing was sent.",
            "conversation_share_refused",
            {"recipient": who, "refused": True, "sent": False},
        )
    ok, why, real = check_sendable(target)
    if not ok:
        return _reply(
            f"I won't send {name} to {who}. {why} Nothing was sent.",
            "conversation_share_refused",
            {"recipient": who, "refused": True, "sent": False},
        )
    choice = choose_channel(who, base)
    _set_pending(base, {
        "kind": "share", "path": real, "recipient": who, "channel": choice["channel"],
        "created": time.time(), "expires": time.time() + PENDING_TTL_S,
    })
    return _reply(
        confirmation_question(real, who, choice),
        "conversation_share_confirm",
        {"resolved_reference": real, "recipient": who, "channel": choice["channel"], "requires_confirmation": True, "proposed": True},
        pending=True,
    )



# --- French / Russian follow-ups (Upgrade 119) ------------------------------
# Map common French and Russian correction/reference phrasings onto the English
# forms the rules already understand. Only short follow-ups are translated.

_FR_RU_HINT_RE = re.compile(
    r"[àâçéèêëîïôùûüœ]|\b(?:en fait|mets|mettez|annule|annulez|ouvre|ouvrez|lequel|laquelle|deuxi[eè]me|premier|premi[eè]re|"
    r"troisi[eè]me|envoie|envoyez|autre|plut[oô]t|finalement|non|peu|plus|moins|fort|doucement)\b|[а-яё]",
    re.IGNORECASE,
)

_FR_RU_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # corrections with a value
    (re.compile(r"^(?:(?:non|en fait|plut[oô]t|finalement|attends|d[ée]sol[ée]|pardon)[,!]?\s+)*"
                r"(?:(?:mets|mettez|mettre|r[eè]gle|r[ée]glez|change|changez|passe|passez)(?:\s+|-)(?:le|la|l'|ça|ca|cela)?\s*(?:[àa]|sur)?\s*|je\s+voulais\s+dire\s+|je\s+voulais\s+)"
                r"(\d{1,3})\s*(?:%|pour\s*cent)?\s*(?:plut[oô]t|finalement)?\s*[.!?]*$", re.IGNORECASE), "actually make it \\1"),
    (re.compile(r"^(?:(?:non|en fait|plut[oô]t)[,!]?\s+)+(\d{1,3})\s*(?:%|pour\s*cent)?\s*[.!?]*$", re.IGNORECASE), "actually make it \\1"),
    (re.compile(r"^(?:(?:нет|вообще-то|вообще то|точнее|лучше|подожди|извини)[,!]?\s+)*"
                r"(?:(?:сделай|сделайте|поставь|поставьте|измени|измените|установи)\s+(?:это|его|её|ее)?\s*(?:на)?\s*|я\s+имел[а]?\s+в\s+виду\s+)"
                r"(\d{1,3})\s*(?:%|процентов)?\s*[.!?]*$", re.IGNORECASE), "actually make it \\1"),
    (re.compile(r"^(?:(?:нет|вообще-то|лучше)[,!]?\s+)+(\d{1,3})\s*(?:%|процентов)?\s*[.!?]*$", re.IGNORECASE), "actually make it \\1"),
    # undo
    (re.compile(r"^(?:annule|annulez|annuler)\s+(?:ça|ca|cela|ceci)(?:\s+s'il\s+te\s+pla[iî]t)?\s*[.!?]*$|"
                r"^(?:oublie|oubliez)\s+(?:ça|ca|cela)\s*[.!?]*$|^(?:laisse|laissez)\s+tomber\s*[.!?]*$|"
                r"^(?:reviens|revenez)\s+en\s+arri[eè]re\s*[.!?]*$", re.IGNORECASE), "undo that"),
    (re.compile(r"^(?:отмени|отмените|отменить)\s+(?:это|его)?\s*[.!?]*$|^(?:забудь|забудьте)\s+(?:это)?\s*[.!?]*$|"
                r"^(?:верни|верните)\s+(?:как\s+было|обратно)\s*[.!?]*$|^неважно\s*[.!?]*$", re.IGNORECASE), "undo that"),
    # relative
    (re.compile(r"^(?:un\s+peu\s+)?(?:plus\s+fort|plus\s+haut|plus)\s*[.!?]*$|^(?:un\s+peu\s+)?plus\s+(?:clair|lumineux)\s*[.!?]*$", re.IGNORECASE), "a bit more"),
    (re.compile(r"^(?:un\s+peu\s+)?(?:moins\s+fort|moins\s+haut|moins|plus\s+doucement|plus\s+bas)\s*[.!?]*$", re.IGNORECASE), "a bit less"),
    (re.compile(r"^(?:чуть|немного|немножко)?\s*(?:громче|погромче|ярче|поярче|больше|побольше)\s*[.!?]*$", re.IGNORECASE), "a bit more"),
    (re.compile(r"^(?:чуть|немного|немножко)?\s*(?:тише|потише|темнее|потемнее|меньше|поменьше)\s*[.!?]*$", re.IGNORECASE), "a bit less"),
    # open it
    (re.compile(r"^(?:ouvre|ouvrez|ouvrir|montre|montrez)(?:-(?:le|la|les)|\s+(?:le|la|ça|ca|cela|celui-l[àa]|celle-l[àa]))(?:\s+s'il\s+te\s+pla[iî]t)?\s*[.!?]*$", re.IGNORECASE), "open it"),
    (re.compile(r"^(?:открой|откройте|открыть|покажи|покажите)\s+(?:его|её|ее|это|их)(?:\s+пожалуйста)?\s*[.!?]*$", re.IGNORECASE), "open it"),
    # the other one
    (re.compile(r"^(?:non[,!]?\s+)?(?:l'autre|l’autre|l'autre\s+(?:fichier|dossier)|plut[oô]t\s+l'autre|pas\s+celui-l[àa][,!]?\s*(?:l'autre)?|l’autre\s+(?:fichier|dossier))\s*[.!?]*$", re.IGNORECASE), "no, the other one"),
    (re.compile(r"^(?:нет[,!]?\s+)?(?:друг(?:ой|ую|ое)|друг(?:ой|ую)\s+(?:файл|папку)|не\s+(?:этот|тот|эту)[,!]?\s*(?:друг(?:ой|ую))?)\s*[.!?]*$", re.IGNORECASE), "no, the other one"),
]

_FR_ORD = {"premier": "first", "première": "first", "premiere": "first", "deuxième": "second", "deuxieme": "second",
           "second": "second", "seconde": "second", "troisième": "third", "troisieme": "third", "quatrième": "fourth",
           "dernier": "last", "dernière": "last"}
_RU_ORD = {"первый": "first", "первую": "first", "второй": "second", "вторую": "second", "третий": "third", "третью": "third",
           "четвёртый": "fourth", "четвертый": "fourth", "последний": "last", "последнюю": "last"}
_FR_ORD_RE = re.compile(r"^(?:(?:ouvre|ouvrez|prends|choisis)\s+)?(?:le|la)\s+(premier|première|premiere|deuxième|deuxieme|second|seconde|troisième|troisieme|quatrième|dernier|dernière)(?:\s+(?:fichier|dossier))?\s*[.!?]*$", re.IGNORECASE)
_RU_ORD_RE = re.compile(r"^(?:(?:открой|откройте|выбери)\s+)?(первый|первую|второй|вторую|третий|третью|четвёртый|четвертый|последний|последнюю)(?:\s+(?:файл|папку))?\s*[.!?]*$", re.IGNORECASE)
_FR_SEND_RE = re.compile(r"^(?:envoie|envoyez|envoyer|partage|partagez)(?:-(?:le|la)|\s+(?:le|la|ça|ca|cela|celui-l[àa]|ce\s+fichier))\s+(?:à|a)\s+([\w .'-]{1,60}?)\s*[.!?]*$", re.IGNORECASE)
_RU_SEND_RE = re.compile(r"^(?:отправь|отправьте|отправить|поделись|скинь)\s+(?:это|его|её|ее|этот\s+файл)\s+([\w .'-]{1,60}?)\s*[.!?]*$", re.IGNORECASE)
_FR_SAME_RE = re.compile(r"^(?:fais\s+)?(?:la\s+)?(?:même|meme)\s+chose\s+(?:pour|avec)\s+l['’]autre(?:\s+fichier)?\s*[.!?]*$", re.IGNORECASE)
_RU_SAME_RE = re.compile(r"^(?:сделай\s+)?то\s+же\s+самое\s+(?:с|для)\s+друг(?:им|ого)(?:\s+файл(?:ом|а))?\s*[.!?]*$", re.IGNORECASE)


def canonical_followup(raw: str) -> str:
    """Translate a French or Russian follow-up into the English phrasing the rules match."""
    text = (raw or "").strip()
    if not text or not _FR_RU_HINT_RE.search(text):
        return text
    m = _FR_ORD_RE.match(text)
    if m:
        return "the " + _FR_ORD[m.group(1).lower()] + " one"
    m = _RU_ORD_RE.match(text)
    if m:
        return "the " + _RU_ORD[m.group(1).lower()] + " one"
    m = _FR_SEND_RE.match(text) or _RU_SEND_RE.match(text)
    if m:
        return "send that to " + m.group(1).strip()
    if _FR_SAME_RE.match(text) or _RU_SAME_RE.match(text):
        return "do the same for the other file"
    for pat, repl in _FR_RU_PATTERNS:
        if pat.match(text):
            return pat.sub(repl, text)
    return text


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



# --- pending follow-up actions (Upgrade 119) --------------------------------


def _set_pending(base: Path, item: dict[str, Any]) -> None:
    """Register one bounded pending follow-up for this SiOS home (replaces any earlier one)."""
    key = _key(base)
    with _LOCK, _StoreLock(key):
        _load(key)
        _PENDING[key] = dict(item)
        _save(key)


def _take_pending(base: Path) -> tuple[dict[str, Any] | None, bool]:
    """Pop the pending follow-up (single use). Returns (item, expired)."""
    key = _key(base)
    with _LOCK, _StoreLock(key):
        _load(key)
        item = _PENDING.pop(key, None)
        if item is not None:
            _save(key)
    if item is None:
        return None, False
    if time.time() > float(item.get("expires", 0) or 0):
        return None, True
    return item, False


def _peek_pending(base: Path) -> dict[str, Any] | None:
    key = _key(base)
    with _LOCK, _StoreLock(key):
        _load(key)
        item = _PENDING.get(key)
    return dict(item) if isinstance(item, dict) else None


def _share_confirmed_reply(item: dict[str, Any], base: Path) -> dict[str, Any]:
    """After a yes: send through the channel named in the confirmation question (Upgrade 121)."""
    from sios.core.send_to_people import execute_confirmed_send

    who = str(item.get("recipient") or "them")
    try:
        res = execute_confirmed_send(item, base)
    except Exception:
        res = {"ok": False, "sent": False, "message": f"Something went wrong, so nothing was sent to {who}."}
    out = _reply(
        str(res.get("message") or ""),
        "conversation_share_confirmed",
        {
            "resolved_reference": str(item.get("path") or ""),
            "recipient": who,
            "channel": res.get("channel"),
            "sent": bool(res.get("sent")),
            "handed_off": bool(res.get("handed_off")),
            "mutated": bool(res.get("ok")),
        },
    )
    if res.get("link"):
        out["data"]["share_link"] = res["link"]
    out["data"]["read_only"] = not bool(res.get("ok"))
    return out


def set_archive_run_pending(inner_path: str, archive_name: str, base_dir: Path | str | None = None) -> None:
    """Remember that an extracted archive contains a program the user may want to run (ADR 0196)."""
    if not inner_path or not _safe_path(inner_path):
        return
    base = Path(_key(base_dir))
    _set_pending(base, {
        "kind": "archive_run",
        "path": str(inner_path),
        "archive": str(archive_name or ""),
        "expires": time.time() + 600.0,
    })


def _resolve_archive_answer(raw: str, base: Path, route: Callable[[str], dict[str, Any]] | None) -> dict[str, Any] | None:
    item = _peek_pending(base)
    if not item or item.get("kind") != "archive_run":
        return None
    try:
        from sios.core.pending_confirm import classify_confirmation_reply

        kind = classify_confirmation_reply(raw)
    except Exception:
        return None
    name = Path(str(item.get("path") or "")).name
    if kind == "ambiguous":
        return _reply(f"Just to be sure — should I run {name}? Say yes or no.", "conversation_archive_clarify", pending=True)
    if kind not in ("yes", "no"):
        return None
    taken, expired = _take_pending(base)
    if expired or taken is None:
        if kind == "yes":
            return _reply(f"That question expired, so I didn't run {name}. Ask me again if you still want it.", "conversation_pending_expired")
        return None
    if kind == "no":
        return _reply(f"Okay, I won't run {name}. The extracted files stay where they are.", "conversation_archive_cancelled", {"cancelled": True})
    # Yes: run it only through the normal router/opener, so every safety check still applies.
    res = _open_via_router(str(taken.get("path") or ""), route)
    data = dict(res.get("data") or {})
    data["archive_confirmed"] = True
    res["data"] = data
    return res


def _resolve_pending_answer(raw: str, base: Path) -> dict[str, Any] | None:
    """Handle yes/no answers to a pending follow-up question such as 'send that to Alex?'."""
    peeked = _peek_pending(base)
    if peeked is None or peeked.get("kind") == "archive_run":
        return None
    try:
        from sios.core.pending_confirm import classify_confirmation_reply

        kind = classify_confirmation_reply(raw)
    except Exception:
        return None
    if kind == "ambiguous":
        item = _peek_pending(base) or {}
        if time.time() > float(item.get("expires", 0) or 0):
            _take_pending(base)
            return None
        name = Path(str(item.get("path") or "")).name
        return _reply(
            f"Just to be sure — should I send {name} to {item.get('recipient', 'them')}? Say yes or no.",
            "conversation_share_clarify",
            pending=True,
        )
    if kind not in ("yes", "no"):
        return None
    item, expired = _take_pending(base)
    if expired:
        if kind == "yes":
            return _reply("That question expired, so nothing was sent. Ask me again if you still want it.", "conversation_pending_expired")
        return None
    if item is None or item.get("kind") != "share":
        return None
    if kind == "no":
        name = Path(str(item.get("path") or "")).name
        return _reply(f"Okay, I won't send {name} to {item.get('recipient', 'them')}. Nothing was sent.", "conversation_share_cancelled", {"cancelled": True})
    return _share_confirmed_reply(item, base)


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
    key = _key(base_dir)
    base = Path(key)
    try:
        from sios.core.pending_confirm import get_pending_proposal

        if get_pending_proposal(base) is not None and not _RISKY_SWAP_RE.match(raw):
            return None
    except Exception:
        pass
    try:
        answered = _resolve_pending_answer(raw, base)
    except Exception:
        answered = None
    if answered is not None:
        return answered
    try:
        archive_answer = _resolve_archive_answer(raw, base, route)
    except Exception:
        archive_answer = None
    if archive_answer is not None:
        return archive_answer
    try:
        from sios.core.send_to_people import handle_contacts_command

        contacts = handle_contacts_command(raw, base)
    except Exception:
        contacts = None
    if contacts is not None:
        return contacts
    direct = _direct_send(raw, base)
    if direct is not None:
        return direct
    canon = canonical_followup(raw)
    with _LOCK, _StoreLock(key):
        turns = deque(_load(key), maxlen=MAX_TURNS)
    try:
        res = _resolve_rules(canon, turns, base, route)
    except Exception:
        res = None
    if res is None:
        res = _resolve_with_llm(canon, turns, base, route)
    return res


# --- direct send requests and protected opened files (Upgrade 121) -----------

_SEND_FILE_RE = re.compile(
    r"^" + _POLITE + r"(?:send|share|email|e-mail|mail)\s+(?:the\s+file\s+|file\s+)?(.+?\.[A-Za-z0-9]{1,8})\s+(?:to|with)\s+([\w .'-]{1,60}?)\s*[.!?]*$",
    re.IGNORECASE,
)
_FR_SEND_FILE_RE = re.compile(
    r"^(?:envoie|envoyez|envoyer|partage|partagez)\s+(?:le\s+fichier\s+)?(.+?\.[A-Za-z0-9]{1,8})\s+(?:à|a)\s+([\w .'-]{1,60}?)\s*[.!?]*$",
    re.IGNORECASE,
)
_RU_SEND_FILE_RE = re.compile(
    r"^(?:отправь|отправьте|отправить|поделись|скинь)\s+(?:файл\s+)?(.+?\.[A-Za-z0-9]{1,8})\s+([\w .'-]{1,60}?)\s*[.!?]*$",
    re.IGNORECASE,
)
_PRONOUNS = frozenset({"it", "that", "this", "that one", "that file", "le", "la", "ça", "ca", "cela"})


def _locate_named_file(name: str) -> str:
    """Find a file named by the user in the six standard folders (or an absolute path they gave)."""
    name = name.strip().strip("'\"")
    if name.startswith(("/", "~/")):
        return str(Path(name).expanduser())
    if "/" in name:
        return ""
    home = Path.home()
    hits = []
    for folder in _FOLDERS:
        cand = home / folder / name
        try:
            if cand.is_file():
                hits.append(str(cand))
        except OSError:
            continue
    return hits[0] if len(hits) == 1 else ""


def _direct_send(raw: str, base: Path) -> dict[str, Any] | None:
    m = _SEND_FILE_RE.match(raw) or _FR_SEND_FILE_RE.match(raw) or _RU_SEND_FILE_RE.match(raw)
    if not m:
        return None
    fname, who = m.group(1).strip(), m.group(2).strip()
    if fname.lower() in _PRONOUNS:
        return None
    from sios.security.guard import is_secret_path

    expanded = str(Path(fname).expanduser()) if fname.startswith(("/", "~/")) else fname
    if (fname.startswith(("/", "~/")) or ".ssh" in fname) and (not _safe_path(expanded) or is_secret_path(expanded)[0]):
        return _reply(
            f"I won't send {Path(fname).name} to {who}: it is a protected or secret file. Nothing was sent.",
            "conversation_share_refused",
            {"recipient": who, "refused": True, "sent": False},
        )
    target = _locate_named_file(fname)
    if not target:
        return None
    return _prepare_share(target, who, base)
