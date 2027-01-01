"""Bounded, local-only short-term dialogue state & conversational follow-ups (Upgrade 94 / ADR 0170).

Tracks the last MAX_DIALOGUE_TURNS conversational turns (actions, targets, folders,
files, plans, and results) in process memory only, so read-only chat never writes SIOS_HOME.
"""

from __future__ import annotations

# hashlib and json load on first use (dialogue persistence), not on the first chat reply (ADR 0202).
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from sios.core.assistant_context import AssistantContext, sanitize_context
# sios.security.guard is imported on the first secret-path check, not at
# module import, so a first chat reply that checks no path does not pay
# for the guard module (ADR 0202). The check itself is unchanged.
def is_secret_path(path):
    from sios.security.guard import is_secret_path as _guard_is_secret_path

    return _guard_is_secret_path(path)

MAX_DIALOGUE_TURNS = 12
MAX_TURN_FILES = 20
DIALOGUE_STATE_FILENAME = "dialogue_state.json"
DIALOGUE_TTL_SECONDS = 600.0

_CLEAR_RE = re.compile(
    r"^(?:clear|reset|forget|wipe)\s+(?:the\s+|our\s+|this\s+)?(?:conversation|dialogue|chat(?:\s+history)?|context)"
    r"|^(?:forget\s+(?:that|it|all\s+of\s+that)|oublie\s+(?:ça|ca)|забудь\s+это)\s*[.!?]*$"
    r"|^(?:start\s+(?:a\s+)?(?:new|fresh)\s+(?:conversation|chat)|new\s+conversation|start\s+fresh)"
    r"|^(?:efface|réinitialise|oublie)\s+(?:la\s+|notre\s+)?conversation|^nouvelle\s+conversation"
    r"|^(?:сбрось|очисти|забудь)\s+(?:этот\s+)?(?:разговор|диалог|чат)|^новый\s+разговор$",
    re.IGNORECASE,
)

_WHAT_DID_YOU_DO_RE = re.compile(
    r"^(?:what\s+did\s+(?:you|we)\s+just\s+do|what\s+just\s+happened|what\s+was\s+that"
    r"|qu['’]est[- ]ce\s+que\s+tu\s+viens\s+de\s+faire"
    r"|что\s+ты\s+только\s+что\s+сделал[а]?)\s*[.!?]*$",
    re.IGNORECASE,
)

_REPEAT_RE = re.compile(
    r"^(?:do\s+that\s+again|do\s+it\s+again|repeat\s+(?:that|it|last\s+action)|again|one\s+more\s+time"
    r"|refais[- ]?(?:le|ça|ca)|répète\s+(?:ça|ca)|encore"
    r"|повтори\s+(?:это|ещё\s+раз|еще\s+раз)|сделай\s+это\s+(?:снова|опять|ещё\s+раз|еще\s+раз))\s*[.!?]*$",
    re.IGNORECASE,
)

_UNDO_FOLLOWUP_RE = re.compile(
    r"^(?:undo\s+(?:that|it)|never\s*mind|take\s+that\s+back|revert\s+(?:that|it)"
    r"|annule\s+(?:ça|ca)|laisse\s+tomber"
    r"|отмени\s+это|не\s+надо|верни\s+(?:всё\s+)?назад)\s*[.!?]*$",
    re.IGNORECASE,
)

_SAME_FOR_RE = re.compile(
    r"^(?:(?:do\s+)?(?:the\s+)?same\s+(?:for|with|in|on)\s+"
    r"|now\s+do\s+(?:it|that|the\s+same)\s+(?:for|with|in|on)\s+"
    r"|do\s+(?:it|that)\s+(?:for|in)\s+"
    r"|(?:fais\s+)?pareil\s+(?:pour|avec|dans)\s+"
    r"|(?:теперь\s+)?(?:сделай\s+)?то\s+же\s+(?:самое\s+)?(?:для|в)\s+)(.+?)\s*[.!?]*$",
    re.IGNORECASE,
)

_EXTEND_PLAN_RE = re.compile(
    r"^(?:and\s+also|oh\s+and(?:\s+also)?|also|plus|and\s+then|et\s+aussi|et\s+en\s+plus|и\s+ещё|и\s+еще|а\s+также)\s+(.+)$",
    re.IGNORECASE,
)

_EXTEND_FR_REMIND_RE = re.compile(
    r"^et\s+rappelle[- ]moi\s+(?:aussi\s+)?(.+)$",
    re.IGNORECASE,
)

_PRONOUN_OPEN_RE = re.compile(
    r"^(?:please\s+|now\s+)?(?:open|show|launch|view)\s+(it|them|that|those|that\s+file|that\s+folder|those\s+files)(?:\s+(?:for\s+me|now|please|up))*\s*[.!?]*$"
    r"|^(?:maintenant\s+)?(?:ouvre|affiche)[- ]?(le|la|les|ça|ca)(?:\s+(?:maintenant|stp|s['’]il\s+te\s+pla[îi]t))*\s*[.!?]*$"
    r"|^(?:теперь\s+|пожалуйста\s+)?(?:открой|покажи)\s+(это|его|её|ее|их)(?:\s+(?:сейчас|пожалуйста))*\s*[.!?]*$",
    re.IGNORECASE,
)

