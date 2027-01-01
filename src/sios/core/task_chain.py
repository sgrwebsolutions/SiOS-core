"""Multi-step natural-language task chaining (Upgrade 90 / ADR 0166).

Splits multi-action sentences ("make a folder ProjectAlpha in Documents, move my
PDFs from Downloads there and remind me at 6pm") into ordered, bounded steps
(cap: MAX_CHAIN_STEPS = 8) while never hijacking single commands or splitting
"and" inside file/folder titles ("Bread and Butter.pdf", "Rock and Roll").

Safety & execution invariants:
- Turn 1 is strictly non-mutating: shows the numbered plain-English plan and
  queues one single-use expiring pending_confirm ("yes" runs all / "no" cancels).
- Every path is checked against sios.security.guard.is_secret_path() at both
  plan time and execution time.
- Destructive steps and app/executable-launching steps always require fail-closed
  out-of-band native approval (NativeApprovalVerifier / NativeConfirmBridge).
- Steps execute sequentially, stop on first failure with an honest report, and
  record a single undoable Action Journal entry for all undoable steps.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from sios.core.assistant_context import AssistantContext, plan_context_rename, sanitize_context
from sios.core.task_planner import PlanStep, _sanitize_project_name, _unique_destination
# sios.security.guard loads on the first secret-path check instead of at import (ADR 0202).
def is_secret_path(path):
    from sios.security.guard import is_secret_path as _guard_is_secret_path

    return _guard_is_secret_path(path)

MAX_CHAIN_STEPS = 8
DEFAULT_AI_SPLIT_TIMEOUT_S = 2.5

KNOWN_CHAIN_ACTIONS: frozenset[str] = frozenset(
    {
        "chain_create_folder",
        "chain_move_files",
        "chain_rename_files",
        "chain_reminder",
        "chain_delete_target",
        "chain_open_target",
        "chain_router_step",
    }
)

_ACTION_VERBS: tuple[str, ...] = (
    "make",
    "create",
    "mkdir",
    "move",
    "copy",
    "rename",
    "delete",
    "remove",
    "erase",
    "open",
    "launch",
    "run",
    "play",
    "remind",
    "set",
    "turn",
    "switch",
    "mute",
    "unmute",
    "pause",
    "resume",
    "organize",
    "organise",
    "sort",
    "tidy",
    "clean",
    "check",
    "find",
    "show",
    "lock",
    "sleep",
    "start",
    "stop",
    "backup",
    "undo",
    "enable",
    "disable",
    "toggle",
    "close",
)

_LEAD_IN_RE = re.compile(r"^(?:please|also|then|next|finally|now)\s+", re.IGNORECASE)
_ACTION_HEAD_RE = re.compile(r"^(?:" + "|".join(_ACTION_VERBS) + r")\b", re.IGNORECASE)

_FOLDER_ALIASES: dict[str, str] = {
    "documents": "Documents",
    "docs": "Documents",
    "downloads": "Downloads",
    "desktop": "Desktop",
    "pictures": "Pictures",
    "photos": "Pictures",
    "images": "Pictures",
    "music": "Music",
    "videos": "Videos",
    "téléchargements": "Downloads",
    "telechargements": "Downloads",
    "bureau": "Desktop",
    "le bureau": "Desktop",
    "musique": "Music",
    "vidéos": "Videos",
    "документы": "Documents",
    "документах": "Documents",
    "документов": "Documents",
    "загрузки": "Downloads",
    "загрузках": "Downloads",
    "загрузок": "Downloads",
    "рабочий стол": "Desktop",
    "рабочем столе": "Desktop",
    "рабочего стола": "Desktop",
    "изображения": "Pictures",
    "изображениях": "Pictures",
    "изображений": "Pictures",
    "картинки": "Pictures",
    "картинках": "Pictures",
    "музыка": "Music",
    "видео": "Videos",
}

_EXT_GROUPS: dict[str, tuple[str, ...]] = {
    "pdf": (".pdf",),
    "pdfs": (".pdf",),
    "jpg": (".jpg", ".jpeg"),
    "jpgs": (".jpg", ".jpeg"),
    "jpeg": (".jpg", ".jpeg"),
    "jpegs": (".jpg", ".jpeg"),
    "png": (".png",),
    "pngs": (".png",),
    "webp": (".webp",),
    "gif": (".gif",),
    "heic": (".heic",),
    "zip": (".zip",),
    "zips": (".zip",),
    "txt": (".txt",),
    "csv": (".csv",),
    "md": (".md",),
    "doc": (".doc", ".docx"),
    "docx": (".docx",),
    "image": (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"),
    "images": (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"),
    "photo": (".png", ".jpg", ".jpeg", ".webp", ".heic"),
    "photos": (".png", ".jpg", ".jpeg", ".webp", ".heic"),
    "picture": (".png", ".jpg", ".jpeg", ".webp", ".heic"),
    "pictures": (".png", ".jpg", ".jpeg", ".webp", ".heic"),
    "video": (".mp4", ".mkv", ".mov", ".avi", ".webm"),
    "videos": (".mp4", ".mkv", ".mov", ".avi", ".webm"),
    "audio": (".mp3", ".wav", ".flac", ".ogg", ".m4a"),
    "document": (".pdf", ".doc", ".docx", ".txt", ".md", ".odt", ".rtf"),
    "documents": (".pdf", ".doc", ".docx", ".txt", ".md", ".odt", ".rtf"),
    "archive": (".zip", ".tar", ".gz", ".7z", ".rar"),
    "archives": (".zip", ".tar", ".gz", ".7z", ".rar"),
    "text": (".txt", ".md"),
    "txt": (".txt",),
}

_SINGLE_COMMAND_GUARD_RE = re.compile(
    r"^(?:"
    r"pick\s+up\s+where\s+i\s+left\s+off"
    r"|what\s+did\s+ants\s+send"
    r"|what(?:'s|\s+is)\s+this"
    r"|turn\s+(?:on|off)\s+(?:wi-?fi|bluetooth|dark\s+mode|night\s+light|quiet\s+mode)"
    r"|pause\s+(?:the\s+)?timer"
    r"|resume\s+(?:the\s+)?timer"
    r")[.!?]*$",
    re.IGNORECASE,
)


def _strip_lead_in(clause: str) -> str:
    cur = (clause or "").strip().strip(",;").strip()
    while True:
        nxt = _LEAD_IN_RE.sub("", cur, count=1).strip()
        if nxt == cur:
            break
        cur = nxt
    return cur


def _looks_like_action_clause(clause: str) -> bool:
    core = _strip_lead_in(clause)
    if not core or len(core.split()) < 2:
        if core.lower() in ("mute", "unmute", "undo", "lock", "sleep"):
            return True
        return False
    return bool(_ACTION_HEAD_RE.match(core))


def _split_on_separator(clauses: list[str], pattern: re.Pattern[str]) -> list[str]:
    out: list[str] = []
    for clause in clauses:
        parts = [p.strip() for p in pattern.split(clause) if p and p.strip()]
        if len(parts) >= 2 and all(_looks_like_action_clause(p) for p in parts):
            out.extend(parts)
        else:
            out.append(clause)
    return out


_UNSURE_CONNECTOR_RE = re.compile(
    r"\b(?:and|then|after|afterwards|also|plus|before|once)\b|[,;]",
    re.IGNORECASE,
)

_AI_SPLIT_SYSTEM_PROMPT = (
    "Split the user's request into 2 to 8 short, ordered action clauses ONLY if it clearly "
    "asks for multiple distinct actions. Reply with strict JSON only: "
    '{"steps": [{"action": "<one of: chain_create_folder, chain_move_files, chain_rename_files, '
    'chain_reminder, chain_delete_target, chain_open_target, chain_router_step>", "clause": "<short action>"}]}. '
    'If it is a single request or unclear, reply with {"steps": []}.'
)


def _is_deterministic_unsure(raw: str) -> bool:
    """Return True when deterministic splitting found 1 clause but phrasing looks potentially compound."""
    if not raw or _SINGLE_COMMAND_GUARD_RE.match(raw):
        return False
    return len(raw.split()) >= 7 and bool(_UNSURE_CONNECTOR_RE.search(raw))


def _is_local_ai_backend(backend: Any) -> bool:
    """Return True only for a real local model backend (never MockLLM, refusal, or remote API)."""
    if backend is None:
        return False
    name = str(getattr(backend, "name", "") or "").strip().lower()
    if name in {"mock", "local_only_refusal", "openai", "remote", ""}:
        return False
    if bool(getattr(backend, "is_local", False)):
        return True
    return name in {"ollama", "local", "llama.cpp", "llamacpp"}


def _parse_ai_split_payload(raw_text: str) -> list[Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("steps"), list):
        return list(parsed["steps"])
    if isinstance(parsed, list):
        return list(parsed)
    return None


def _validate_ai_split_output(
    proposed: Any,
    *,
    home: Path | None = None,
    ctx: AssistantContext | None = None,
) -> list[str] | None:
    """Validate AI-proposed split clauses against KNOWN_CHAIN_ACTIONS.

    Returns a list of 2..MAX_CHAIN_STEPS validated clauses, or None if ANY item
    is malformed, contains an unknown action, or fails clause validation.
    """
    if isinstance(proposed, str):
        proposed = _parse_ai_split_payload(proposed)
    if not isinstance(proposed, list) or len(proposed) < 2:
        return None

    check_home = home if home is not None else Path.home()
    check_ctx = ctx if ctx is not None else AssistantContext()
    last_folder: Path | None = Path(check_ctx.focused_folder) if check_ctx.focused_folder else None
    valid: list[str] = []

    for idx, item in enumerate(proposed[:MAX_CHAIN_STEPS], start=1):
        explicit_action: str | None = None
        if isinstance(item, str):
            clause = _strip_lead_in(item)
        elif isinstance(item, dict):
            raw_act = item.get("action")
            if raw_act is not None:
                explicit_action = str(raw_act).strip()
                if explicit_action not in KNOWN_CHAIN_ACTIONS:
                    return None
            raw_clause = item.get("clause")
            if not isinstance(raw_clause, str):
                return None
            clause = _strip_lead_in(raw_clause)
        else:
            return None

        if not clause or len(clause) > 200 or not _looks_like_action_clause(clause):
            return None
        step, last_folder = _parse_single_step(
            clause,
            idx,
            home=check_home,
            ctx=check_ctx,
            last_folder=last_folder,
        )
        if step.action not in KNOWN_CHAIN_ACTIONS:
            return None
        if explicit_action is not None and explicit_action != step.action and step.action != "chain_router_step":
            return None
        valid.append(clause)

    return valid if len(valid) >= 2 else None


def _run_with_timeout(fn: Callable[[], Any], timeout_s: float) -> tuple[bool, Any]:
    """Run *fn* on a daemon thread and return (completed_in_time, result)."""
    box: dict[str, Any] = {"done": False, "value": None}

    def _target() -> None:
        try:
            box["value"] = fn()
        except Exception:
            box["value"] = None
        finally:
            box["done"] = True

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    t.join(max(0.05, float(timeout_s)))
    if not box["done"]:
        return False, None
    return True, box["value"]


def _invoke_local_ai_splitter(
    raw: str,
    *,
    llm_splitter: Callable[[str], Any] | None = None,
    ai_backend_factory: Callable[[], Any] | None = None,
    timeout_s: float = DEFAULT_AI_SPLIT_TIMEOUT_S,
) -> Any:
    """Invoke either an injected splitter/backend stub or an available local model behind a timeout."""
    if llm_splitter is not None:
        ok, res = _run_with_timeout(lambda: llm_splitter(raw), timeout_s)
        return res if ok else None

    if os.environ.get("SIOS_CHAIN_AI_FALLBACK", "1").strip().lower() in {"0", "false", "no", "off"}:
        return None

    def _call_backend() -> Any:
        if ai_backend_factory is not None:
            backend = ai_backend_factory()
        else:
            from sios.llm import select_backend

            backend = select_backend()
        if not _is_local_ai_backend(backend):
            return None
        resp = backend.complete(
            [
                {"role": "system", "content": _AI_SPLIT_SYSTEM_PROMPT},
                {"role": "user", "content": raw},
            ],
            [],
        )
        return str(getattr(resp, "text", "") or "")

    ok, res = _run_with_timeout(_call_backend, timeout_s)
    return res if ok else None


def split_chain_clauses(
    text: str,
    *,
    llm_splitter: Callable[[str], Any] | None = None,
    ai_backend_factory: Callable[[], Any] | None = None,
    enable_ai_fallback: bool = True,
    ai_timeout_s: float = DEFAULT_AI_SPLIT_TIMEOUT_S,
    home_dir: Path | str | None = None,
    context: AssistantContext | dict[str, Any] | None = None,
) -> list[str]:
    """Deterministically split a multi-action sentence into ordered action clauses.

    Returns a list of length 1 when the input is a single command (never hijacks
    single commands or splits 'and' inside names/titles). Only falls back to a
    bounded local-AI split when deterministic parsing is unsure and a local model
    is available, validating every step against KNOWN_CHAIN_ACTIONS.
    """
    raw = re.sub(r"\s+", " ", (text or "").strip())
    if not raw:
        return []
    if _SINGLE_COMMAND_GUARD_RE.match(raw):
        return [raw]

    clauses = [raw]
    for sep in (
        re.compile(r"\s*;\s*then\s+", re.IGNORECASE),
        re.compile(r"\s*,\s*then\s+", re.IGNORECASE),
        re.compile(r"\s+and\s+then\s+", re.IGNORECASE),
        re.compile(r"\s*;\s+"),
        re.compile(r"\s*,\s*and\s+", re.IGNORECASE),
        re.compile(r"\s*,\s+"),
        re.compile(r"\s+then\s+", re.IGNORECASE),
        re.compile(r"\s+and\s+", re.IGNORECASE),
    ):
        clauses = _split_on_separator(clauses, sep)

    cleaned = [_strip_lead_in(c) for c in clauses if _strip_lead_in(c)]
    if len(cleaned) >= 2:
        return cleaned

    if enable_ai_fallback and _is_deterministic_unsure(raw):
        proposed = _invoke_local_ai_splitter(
            raw,
            llm_splitter=llm_splitter,
            ai_backend_factory=ai_backend_factory,
            timeout_s=ai_timeout_s,
        )
        home = Path(home_dir).expanduser() if home_dir is not None else Path.home()
        ctx = sanitize_context(context)
        validated = _validate_ai_split_output(proposed, home=home, ctx=ctx)
        if validated is not None:
            return validated

    return [raw]


def is_multi_step_chain(
    text: str,
    *,
    llm_splitter: Callable[[str], Any] | None = None,
    ai_backend_factory: Callable[[], Any] | None = None,
    enable_ai_fallback: bool = True,
    ai_timeout_s: float = DEFAULT_AI_SPLIT_TIMEOUT_S,
) -> bool:
    """Return True only when *text* cleanly parses into 2+ independent action steps."""
    return (
        len(
            split_chain_clauses(
                text,
                llm_splitter=llm_splitter,
                ai_backend_factory=ai_backend_factory,
                enable_ai_fallback=enable_ai_fallback,
                ai_timeout_s=ai_timeout_s,
            )
        )
        >= 2
    )


@dataclass
class TaskChainPlan:
    """Non-mutating preview of a multi-step command chain."""

    chain_id: str
    raw_text: str
    steps: list[PlanStep]
    created_at: str
    truncated: bool = False
    original_step_count: int = 0
    requires_native_approval_steps: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "chain_id": self.chain_id,
            "raw_text": self.raw_text,
            "steps": [s.to_dict() for s in self.steps],
            "created_at": self.created_at,
            "truncated": self.truncated,
            "original_step_count": self.original_step_count,
            "requires_native_approval_steps": list(self.requires_native_approval_steps),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TaskChainPlan":
        import secrets

        return cls(
            chain_id=str(raw.get("chain_id") or f"chain-{secrets.token_hex(4)}"),
            raw_text=str(raw.get("raw_text") or ""),
            steps=[PlanStep.from_dict(s) for s in (raw.get("steps") or []) if isinstance(s, dict)],
            created_at=str(raw.get("created_at") or datetime.now().isoformat(timespec="seconds")),
            truncated=bool(raw.get("truncated", False)),
            original_step_count=int(raw.get("original_step_count") or len(raw.get("steps") or [])),
            requires_native_approval_steps=list(raw.get("requires_native_approval_steps") or []),
        )


def _resolve_folder_token(token: str, home: Path, last_folder: Path | None) -> Path | None:
    cleaned = (token or "").strip().strip("'\"").rstrip(".!?")
    low = cleaned.lower()
    if low in (
        "there", "into it", "in there", "to there", "here",
        "that folder", "into that folder", "to that folder",
        "dedans", "là-dedans", "la-dedans", "ce dossier", "dans ce dossier", "vers ce dossier",
        "туда", "в эту папку", "эту папку", "в этот каталог", "этот каталог",
    ):
        return last_folder
    if low in _FOLDER_ALIASES:
        return home / _FOLDER_ALIASES[low]
    if low.startswith(("~/", "/")):
        return Path(cleaned).expanduser()
    parts = [p for p in cleaned.replace("\\", "/").split("/") if p]
    if parts and parts[0].lower() in _FOLDER_ALIASES:
        base = home / _FOLDER_ALIASES[parts[0].lower()]
        for sub in parts[1:]:
            base = base / _sanitize_project_name(sub)
        return base
    return home / _sanitize_project_name(cleaned)


def _is_under_home(path: Path, home: Path) -> bool:
    try:
        path.resolve().relative_to(home.resolve())
        return True
    except ValueError:
        return False


def _parse_single_step(
    clause: str,
    idx: int,
    *,
    home: Path,
    ctx: AssistantContext,
    last_folder: Path | None,
) -> tuple[PlanStep, Path | None]:
    step_id = f"step-{idx}"
    raw = clause.strip().rstrip(".!?")
    low = raw.lower()

    m_mk = re.match(
        r"^(?:make|create|mkdir)\s+(?:a\s+)?(?:new\s+)?(?:folder|directory)\s+(?:called\s+|named\s+)?([\w.\- ]+?)(?:\s+(?:in|inside|under|on)\s+(.+))?$",
        raw,
        re.IGNORECASE,
    )
    if m_mk:
        folder_name = _sanitize_project_name(m_mk.group(1))
        parent_tok = (m_mk.group(2) or "").strip()
        if parent_tok:
            parent_dir = _resolve_folder_token(parent_tok, home, last_folder) or (home / "Documents")
        elif ctx.focused_folder:
            parent_dir = Path(ctx.focused_folder)
        else:
            parent_dir = home / "Documents"
        target_dir = parent_dir / folder_name
        blocked, why = is_secret_path(target_dir)
        if blocked or not _is_under_home(target_dir, home):
            reason = why if blocked else "folders can only be created inside your home directory"
            return (
                PlanStep(
                    step_id=step_id,
                    title=f"Blocked: create folder {folder_name}",
                    description=f"Refused ({reason}).",
                    action="blocked_path",
                    mutating=False,
                    reversible=False,
                    target=str(target_dir),
                    params={"reason": reason, "raw": raw},
                ),
                last_folder,
            )
        parent_label = parent_dir.name or str(parent_dir)
        return (
            PlanStep(
                step_id=step_id,
                title=f"Create folder {folder_name} in {parent_label}",
                description=f"Create {target_dir}",
                action="chain_create_folder",
                mutating=True,
                reversible=True,
                target=str(target_dir),
                params={"path": str(target_dir), "raw": raw},
            ),
            target_dir,
        )

    m_mv = re.match(
        r"^move\s+(?:my\s+|all\s+)?(.+?)(?:\s+(?:from|out\s+of)\s+([\w._~/\\\- ]+?))?\s+(?:(?:(?:over\s+)?to|into)\s+(.+)|there|in\s+there|into\s+it)$",
        raw,
        re.IGNORECASE,
    )
    if m_mv:
        what_tok = (m_mv.group(1) or "files").strip()
        src_tok = (m_mv.group(2) or "").strip()
        dst_tok = (m_mv.group(3) or "there").strip()
        src_dir = (
            _resolve_folder_token(src_tok, home, last_folder)
            if src_tok
            else (Path(ctx.focused_folder) if ctx.focused_folder else (home / "Downloads"))
        )
        dst_dir = _resolve_folder_token(dst_tok, home, last_folder)
        if dst_dir is None:
            dst_dir = last_folder or (home / "Documents")
        b_src, w_src = is_secret_path(src_dir) if src_dir else (False, "")
        b_dst, w_dst = is_secret_path(dst_dir)
        if b_src or b_dst or (src_dir and not _is_under_home(src_dir, home)) or not _is_under_home(dst_dir, home):
            reason = w_src or w_dst or "moves are restricted to your home folder"
            return (
                PlanStep(
                    step_id=step_id,
                    title="Blocked: move files",
                    description=f"Refused ({reason}).",
                    action="blocked_path",
                    mutating=False,
                    reversible=False,
                    target=str(dst_dir),
                    params={"reason": reason, "raw": raw},
                ),
                last_folder,
            )
        what_low = what_tok.lower().strip()
        exts: list[str] = []
        use_selected = what_low in ("these", "these files", "this", "this file", "them", "selected", "selected files")
        if not use_selected:
            if what_low in _EXT_GROUPS:
                exts = list(_EXT_GROUPS[what_low])
            elif what_low.startswith("*."):
                exts = ["." + what_low[2:].lower()]
            elif what_low.startswith("."):
                exts = [what_low.lower()]
            elif what_low.endswith(" files"):
                key = what_low[:-6].strip()
                if key in _EXT_GROUPS:
                    exts = list(_EXT_GROUPS[key])
        src_label = "selected files" if use_selected else (src_dir.name if src_dir else "Downloads")
        dst_label = f"{dst_dir.parent.name}/{dst_dir.name}" if dst_dir.parent != home else dst_dir.name
        return (
            PlanStep(
                step_id=step_id,
                title=f"Move {what_tok} from {src_label} to {dst_label}",
                description=f"Move matching files into {dst_dir}",
                action="chain_move_files",
                mutating=True,
                reversible=True,
                target=str(dst_dir),
                params={
                    "src_dir": str(src_dir) if src_dir else "",
                    "dst_dir": str(dst_dir),
                    "exts": exts,
                    "what": what_tok,
                    "selected_files": list(ctx.selected_files) if use_selected else [],
                    "raw": raw,
                },
            ),
            dst_dir,
        )

    m_ren = re.match(
        r"^rename\s+(?:these(?:\s+files)?|this(?:\s+file)?|selected(?:\s+files)?|them)\s+to\s+(.+)$",
        raw,
        re.IGNORECASE,
    )
    if m_ren:
        pairs = plan_context_rename(ctx.selected_files, m_ren.group(1))
        return (
            PlanStep(
                step_id=step_id,
                title=f"Rename {len(pairs)} selected file(s) to {m_ren.group(1).strip()}",
                description=f"Rename {len(pairs)} file(s) in place",
                action="chain_rename_files",
                mutating=True,
                reversible=True,
                target=m_ren.group(1).strip(),
                params={"pairs": pairs, "raw": raw},
            ),
            last_folder,
        )

    if re.match(r"^(?:remind\s+me|set\s+(?:a\s+)?(?:reminder|timer))\b", low):
        return (
            PlanStep(
                step_id=step_id,
                title=raw[0].upper() + raw[1:],
                description="Save a local reminder/timer",
                action="chain_reminder",
                mutating=True,
                reversible=True,
                target=raw,
                params={"raw": raw},
            ),
            last_folder,
        )

    m_del = re.match(r"^(?:delete|remove|erase)\s+(.+)$", raw, re.IGNORECASE)
    if m_del:
        target_tok = m_del.group(1).strip()
        return (
            PlanStep(
                step_id=step_id,
                title=f"Delete {target_tok} (requires native approval)",
                description="Destructive step — will ask for native approval before running",
                action="chain_delete_target",
                mutating=True,
                reversible=False,
                target=target_tok,
                params={"target": target_tok, "requires_native_approval": True, "raw": raw},
            ),
            last_folder,
        )

    m_open = re.match(r"^(?:open|launch|run|play)\s+(.+)$", raw, re.IGNORECASE)
    if m_open:
        target_tok = m_open.group(1).strip()
        if target_tok.lower() in ("this", "this file", "it") and ctx.selected_files:
            target_tok = ctx.selected_files[0]
        return (
            PlanStep(
                step_id=step_id,
                title=f"Open {Path(target_tok).name if '/' in target_tok else target_tok} (requires native approval)",
                description="App/file launch — will verify with native approval",
                action="chain_open_target",
                mutating=True,
                reversible=False,
                target=target_tok,
                params={"target": target_tok, "requires_native_approval": True, "raw": raw},
            ),
            last_folder,
        )

    return (
        PlanStep(
            step_id=step_id,
            title=raw[0].upper() + raw[1:],
            description=f"Run '{raw}' via SiOS",
            action="chain_router_step",
            mutating=True,
            reversible=False,
            target=raw,
            params={"raw": raw},
        ),
        last_folder,
    )


def build_chain_plan(
    text: str,
    *,
    home_dir: Path | str | None = None,
    context: AssistantContext | dict[str, Any] | None = None,
    llm_splitter: Callable[[str], Any] | None = None,
    ai_backend_factory: Callable[[], Any] | None = None,
    enable_ai_fallback: bool = True,
    ai_timeout_s: float = DEFAULT_AI_SPLIT_TIMEOUT_S,
) -> TaskChainPlan | None:
    """Build a strictly non-mutating TaskChainPlan if *text* has 2+ action steps."""
    clauses = split_chain_clauses(
        text,
        llm_splitter=llm_splitter,
        ai_backend_factory=ai_backend_factory,
        enable_ai_fallback=enable_ai_fallback,
        ai_timeout_s=ai_timeout_s,
        home_dir=home_dir,
        context=context,
    )
    if len(clauses) < 2:
        return None
    home = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    ctx = sanitize_context(context)
    truncated = len(clauses) > MAX_CHAIN_STEPS
    capped = clauses[:MAX_CHAIN_STEPS]

    steps: list[PlanStep] = []
    last_folder: Path | None = Path(ctx.focused_folder) if ctx.focused_folder else None
    approval_ids: list[str] = []
    for idx, clause in enumerate(capped, start=1):
        step, last_folder = _parse_single_step(clause, idx, home=home, ctx=ctx, last_folder=last_folder)
        if step.params.get("requires_native_approval"):
            approval_ids.append(step.step_id)
        steps.append(step)

    import secrets

    return TaskChainPlan(
        chain_id=f"chain-{secrets.token_hex(5)}",
        raw_text=(text or "").strip(),
        steps=steps,
        created_at=datetime.now().isoformat(timespec="seconds"),
        truncated=truncated,
        original_step_count=len(clauses),
        requires_native_approval_steps=approval_ids,
    )


def format_chain_plan_reply(plan: TaskChainPlan) -> str:
    """Render a plain-English numbered plan for Turn 1 confirmation."""
    lines = [f"Here's my plan ({len(plan.steps)} steps, nothing changed yet):"]
    for idx, step in enumerate(plan.steps, start=1):
        lines.append(f"{idx}. {step.title}")
    if plan.truncated:
        lines.append(f"(Capped at {MAX_CHAIN_STEPS} steps out of {plan.original_step_count} requested.)")
    if plan.requires_native_approval_steps:
        lines.append("Steps marked for native approval will still ask you directly before running.")
    lines.append(f"Say 'yes' to run all {len(plan.steps)} steps, or 'no' to cancel.")
    return "\n".join(lines)


def _verify_native_gate(
    *,
    action: str,
    target: str,
    summary: str,
    confirm_fn: Callable[[str], bool] | None = None,
    approval_verifier: Any = None,
) -> bool:
    """Fail-closed out-of-band native approval gate for risky chain steps."""
    if approval_verifier is not None:
        try:
            decision = approval_verifier.verify(action=action, target=target, summary=summary)
            return bool(getattr(decision, "approved", False))
        except Exception:
            return False
    if confirm_fn is not None:
        bridge = getattr(confirm_fn, "__self__", None)
        try:
            if bridge is not None and callable(getattr(bridge, "_verify_high_risk", None)):
                return bool(bridge._verify_high_risk(f"{action}: {target}\n{summary}"))
            return bool(confirm_fn(f"Native approval required: {summary} ({target})"))
        except Exception:
            return False
    try:
        from sios.ui.approval_dialog import NativeApprovalVerifier

        verifier = NativeApprovalVerifier(allow_tty_fallback=False)
        decision = verifier.verify(action=action, target=target, summary=summary)
        return bool(getattr(decision, "approved", False))
    except Exception:
        return False


def _run_create_folder(step: PlanStep, home: Path, undo_data: dict[str, Any]) -> tuple[bool, str]:
    target = Path(str(step.params.get("path") or step.target))
    blocked, why = is_secret_path(target)
    if blocked or not _is_under_home(target, home):
        return False, f"Refused: {why or 'outside home directory'}."
    existed = target.exists()
    target.mkdir(parents=True, exist_ok=True)
    if not existed:
        undo_data["created_dirs"].append(str(target))
    return True, (f"Folder {target.name} already existed." if existed else f"Created folder {target.name}.")


def _run_move_files(step: PlanStep, home: Path, undo_data: dict[str, Any]) -> tuple[bool, str]:
    dst_dir = Path(str(step.params.get("dst_dir") or step.target))
    b_dst, w_dst = is_secret_path(dst_dir)
    if b_dst or not _is_under_home(dst_dir, home):
        return False, f"Refused: {w_dst or 'destination outside home directory'}."
    dst_dir.mkdir(parents=True, exist_ok=True)

    selected = [Path(p) for p in (step.params.get("selected_files") or []) if p]
    candidates: list[Path] = []
    if selected:
        candidates = [p for p in selected if p.is_file()]
    else:
        src_dir = Path(str(step.params.get("src_dir") or (home / "Downloads")))
        b_src, w_src = is_secret_path(src_dir)
        if b_src or not _is_under_home(src_dir, home):
            return False, f"Refused: {w_src or 'source outside home directory'}."
        if not src_dir.is_dir():
            return False, f"Source folder '{src_dir.name}' does not exist."
        exts = {e.lower() for e in (step.params.get("exts") or [])}
        for child in sorted(src_dir.iterdir()):
            if not child.is_file() or child.name.startswith("."):
                continue
            if is_secret_path(child)[0]:
                continue
            if exts and child.suffix.lower() not in exts:
                continue
            candidates.append(child)

    moved = 0
    for src in candidates:
        if is_secret_path(src)[0]:
            continue
        dest = _unique_destination(dst_dir, src.name)
        shutil.move(str(src), str(dest))
        undo_data["moves"].append({"from": str(src), "to": str(dest)})
        moved += 1
    if moved == 0:
        return True, f"No matching files found to move into {dst_dir.name}."
    return True, f"Moved {moved} file(s) into {dst_dir.name}."


def _run_rename_files(step: PlanStep, undo_data: dict[str, Any]) -> tuple[bool, str]:
    pairs = list(step.params.get("pairs") or [])
    if not pairs:
        return False, "No selected files were available to rename."
    from sios.core.assistant_context import execute_context_rename

    res = execute_context_rename(pairs)
    if not res.get("ok"):
        return False, str(res.get("reply") or "Rename failed.")
    for mv in res.get("moves") or []:
        undo_data["moves"].append(mv)
    return True, str(res.get("reply") or f"Renamed {len(pairs)} file(s).")


def _run_reminder(step: PlanStep, base: Path, undo_data: dict[str, Any]) -> tuple[bool, str]:
    from sios.core.timers_reminders import create_reminder, create_timer, parse_timer_or_reminder_request

    raw = str(step.params.get("raw") or step.target).strip()
    parsed = parse_timer_or_reminder_request(raw)
    if parsed is None and re.match(r"^(?:remind\s+me|set\s+a\s+reminder)\s+(?:at|in)\s+.+$", raw, re.IGNORECASE):
        parsed = parse_timer_or_reminder_request(f"{raw} to check in")
    if parsed is None:
        return False, f"Couldn't understand the reminder time in '{raw}'."
    act = str(parsed.get("action") or "")
    if act == "timer_create":
        created = create_timer(
            int(parsed.get("duration_seconds") or 60),
            label=str(parsed.get("label") or "Timer"),
            base_dir=base,
        )
    elif act == "reminder_create":
        created = create_reminder(
            str(parsed.get("text") or raw),
            float(parsed.get("fire_at") or 0.0),
            base_dir=base,
        )
    else:
        return False, f"Couldn't create a reminder from '{raw}'."
    if not created.get("ok"):
        return False, str(created.get("message") or "Could not save reminder.")
    item = created.get("item") if isinstance(created.get("item"), dict) else {}
    rid = str(item.get("id") or "")
    if rid:
        undo_data["reminder_ids"].append(rid)
    return True, str(created.get("message") or f"Saved reminder: {raw}.")


def _run_delete_target(
    step: PlanStep,
    home: Path,
    undo_data: dict[str, Any],
    *,
    confirm_fn: Callable[[str], bool] | None,
    approval_verifier: Any,
) -> tuple[bool, str]:
    target_tok = str(step.params.get("target") or step.target).strip()
    approved = _verify_native_gate(
        action="chain_delete_target",
        target=target_tok,
        summary=f"Delete '{target_tok}'",
        confirm_fn=confirm_fn,
        approval_verifier=approval_verifier,
    )
    if not approved:
        return False, f"Denied: native approval is required to delete '{target_tok}'."
    p = Path(target_tok).expanduser()
    if not p.is_absolute():
        p = home / target_tok
    blocked, why = is_secret_path(p)
    if blocked or not _is_under_home(p, home):
        return False, f"Refused: {why or 'cannot delete outside home directory'}."
    if not p.exists():
        return False, f"'{p.name}' does not exist."
    from sios import journal

    trashed = journal.move_to_trash(p, journal.new_id())
    undo_data["trash_items"].append({"trash": str(trashed), "original": str(p)})
    return True, f"Moved '{p.name}' to SiOS trash."


def _run_open_target(
    step: PlanStep,
    *,
    confirm_fn: Callable[[str], bool] | None,
    approval_verifier: Any,
) -> tuple[bool, str]:
    target_tok = str(step.params.get("target") or step.target).strip()
    blocked, why = is_secret_path(target_tok)
    if blocked:
        return False, f"Refused: {why}."
    approved = _verify_native_gate(
        action="chain_open_target",
        target=target_tok,
        summary=f"Open or launch '{target_tok}'",
        confirm_fn=confirm_fn,
        approval_verifier=approval_verifier,
    )
    if not approved:
        return False, f"Denied: native approval is required to open '{target_tok}'."
    from sios.opener.resolve import open_anything

    res = open_anything(target_tok, confirm=confirm_fn)
    if not res.ok:
        return False, str(res.reply or f"Could not open '{target_tok}'.")
    return True, str(res.reply or f"Opened '{target_tok}'.")


def _run_router_step(
    step: PlanStep,
    base: Path,
    *,
    confirm_fn: Callable[[str], bool] | None,
) -> tuple[bool, str]:
    from sios.core.chat_router import route_chat_message

    raw = str(step.params.get("raw") or step.target)
    routed = route_chat_message(raw, base_dir=base, confirm_fn=confirm_fn)
    if not routed.handled:
        return False, f"Couldn't run '{raw}' automatically."
    return True, str(routed.reply or f"Completed '{raw}'.")


def execute_task_chain(
    plan: TaskChainPlan | dict[str, Any],
    *,
    base_dir: Path | str,
    home_dir: Path | str | None = None,
    confirm_fn: Callable[[str], bool] | None = None,
    approval_verifier: Any = None,
    on_progress: Callable[[int, int, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Execute a confirmed TaskChainPlan sequentially, stopping on first failure."""
    chain = plan if isinstance(plan, TaskChainPlan) else TaskChainPlan.from_dict(plan)
    base = Path(base_dir)
    home = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    total = len(chain.steps)
    undo_data: dict[str, Any] = {
        "type": "task_chain",
        "base_dir": str(base),
        "created_dirs": [],
        "moves": [],
        "reminder_ids": [],
        "trash_items": [],
    }

    completed = 0
    failed_step: PlanStep | None = None
    for idx, step in enumerate(chain.steps, start=1):
        step.status = "running"
        if on_progress is not None:
            try:
                on_progress(idx, total, step.to_dict())
            except Exception:
                pass

        ok = False
        detail = ""
        try:
            if step.action == "blocked_path":
                ok = False
                detail = str(step.params.get("reason") or "Blocked by security policy.")
            elif step.action == "chain_create_folder":
                ok, detail = _run_create_folder(step, home, undo_data)
            elif step.action == "chain_move_files":
                ok, detail = _run_move_files(step, home, undo_data)
            elif step.action == "chain_rename_files":
                ok, detail = _run_rename_files(step, undo_data)
            elif step.action == "chain_reminder":
                ok, detail = _run_reminder(step, base, undo_data)
            elif step.action == "chain_delete_target":
                ok, detail = _run_delete_target(
                    step, home, undo_data, confirm_fn=confirm_fn, approval_verifier=approval_verifier
                )
            elif step.action == "chain_open_target":
                ok, detail = _run_open_target(step, confirm_fn=confirm_fn, approval_verifier=approval_verifier)
            elif step.action == "chain_router_step":
                ok, detail = _run_router_step(step, base, confirm_fn=confirm_fn)
            else:
                ok, detail = False, f"Unknown step action '{step.action}'."
        except Exception as exc:
            ok, detail = False, f"Step failed: {exc}"

        step.detail = detail
        if ok:
            step.status = "done"
            completed += 1
            if on_progress is not None:
                try:
                    on_progress(idx, total, step.to_dict())
                except Exception:
                    pass
        else:
            step.status = "failed"
            failed_step = step
            if on_progress is not None:
                try:
                    on_progress(idx, total, step.to_dict())
                except Exception:
                    pass
            for rem in chain.steps[idx:]:
                rem.status = "skipped"
                rem.detail = "Skipped because an earlier step stopped."
            break

    has_undo = bool(
        undo_data["moves"]
        or undo_data["created_dirs"]
        or undo_data["reminder_ids"]
        or undo_data["trash_items"]
    )
    journal_entry_id = ""
    if has_undo:
        try:
            from sios import journal
            from sios.ui.quick_journal_api import _scoped_sios_home

            undo_data["message"] = f"Undid {completed} completed step(s) from the task chain."
            with _scoped_sios_home(base):
                entry = journal.record(
                    "task_chain",
                    f"Task chain ({completed}/{total} steps): {chain.raw_text[:80]}",
                    undo_data,
                    request=chain.raw_text[:120],
                )
            journal_entry_id = str(entry.get("id") or "")
        except Exception:
            has_undo = False

    lines: list[str] = []
    if failed_step is None:
        lines.append(f"All {total} steps finished:")
    else:
        lines.append(f"Stopped at step {completed + 1} of {total}: {failed_step.detail}")
    for idx, step in enumerate(chain.steps, start=1):
        icon = "✓" if step.status == "done" else ("✗" if step.status == "failed" else "–")
        lines.append(f"{icon} {idx}. {step.title}" + (f" — {step.detail}" if step.detail else ""))
    if has_undo:
        lines.append("Say 'undo' or click Undo to reverse the completed steps.")

    return {
        "ok": failed_step is None,
        "intent": "task_chain_executed",
        "tab": "files",
        "reply": "\n".join(lines),
        "data": {
            "chain_id": chain.chain_id,
            "completed": completed,
            "total": total,
            "failed_step": failed_step.step_id if failed_step else None,
            "steps": [s.to_dict() for s in chain.steps],
            "undo_available": has_undo,
            "journal_entry_id": journal_entry_id,
        },
    }