_PRONOUN_DELETE_RE = re.compile(
    r"^(?:please\s+|now\s+)?(?:delete|remove|erase|trash)\s+(it|them|that|those|that\s+file|that\s+folder|those\s+files)(?:\s+(?:for\s+me|now|please))*\s*[.!?]*$"
    r"|^(?:maintenant\s+)?(?:supprime|efface)[- ]?(le|la|les|ça|ca)(?:\s+(?:maintenant|stp|s['’]il\s+te\s+pla[îi]t))*\s*[.!?]*$"
    r"|^(?:теперь\s+|пожалуйста\s+)?(?:удали|сотри)\s+(это|его|её|ее|их)(?:\s+(?:сейчас|пожалуйста))*\s*[.!?]*$",
    re.IGNORECASE,
)

_DEST_ANAPHORA_RE = re.compile(
    r"(?:\b(?:there|into\s+it|in\s+there|to\s+there|into\s+that\s+folder|to\s+that\s+folder|in\s+that\s+folder"
    r"|dedans|l[àa]-dedans|dans\s+ce\s+dossier|vers\s+ce\s+dossier|dans\s+ce\s+r[ée]pertoire|vers\s+ce\s+r[ée]pertoire)\b"
    r"|(?:(?<![а-яА-ЯёЁ])(?:туда|в\s+эту\s+папку|в\s+этот\s+каталог|в\s+не[ёе]|в\s+него)(?![а-яА-ЯёЁ])))",
    re.IGNORECASE,
)

_PRONOUN_MOVE_RE = re.compile(
    r"^(?:move|put)\s+(it|them|that|those|those\s+files)\s+(?:to|into|in)\s+(.+?)\s*[.!?]*$",
    re.IGNORECASE,
)

_PRONOUN_RENAME_RE = re.compile(
    r"^rename\s+(it|them|that|those|that\s+file|those\s+files)\s+to\s+(.+?)\s*[.!?]*$",
    re.IGNORECASE,
)

_AMBIGUOUS_BARE_RE = re.compile(
    r"^(?:do\s+it|change\s+it|fix\s+(?:it|that)|handle\s+(?:it|that)|process\s+(?:it|them)"
    r"|fais[- ]le|change[- ]le|сделай\s+это|исправь\s+это)\s*[.!?]*$",
    re.IGNORECASE,
)

_SECRET_TOKEN_RE = re.compile(
    r"(?:\.ssh|\.gnupg|\.aws|\.kube|\.env\b|id_rsa|id_ed25519|/etc/shadow|keychain|wallet\.dat|credentials)",
    re.IGNORECASE,
)

_FOLDER_WORDS: tuple[str, ...] = (
    "Documents",
    "Downloads",
    "Desktop",
    "Pictures",
    "Photos",
    "Music",
    "Videos",
)


def _is_path_secret(value: str) -> bool:
    if not value:
        return False
    if _SECRET_TOKEN_RE.search(value):
        return True
    try:
        blocked, _ = is_secret_path(Path(value))
        return bool(blocked)
    except Exception:
        return True


def _sanitize_text(text: str, max_len: int = 300) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if _SECRET_TOKEN_RE.search(cleaned):
        return "[redacted private path]"
    return cleaned[:max_len]


def _sanitize_paths(items: list[str] | tuple[str, ...]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        s = str(raw or "").strip()
        if not s or s in seen:
            continue
        if _is_path_secret(s):
            continue
        seen.add(s)
        out.append(s)
        if len(out) >= MAX_TURN_FILES:
            break
    return out


def _sanitize_plan_dict(plan: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(plan, dict):
        return None
    steps = plan.get("steps")
    if not isinstance(steps, list):
        return None
    safe_steps: list[dict[str, Any]] = []
    for st in steps[:8]:
        if not isinstance(st, dict):
            continue
        target = str(st.get("target") or "")
        if target and _is_path_secret(target):
            continue
        params = dict(st.get("params") or {}) if isinstance(st.get("params"), dict) else {}
        for k in ("path", "src_dir", "dst_dir", "target"):
            if k in params and _is_path_secret(str(params[k])):
                return None
        if isinstance(params.get("selected_files"), list):
            params["selected_files"] = _sanitize_paths(params["selected_files"])
        safe_steps.append({**st, "params": params})
    if not safe_steps:
        return None
    return {
        "chain_id": str(plan.get("chain_id") or ""),
        "raw_text": _sanitize_text(str(plan.get("raw_text") or "")),
        "steps": safe_steps,
        "created_at": str(plan.get("created_at") or datetime.now().isoformat(timespec="seconds")),
        "truncated": bool(plan.get("truncated", False)),
        "original_step_count": int(plan.get("original_step_count") or len(safe_steps)),
        "requires_native_approval_steps": list(plan.get("requires_native_approval_steps") or []),
    }


@dataclass
class DialogueTurn:
    """One bounded, sanitized conversational turn."""

    ts: str
    user_text: str
    reply_summary: str
    intent: str
    action: str = ""
    targets: list[str] = field(default_factory=list)
    folder: str = ""
    files: list[str] = field(default_factory=list)
    result_ok: bool = True
    mutated: bool = False
    plan: dict[str, Any] | None = None
    repeatable_text: str = ""
    input_style: str = "text"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "user_text": self.user_text,
            "reply_summary": self.reply_summary,
            "intent": self.intent,
            "action": self.action,
            "targets": list(self.targets),
            "folder": self.folder,
            "files": list(self.files),
            "result_ok": self.result_ok,
            "mutated": self.mutated,
            "plan": self.plan,
            "repeatable_text": self.repeatable_text,
            "input_style": self.input_style,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DialogueTurn":
        folder = str(raw.get("folder") or "").strip()
        if folder and _is_path_secret(folder):
            folder = ""
        return cls(
            ts=str(raw.get("ts") or ""),
            user_text=_sanitize_text(str(raw.get("user_text") or "")),
            reply_summary=_sanitize_text(str(raw.get("reply_summary") or "")),
            intent=str(raw.get("intent") or ""),
            action=str(raw.get("action") or ""),
            targets=_sanitize_paths(list(raw.get("targets") or [])),
            folder=folder,
            files=_sanitize_paths(list(raw.get("files") or [])),
            result_ok=bool(raw.get("result_ok", True)),
            mutated=bool(raw.get("mutated", False)),
            plan=_sanitize_plan_dict(raw.get("plan")),
            repeatable_text=_sanitize_text(str(raw.get("repeatable_text") or "")),
            input_style=str(raw.get("input_style") or "text"),
        )


# Short-term dialogue memory shared across desktop & one-shot CLI via a private 0600
# runtime file (in $XDG_RUNTIME_DIR/sios or SIOS_HOME/runtime), expiring after 10 min.
_MEMORY: dict[str, list[DialogueTurn]] = {}
_MEMORY_TS: dict[str, float] = {}


def _state_key(base_dir: Path | str) -> str:
    try:
        return str(Path(base_dir).resolve())
    except OSError:
        return str(base_dir)


def dialogue_state_path(base_dir: Path | str) -> Path:
    """Return the private runtime file path for shared short-term dialogue state."""
    import hashlib

    key = _state_key(base_dir)
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg:
        xdg_path = Path(xdg)
        try:
            if xdg_path.is_dir() and not xdg_path.is_symlink():
                st = xdg_path.stat()
                if st.st_uid == os.getuid():
                    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
                    return xdg_path / "sios" / f"dialogue-{digest}.json"
        except OSError:
            pass
    return Path(base_dir) / "runtime" / DIALOGUE_STATE_FILENAME


def _unlink_quiet(path: Path) -> bool:
    try:
        if path.exists() or path.is_symlink():
            path.unlink()
            return True
    except OSError:
        pass
    return False


def _read_shared_file(path: Path, now_ts: float) -> tuple[list[DialogueTurn] | None, bool]:
    """Return (turns_or_none, was_expired). Fail-closed on symlinks or foreign ownership."""
    import json

    try:
        if path.is_symlink() or not path.is_file():
            return None, False
        st = path.stat()
        if st.st_uid != os.getuid():
            return None, False
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None, False
    if not isinstance(raw, dict):
        return None, False
    updated_at = float(raw.get("updated_at") or 0.0)
    if updated_at <= 0.0 or (now_ts - updated_at) > DIALOGUE_TTL_SECONDS:
        _unlink_quiet(path)
        return [], True
    raw_turns = raw.get("turns")
    if not isinstance(raw_turns, list):
        return [], False
    turns = [DialogueTurn.from_dict(item) for item in raw_turns[-MAX_DIALOGUE_TURNS:] if isinstance(item, dict)]
    return turns, False


def _write_shared_file(path: Path, turns: list[DialogueTurn], now_ts: float) -> None:
    """Atomically write bounded, sanitized dialogue turns with mode 0600."""
    import json

    try:
        parent = path.parent
        parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass
        if path.is_symlink():
            return
        safe_turns = [DialogueTurn.from_dict(t.to_dict()).to_dict() for t in turns[-MAX_DIALOGUE_TURNS:]]
        payload = json.dumps(
            {"version": 1, "updated_at": now_ts, "turns": safe_turns},
            ensure_ascii=False,
        )
        tmp_path = parent / f".{path.name}.{os.getpid()}.tmp"
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, payload.encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_dialogue_turns(base_dir: Path | str, *, now: float | None = None) -> list[DialogueTurn]:
    """Load bounded short-term dialogue turns from shared 0600 runtime file (10-min TTL)."""
    key = _state_key(base_dir)
    now_ts = time.time() if now is None else float(now)
    path = dialogue_state_path(base_dir)
    file_turns, expired = _read_shared_file(path, now_ts)
    if expired:
        _MEMORY.pop(key, None)
        _MEMORY_TS.pop(key, None)
        return []
    if file_turns is not None:
        _MEMORY[key] = list(file_turns)
        _MEMORY_TS[key] = now_ts
        return list(file_turns)
    mem_ts = _MEMORY_TS.get(key, 0.0)
    if mem_ts and (now_ts - mem_ts) > DIALOGUE_TTL_SECONDS:
        _MEMORY.pop(key, None)
        _MEMORY_TS.pop(key, None)
        return []
    return list(_MEMORY.get(key, []))


def save_dialogue_turns(
    base_dir: Path | str,
    turns: list[DialogueTurn],
    *,
    now: float | None = None,
) -> None:
    """Save bounded, sanitized dialogue turns to memory and private 0600 shared runtime file."""
    key = _state_key(base_dir)
    now_ts = time.time() if now is None else float(now)
    bounded = [DialogueTurn.from_dict(t.to_dict()) for t in turns[-MAX_DIALOGUE_TURNS:]]
    _MEMORY[key] = list(bounded)
    _MEMORY_TS[key] = now_ts
    _write_shared_file(dialogue_state_path(base_dir), bounded, now_ts)


def clear_dialogue_state(base_dir: Path | str) -> bool:
    """Clear short-term dialogue state in memory and remove the shared runtime file."""
    key = _state_key(base_dir)
    had_mem = key in _MEMORY
    _MEMORY.pop(key, None)
    _MEMORY_TS.pop(key, None)
    had_file = _unlink_quiet(dialogue_state_path(base_dir))
    return had_mem or had_file


def _extract_targets_from_data(data: dict[str, Any]) -> tuple[list[str], str, list[str], dict[str, Any] | None]:
    targets: list[str] = []
    folder = ""
    files: list[str] = []
    plan = _sanitize_plan_dict(data.get("plan")) if isinstance(data.get("plan"), dict) else None

    for key in ("path", "target", "file", "opened", "created"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            targets.append(val.strip())
    for key in ("folder", "dst_dir", "focused_folder", "directory"):
        val = data.get(key)
        if isinstance(val, str) and val.strip() and not folder:
            folder = val.strip()
            targets.append(folder)
    for key in ("files", "selected_files", "moved", "created_files", "targets"):
        val = data.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    files.append(item.strip())
                elif isinstance(item, dict):
                    p = str(item.get("dst") or item.get("path") or item.get("target") or "").strip()
                    if p:
                        files.append(p)
    if plan is not None:
        for st in plan.get("steps") or []:
            act = str(st.get("action") or "")
            params = st.get("params") if isinstance(st.get("params"), dict) else {}
            if act == "chain_create_folder":
                p = str(params.get("path") or st.get("target") or "").strip()
                if p:
                    folder = p
                    targets.append(p)
            elif act == "chain_move_files":
                dst = str(params.get("dst_dir") or st.get("target") or "").strip()
                if dst:
                    folder = dst
                    targets.append(dst)
                for sf in params.get("selected_files") or []:
                    if isinstance(sf, str) and sf.strip():
                        files.append(sf.strip())
            elif act in {"chain_open_target", "chain_delete_target"}:
                t = str(params.get("target") or st.get("target") or "").strip()
                if t:
                    targets.append(t)
                    files.append(t)

    safe_folder = "" if (folder and _is_path_secret(folder)) else folder
    safe_files = _sanitize_paths(files)
    safe_targets = _sanitize_paths(targets + safe_files)
    return safe_targets, safe_folder, safe_files, plan


_NON_REPEATABLE_INTENTS: frozenset[str] = frozenset(
    {
        "dialogue_clear",
        "dialogue_summary",
        "dialogue_clarify",
        "dialogue_undo",
        "pending_confirm_clarify",
        "pending_confirm_cancelled",
        "pending_confirm_expired",
        "action_journal_status",
        "interface_mode_switch",
        "workspace_mode",
        "local_ai_plan_fallback",
    }
)


def record_dialogue_turn(
    base_dir: Path | str,
    *,
    user_text: str,
    reply: str,
    intent: str,
    data: dict[str, Any] | None = None,
    input_style: str = "text",
) -> DialogueTurn | None:
    """Append one sanitized turn to the bounded short-term dialogue state."""
    if intent in {"dialogue_clear", "dialogue_summary", "dialogue_clarify", "interface_mode_switch"}:
        return None
    payload = data if isinstance(data, dict) else {}
    targets, folder, files, plan = _extract_targets_from_data(payload)
    if _SECRET_TOKEN_RE.search(user_text or ""):
        return None
    mutated = bool(payload.get("mutated", False))
    result_ok = bool(payload.get("ok", True))
    repeatable = ""
    if intent not in _NON_REPEATABLE_INTENTS and intent != "task_chain_executed":
        repeatable = _sanitize_text(str(payload.get("resolved_command") or user_text))
    elif intent == "task_chain_executed" and plan is not None:
        repeatable = _sanitize_text(str(plan.get("raw_text") or ""))

    turn = DialogueTurn(
        ts=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        user_text=_sanitize_text(user_text),
        reply_summary=_sanitize_text(reply, max_len=240),
        intent=str(intent or ""),
        action=str(payload.get("action") or intent or ""),
        targets=targets,
        folder=folder,
        files=files,
        result_ok=result_ok,
        mutated=mutated,
        plan=plan,
        repeatable_text=repeatable,
        input_style="voice" if input_style == "voice" else "text",
    )

    turns = load_dialogue_turns(base_dir)
    turns.append(turn)
    save_dialogue_turns(base_dir, turns)
    return turn


def format_recent_dialogue_for_prompt(base_dir: Path | str, limit: int = 4) -> str:
    """Compact non-secret summary of recent turns for the local AI planner."""
    turns = load_dialogue_turns(base_dir)[-max(1, limit) :]
    if not turns:
        return ""
    lines: list[str] = []
    for t in turns:
        tgt = f" [targets: {', '.join(t.targets[:3])}]" if t.targets else ""
        lines.append(f"- User: {t.user_text} -> {t.intent}{tgt}")
    return "\n".join(lines)


def is_plan_extension_text(text: str) -> bool:
    """Return True if *text* looks like a plan-extension follow-up ('and also ...')."""
    raw = (text or "").strip()
    return bool(_EXTEND_PLAN_RE.match(raw) or _EXTEND_FR_REMIND_RE.match(raw))


def _extract_extension_clause(text: str) -> str:
    raw = (text or "").strip()
    m_fr = _EXTEND_FR_REMIND_RE.match(raw)
    if m_fr:
        return f"remind me {m_fr.group(1).strip()}"
    m = _EXTEND_PLAN_RE.match(raw)
    if m:
        return m.group(1).strip()
    return ""


def _last_actionable_turn(turns: list[DialogueTurn]) -> DialogueTurn | None:
    for t in reversed(turns):
        if t.repeatable_text or t.plan is not None:
            return t
    return None


def _collect_pronoun_candidates(
    turns: list[DialogueTurn],
    context: AssistantContext | dict[str, Any] | None,
) -> tuple[list[str], str]:
    ctx = sanitize_context(context) if context is not None else AssistantContext()
    if ctx.selected_files:
        return _sanitize_paths(ctx.selected_files), ctx.focused_folder
    for t in reversed(turns):
        if t.files:
            return list(t.files), t.folder
        if t.targets:
            return list(t.targets), t.folder
        if t.folder:
            return [t.folder], t.folder
    if ctx.focused_folder:
        return [ctx.focused_folder], ctx.focused_folder
    return [], ""


def _substitute_target(prev_text: str, prev_turn: DialogueTurn, new_target: str) -> str:
    text = prev_text.strip()
    candidates: list[str] = []
    if prev_turn.folder:
        candidates.append(Path(prev_turn.folder).name)
        candidates.append(prev_turn.folder)
    for t in prev_turn.targets:
        name = Path(t).name
        if name and name not in candidates:
            candidates.append(name)
    candidates.extend(_FOLDER_WORDS)
    candidates.extend(("wi-fi", "wifi", "bluetooth", "night light", "do not disturb", "power saving"))
    for tok in candidates:
        if not tok:
            continue
        pat = re.compile(r"\b" + re.escape(tok) + r"\b", re.IGNORECASE)
        if pat.search(text):
            return pat.sub(new_target, text, count=1)
    m_prep = re.search(r"\b(in|for|from|to|on)\s+([A-Za-z0-9._\-]+)\s*$", text, re.IGNORECASE)
    if m_prep:
        return text[: m_prep.start(2)] + new_target
    return f"{text} for {new_target}"


def _build_plan_response(
    plan: Any,
    base: Path,
    home_dir: Path | str | None,
    *,
    intent: str = "task_chain_plan",
    extra_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from sios.core.pending_confirm import set_pending_proposal
    from sios.core.task_chain import format_chain_plan_reply

    set_pending_proposal(
        base,
        action="task_chain_execute",
        target_id=plan.chain_id,
        summary=f"run all {len(plan.steps)} steps in this plan",
        meta={
            "plan": plan.to_dict(),
            "home_dir": str(home_dir) if home_dir is not None else "",
        },
    )
    data = {
        "read_only": True,
        "mutated": False,
        "pending_proposal": True,
        "plan": plan.to_dict(),
    }
    if extra_data:
        data.update(extra_data)
    return {
        "reply": format_chain_plan_reply(plan),
        "intent": intent,
        "tab": "files",
        "data": data,
    }


def _resolve_extend_plan(
    clause: str,
    turns: list[DialogueTurn],
    base: Path,
    home_dir: Path | str | None,
    context: AssistantContext | dict[str, Any] | None,
) -> dict[str, Any]:
    from sios.core.pending_confirm import get_pending_proposal
    from sios.core.task_chain import MAX_CHAIN_STEPS, TaskChainPlan, _parse_single_step

    home = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    ctx = sanitize_context(context) if context is not None else AssistantContext()

    base_plan: TaskChainPlan | None = None
    prop = get_pending_proposal(base)
    if prop is not None and prop.action == "task_chain_execute" and isinstance(prop.meta.get("plan"), dict):
        base_plan = TaskChainPlan.from_dict(prop.meta["plan"])
    else:
        for t in reversed(turns):
            if t.plan is not None:
                base_plan = TaskChainPlan.from_dict(t.plan)
                break
        if base_plan is None:
            prev = _last_actionable_turn(turns)
            if prev is not None and prev.repeatable_text:
                first_step, lf = _parse_single_step(prev.repeatable_text, 1, home=home, ctx=ctx, last_folder=None)
                base_plan = TaskChainPlan(
                    chain_id=f"chain-ext-{len(turns)}",
                    raw_text=prev.repeatable_text,
                    steps=[first_step],
                    created_at=datetime.now().isoformat(timespec="seconds"),
                    original_step_count=1,
                )
                if lf is not None:
                    ctx.focused_folder = str(lf)

    if base_plan is None:
        return {
            "reply": f"I don't have an active plan to add '{clause}' to. What would you like me to do first?",
            "intent": "dialogue_clarify",
            "tab": "",
            "data": {"read_only": True, "mutated": False, "clarification": True},
        }

    if len(base_plan.steps) >= MAX_CHAIN_STEPS:
        return {
            "reply": f"This plan already has the maximum of {MAX_CHAIN_STEPS} steps. Confirm or cancel it first before adding more.",
            "intent": "dialogue_clarify",
            "tab": "files",
            "data": {"read_only": True, "mutated": False, "max_steps_reached": True},
        }

    last_folder: Path | None = Path(ctx.focused_folder) if ctx.focused_folder else None
    for st in base_plan.steps:
        if st.action in {"chain_create_folder", "chain_move_files"} and st.target:
            last_folder = Path(st.target)
    new_step, _ = _parse_single_step(
        clause,
        len(base_plan.steps) + 1,
        home=home,
        ctx=ctx,
        last_folder=last_folder,
    )
    all_steps = list(base_plan.steps) + [new_step]
    approval_steps = [
        s.step_id for s in all_steps if s.params.get("requires_native_approval") or s.action in {"chain_delete_target", "chain_open_target"}
    ]
    extended = TaskChainPlan(
        chain_id=base_plan.chain_id or f"chain-ext-{len(turns)}",
        raw_text=f"{base_plan.raw_text} and also {clause}",
        steps=all_steps,
        created_at=datetime.now().isoformat(timespec="seconds"),
        truncated=base_plan.truncated,
        original_step_count=len(all_steps),
        requires_native_approval_steps=approval_steps,
    )
    return _build_plan_response(
        extended,
        base,
        home_dir,
        intent="dialogue_plan_extended",
        extra_data={"extended_with": clause},
    )


def _resolve_pronoun_action(
    verb: str,
    pronoun: str,
    extra_arg: str,
    turns: list[DialogueTurn],
    base: Path,
    home_dir: Path | str | None,
    context: AssistantContext | dict[str, Any] | None,
) -> dict[str, Any]:
    from sios.core.task_chain import MAX_CHAIN_STEPS, TaskChainPlan, _parse_single_step

    home = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    ctx = sanitize_context(context) if context is not None else AssistantContext()
    candidates, folder = _collect_pronoun_candidates(turns, ctx)
    is_plural = pronoun.lower() in {"them", "those", "those files", "les", "их"}

    if not candidates:
        return {
            "reply": f"Which file or folder would you like me to {verb}?",
            "intent": "dialogue_clarify",
            "tab": "files",
            "data": {"read_only": True, "mutated": False, "clarification": True},
        }

    if not is_plural and len(candidates) > 1:
        names = [Path(c).name or c for c in candidates[:3]]
        choices = " or ".join(names[:2]) if len(names) == 2 else ", ".join(names[:-1]) + f", or {names[-1]}"
        return {
            "reply": f"Which one did you mean to {verb} — {choices}?",
            "intent": "dialogue_clarify",
            "tab": "files",
            "data": {"read_only": True, "mutated": False, "clarification": True, "candidates": names},
        }

    selected = candidates[:MAX_CHAIN_STEPS] if is_plural else [candidates[0]]
    safe_selected = _sanitize_paths(selected)
    if not safe_selected:
        return {
            "reply": "That path is protected and cannot be accessed through conversational follow-ups.",
            "intent": "dialogue_blocked_secret",
            "tab": "privacy",
            "data": {"read_only": True, "mutated": False, "blocked": True},
        }

    ctx_with_sel = AssistantContext(
        mode=ctx.mode,
        view=ctx.view,
        focused_folder=folder or ctx.focused_folder,
        selected_files=safe_selected,
    )
    steps = []
    if verb == "delete":
        for idx, tgt in enumerate(safe_selected, start=1):
            st, _ = _parse_single_step(f"delete {tgt}", idx, home=home, ctx=ctx_with_sel, last_folder=None)
            steps.append(st)
    elif verb == "open":
        for idx, tgt in enumerate(safe_selected, start=1):
            st, _ = _parse_single_step(f"open {tgt}", idx, home=home, ctx=ctx_with_sel, last_folder=None)
            steps.append(st)
    elif verb == "move":
        st, _ = _parse_single_step(f"move these to {extra_arg}", 1, home=home, ctx=ctx_with_sel, last_folder=None)
        steps.append(st)
    elif verb == "rename":
        st, _ = _parse_single_step(f"rename these to {extra_arg}", 1, home=home, ctx=ctx_with_sel, last_folder=None)
        steps.append(st)

    bounded_steps = steps[:MAX_CHAIN_STEPS]
    approval_steps = [
        s.step_id for s in bounded_steps if s.params.get("requires_native_approval") or s.action in {"chain_delete_target", "chain_open_target"}
    ]
    plan = TaskChainPlan(
        chain_id=f"chain-pro-{len(turns)}",
        raw_text=f"{verb} {', '.join(Path(x).name for x in safe_selected)}",
        steps=bounded_steps,
        created_at=datetime.now().isoformat(timespec="seconds"),
        original_step_count=len(bounded_steps),
        requires_native_approval_steps=approval_steps,
    )
    return _build_plan_response(
        plan,
        base,
        home_dir,
        intent="dialogue_pronoun_plan",
        extra_data={"resolved_targets": safe_selected, "verb": verb},
    )


def resolve_dialogue_followup(
    text: str,
    *,
    base_dir: Path | str,
    home_dir: Path | str | None = None,
    context: AssistantContext | dict[str, Any] | None = None,
    reroute_fn: Callable[[str], dict[str, Any] | None] | None = None,
) -> dict[str, Any] | None:
    """Resolve a conversational follow-up against short-term dialogue state."""
    raw = (text or "").strip()
    if not raw:
        return None
    base = Path(base_dir)

    if _CLEAR_RE.match(raw):
        clear_dialogue_state(base)
        return {
            "reply": "Cleared our short-term conversation context. We're starting fresh.",
            "intent": "dialogue_clear",
            "tab": "",
            "data": {"read_only": True, "mutated": False, "cleared": True},
        }

    turns = load_dialogue_turns(base)

    if _WHAT_DID_YOU_DO_RE.match(raw):
        from sios.ui.quick_journal_api import journal_snapshot

        snap = journal_snapshot(base, limit=3)
        j_entries = snap.get("entries") or []
        if not turns and not j_entries:
            return {
                "reply": "I haven't done anything in this conversation yet.",
                "intent": "dialogue_summary",
                "tab": "rewind",
                "data": {"read_only": True, "mutated": False, "turns": []},
            }
        parts: list[str] = []
        if turns:
            last = turns[-1]
            tgt = f" ({', '.join(Path(t).name or t for t in last.targets[:3])})" if last.targets else ""
            parts.append(f"Last, you asked '{last.user_text}'{tgt}: {last.reply_summary}")
        if j_entries:
            latest_j = j_entries[0]
            parts.append(f"Most recent recorded change: {latest_j.get('description')}.")
        return {
            "reply": " ".join(parts),
            "intent": "dialogue_summary",
            "tab": "rewind",
            "data": {
                "read_only": True,
                "mutated": False,
                "last_turn": turns[-1].to_dict() if turns else None,
                "journal_count": len(j_entries),
            },
        }

    if _UNDO_FOLLOWUP_RE.match(raw):
        from sios.core.pending_confirm import set_pending_proposal
        from sios.ui.quick_journal_api import journal_snapshot

        snap = journal_snapshot(base, limit=5)
        entries = snap.get("entries") or []
        latest_undoable = next((e for e in entries if e.get("undoable") and not e.get("undone")), None)
        if latest_undoable is not None:
            eid = str(latest_undoable.get("id") or "")
            desc = str(latest_undoable.get("description") or "the last action")
            set_pending_proposal(
                base,
                action="maintenance_journal_undo",
                target_id=eid,
                summary=f"undo {desc}",
                meta={"entry_id": eid},
            )
            return {
                "reply": f"I can undo '{desc}'. Would you like me to go ahead? Say yes or no.",
                "intent": "dialogue_undo",
                "tab": "rewind",
                "data": {"read_only": True, "mutated": False, "proposed": True, "entry_id": eid},
            }
        from sios.core.maintenance_actions import execute_rewind_hub_undo_immediate, preview_rewind_action

        rw_reply, rw_data = execute_rewind_hub_undo_immediate(base)
        if rw_data.get("mutated"):
            return {
                "reply": rw_reply,
                "intent": "rewind_hub_undo_execute",
                "tab": "rewind",
                "data": rw_data,
            }
        reply, intent, data = preview_rewind_action(base, wants_restore=True)
        return {
            "reply": reply,
            "intent": intent or "dialogue_undo",
            "tab": "rewind",
            "data": data if isinstance(data, dict) else {"read_only": True, "mutated": False},
        }

    if is_plan_extension_text(raw):
        clause = _extract_extension_clause(raw)
        if clause:
            return _resolve_extend_plan(clause, turns, base, home_dir, context)

    if _REPEAT_RE.match(raw):
        prev = _last_actionable_turn(turns)
        if prev is None:
            return {
                "reply": "I don't have a recent action to repeat yet. What would you like me to do?",
                "intent": "dialogue_clarify",
                "tab": "",
                "data": {"read_only": True, "mutated": False, "clarification": True},
            }
        if prev.plan is not None:
            from sios.core.task_chain import TaskChainPlan

            plan = TaskChainPlan.from_dict(prev.plan)
            return _build_plan_response(plan, base, home_dir, intent="dialogue_repeat_plan")
        if reroute_fn is not None and prev.repeatable_text:
            res = reroute_fn(prev.repeatable_text)
            if res is not None:
                data = dict(res.get("data") or {})
                data["resolved_command"] = prev.repeatable_text
                res["data"] = data
                return res
        return {
            "reply": f"Could you confirm if you want me to repeat '{prev.user_text}'?",
            "intent": "dialogue_clarify",
            "tab": "",
            "data": {"read_only": True, "mutated": False, "clarification": True},
        }

    m_lead_conj = re.match(r"^(?:and|et|и)\s+(.+)$", raw, re.IGNORECASE)
    if m_lead_conj and reroute_fn is not None and turns:
        from sios.core.everyday_tasks import parse_everyday_task

        sub_clause = m_lead_conj.group(1).strip()
        if parse_everyday_task(sub_clause) is not None:
            res = reroute_fn(sub_clause)
            if res is not None:
                data = dict(res.get("data") or {})
                data["rewritten_from"] = raw
                data["rewritten_to"] = sub_clause
                data["resolved_command"] = sub_clause
                res["data"] = data
                return res

    m_same = _SAME_FOR_RE.match(raw)
    if m_same:
        new_target = m_same.group(1).strip().strip('"\'')
        if _is_path_secret(new_target):
            return {
                "reply": "That folder or path is protected and cannot be accessed.",
                "intent": "dialogue_blocked_secret",
                "tab": "privacy",
                "data": {"read_only": True, "mutated": False, "blocked": True},
            }
        prev = _last_actionable_turn(turns)
        if prev is None or not prev.repeatable_text:
            return {
                "reply": f"What action would you like me to run for {new_target}?",
                "intent": "dialogue_clarify",
                "tab": "",
                "data": {"read_only": True, "mutated": False, "clarification": True, "target": new_target},
            }
        rewritten = _substitute_target(prev.repeatable_text, prev, new_target)
        if reroute_fn is not None:
            res = reroute_fn(rewritten)
            if res is not None:
                data = dict(res.get("data") or {})
                data["rewritten_from"] = raw
                data["rewritten_to"] = rewritten
                data["resolved_command"] = rewritten
                res["data"] = data
                return res
        return {
            "reply": f"I'm not sure how to apply '{prev.repeatable_text}' to {new_target}. Could you phrase it in one short sentence?",
            "intent": "dialogue_clarify",
            "tab": "",
            "data": {"read_only": True, "mutated": False, "clarification": True},
        }

    m_open = _PRONOUN_OPEN_RE.match(raw)
    if m_open:
        pron = next((g for g in m_open.groups() if g), "it")
        return _resolve_pronoun_action("open", pron, "", turns, base, home_dir, context)

    m_del = _PRONOUN_DELETE_RE.match(raw)
    if m_del:
        pron = next((g for g in m_del.groups() if g), "it")
        return _resolve_pronoun_action("delete", pron, "", turns, base, home_dir, context)

    m_mv = _PRONOUN_MOVE_RE.match(raw)
    if m_mv:
        return _resolve_pronoun_action("move", m_mv.group(1), m_mv.group(2).strip(), turns, base, home_dir, context)

    m_ren = _PRONOUN_RENAME_RE.match(raw)
    if m_ren:
        return _resolve_pronoun_action("rename", m_ren.group(1), m_ren.group(2).strip(), turns, base, home_dir, context)

    if turns and _DEST_ANAPHORA_RE.search(raw) and not _SECRET_TOKEN_RE.search(raw):
        from sios.core.multilingual_fastpath import (
            has_unsafe_or_secret_tokens,
            try_multilingual_fastpath,
            try_parse_multilingual_chain,
        )

        if not has_unsafe_or_secret_tokens(raw):
            ctx_obj = sanitize_context(context) if context is not None else AssistantContext()
            _cands, folder = _collect_pronoun_candidates(turns, ctx_obj)
            if folder and not _is_path_secret(folder):
                ctx_with_folder = AssistantContext(
                    mode=ctx_obj.mode,
                    view=ctx_obj.view,
                    focused_folder=folder,
                    selected_files=list(ctx_obj.selected_files),
                )
                chain_plan = try_parse_multilingual_chain(raw, home_dir=home_dir, context=ctx_with_folder)
                if chain_plan is not None:
                    return _build_plan_response(
                        chain_plan,
                        base,
                        home_dir,
                        intent="dialogue_pronoun_plan",
                        extra_data={"resolved_folder": folder},
                    )
                fp = try_multilingual_fastpath(raw, base_dir=base, home_dir=home_dir, context=ctx_with_folder)
                if fp is not None and fp.get("plan_obj") is not None:
                    return _build_plan_response(
                        fp["plan_obj"],
                        base,
                        home_dir,
                        intent="dialogue_pronoun_plan",
                        extra_data={"resolved_folder": folder},
                    )

    if _AMBIGUOUS_BARE_RE.match(raw):
        prev = _last_actionable_turn(turns)
        hint = f" (for example, '{prev.user_text}')" if prev is not None else ""
        return {
            "reply": f"Could you clarify what you'd like me to do{hint}?",
            "intent": "dialogue_clarify",
            "tab": "",
            "data": {"read_only": True, "mutated": False, "clarification": True},
        }

    return None
