"""Local-only context awareness for the omnipresent SiOS assistant (Upgrade 90 / ADR 0166).

Captures a small, strictly local snapshot of the active Breath desktop view
(mode, view, focused folder, selected files) so deictic commands such as
"open this", "what's this file?", or "rename these to ProjectAlpha-1..."
resolve naturally against the user's current selection.

Security invariants:
- Every path is filtered through sios.security.guard.is_secret_path(); flagged
  paths are silently dropped and never exposed to routing, replies, or LLMs.
- Context is strictly local-only and never transmitted off-device.
- Mutating context actions (like batch rename) are non-mutating on Turn 1 and
  require a single-use expiring confirmation, recording an Action Journal entry
  for Undo.
"""

from __future__ import annotations

import os
import re
# shutil (and the bz2/lzma modules it pulls in) loads only when a rename moves files (ADR 0202).
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

# sios.security.guard is imported on the first secret-path check, not at
# module import, so a first chat reply that checks no path does not pay
# for the guard module (ADR 0202). The check itself is unchanged.
def is_secret_path(path):
    from sios.security.guard import is_secret_path as _guard_is_secret_path

    return _guard_is_secret_path(path)

VALID_MODES: frozenset[str] = frozenset({"talk", "hybrid", "manual"})
VALID_VIEWS: frozenset[str] = frozenset({"home", "hybrid", "manual", "files", "rewind", "working", "ready"})
MAX_SELECTED_FILES = 20
_TEXT_PREVIEW_EXTS: frozenset[str] = frozenset(
    {".txt", ".md", ".csv", ".json", ".yaml", ".yml", ".ini", ".cfg", ".log", ".py", ".sh", ".html", ".xml"}
)

_OPEN_THIS_RE = re.compile(
    r"^(?:please\s+)?(?:open|launch|run|show)\s+(?:this(?:\s+file)?|it|the\s+selected\s+file)[.!?]*$",
    re.IGNORECASE,
)
_INSPECT_THIS_RE = re.compile(
    r"^(?:"
    r"what(?:'s|\s+is)\s+this(?:\s+file)?"
    r"|what\s+are\s+(?:these(?:\s+files)?|the\s+selected\s+files|them)"
    r"|(?:please\s+)?(?:inspect|describe|explain)\s+(?:this(?:\s+file)?|these(?:\s+files)?|the\s+selected\s+files|them)"
    r"|(?:tell\s+me\s+about|info\s+(?:on|about))\s+(?:this(?:\s+file)?|these(?:\s+files)?|the\s+selected\s+files|them)"
    r")[.!?]*$",
    re.IGNORECASE,
)
_RENAME_THIS_RE = re.compile(
    r"^(?:please\s+)?rename\s+(?:these(?:\s+files)?|this(?:\s+file)?|selected(?:\s+files)?|them)\s+to\s+(.+?)[.!?]*$",
    re.IGNORECASE,
)
_MOVE_THIS_RE = re.compile(
    r"^(?:please\s+)?move\s+(?:these(?:\s+files)?|this(?:\s+file)?|the\s+selected(?:\s+files)?|selected(?:\s+files)?|them)\s+(?:to|into)\s+(.+?)[.!?]*$",
    re.IGNORECASE,
)

_MOVE_FOLDER_ALIASES: dict[str, str] = {
    "documents": "Documents",
    "docs": "Documents",
    "downloads": "Downloads",
    "desktop": "Desktop",
    "pictures": "Pictures",
    "photos": "Pictures",
    "music": "Music",
    "videos": "Videos",
}


@dataclass(frozen=True)
class AssistantContext:
    """Sanitized local desktop context passed into chat routing."""

    mode: str = "talk"
    view: str = "home"
    focused_folder: str | None = None
    selected_files: tuple[str, ...] = field(default_factory=tuple)
    suppressed_secret_count: int = 0
    local_only: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "view": self.view,
            "focused_folder": self.focused_folder,
            "selected_files": list(self.selected_files),
            "suppressed_secret_count": self.suppressed_secret_count,
            "local_only": True,
        }


def sanitize_context(raw: AssistantContext | dict[str, Any] | None) -> AssistantContext:
    """Normalize and strip any secret paths from an incoming context payload."""
    if raw is None:
        return AssistantContext()
    if isinstance(raw, AssistantContext):
        mode = raw.mode
        view = raw.view
        folder = raw.focused_folder
        files = list(raw.selected_files)
        prior_suppressed = int(raw.suppressed_secret_count)
    elif isinstance(raw, dict):
        mode = str(raw.get("mode") or "talk")
        view = str(raw.get("view") or "home")
        folder = raw.get("focused_folder")
        files = list(raw.get("selected_files") or [])
        prior_suppressed = int(raw.get("suppressed_secret_count") or 0)
    else:
        return AssistantContext()

    norm_mode = mode.strip().lower() if mode.strip().lower() in VALID_MODES else "talk"
    norm_view = view.strip().lower() if view.strip().lower() in VALID_VIEWS else "home"
    suppressed = max(0, prior_suppressed)

    safe_folder: str | None = None
    if folder:
        f_str = str(folder).strip()
        if f_str:
            blocked, _ = is_secret_path(f_str)
            if blocked:
                suppressed += 1
            else:
                safe_folder = str(Path(f_str).expanduser())

    safe_files: list[str] = []
    seen: set[str] = set()
    for item in files:
        if len(safe_files) >= MAX_SELECTED_FILES:
            break
        p_str = str(item or "").strip()
        if not p_str:
            continue
        blocked, _ = is_secret_path(p_str)
        if blocked:
            suppressed += 1
            continue
        norm_p = str(Path(p_str).expanduser())
        if norm_p not in seen:
            seen.add(norm_p)
            safe_files.append(norm_p)

    return AssistantContext(
        mode=norm_mode,
        view=norm_view,
        focused_folder=safe_folder,
        selected_files=tuple(safe_files),
        suppressed_secret_count=suppressed,
        local_only=True,
    )


def context_badge_text(ctx: AssistantContext) -> str:
    """Return a concise, safe UI badge describing current context (no secret paths)."""
    safe = sanitize_context(ctx)
    parts = [safe.mode.title()]
    if safe.view == "rewind":
        parts.append("Rewind")
    elif safe.focused_folder:
        parts.append(Path(safe.focused_folder).name or safe.focused_folder)
    elif safe.view == "files":
        parts.append("Files")
    if safe.selected_files:
        count = len(safe.selected_files)
        if count == 1:
            parts.append(Path(safe.selected_files[0]).name[:24])
        else:
            parts.append(f"{count} selected")
    return " · ".join(parts)


def _human_size(num_bytes: int) -> str:
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} GB"


def _clean_rename_stem(raw_target: str) -> tuple[str, int, str]:
    """Parse a target like 'ProjectAlpha-1...' or 'Report.pdf' into (prefix, start_num, forced_ext)."""
    cleaned = raw_target.strip().strip("'\"")
    cleaned = re.sub(r"(?:…|\.{2,})$", "", cleaned).strip()
    seq_match = re.match(r"^([A-Za-z0-9][A-Za-z0-9 _\-]*?)([-_ ]?)(\d+)$", cleaned)
    if seq_match:
        prefix = seq_match.group(1) + (seq_match.group(2) or "-")
        start_num = max(1, int(seq_match.group(3)))
        return prefix, start_num, ""
    p = Path(cleaned)
    ext = p.suffix if len(p.suffix) <= 10 and re.match(r"^\.[A-Za-z0-9]+$", p.suffix) else ""
    stem = p.stem if ext else cleaned
    stem = re.sub(r"[^A-Za-z0-9._\- ]+", "", stem).strip() or "File"
    return stem, 1, ext


def plan_context_rename(
    selected_files: tuple[str, ...] | list[str],
    target_spec: str,
) -> list[dict[str, str]]:
    """Build deterministic non-mutating rename pairs for selected files."""
    files = [Path(p) for p in selected_files if p]
    if not files:
        return []
    prefix, start_num, forced_ext = _clean_rename_stem(target_spec)
    pairs: list[dict[str, str]] = []
    used_targets: set[Path] = set()

    for idx, src in enumerate(files):
        blocked, _ = is_secret_path(src)
        if blocked or not src.exists():
            continue
        ext = forced_ext or src.suffix
        if len(files) == 1 and not re.search(r"[-_ ]$", prefix):
            candidate_name = f"{prefix}{ext}"
        else:
            sep = "" if prefix.endswith(("-", "_", " ")) else "-"
            candidate_name = f"{prefix}{sep}{start_num + idx}{ext}"
        dst = src.parent / candidate_name
        counter = 1
        while dst in used_targets or (dst.exists() and dst.resolve() != src.resolve()):
            base_stem = Path(candidate_name).stem
            dst = src.parent / f"{base_stem}-{counter}{ext}"
            counter += 1
        used_targets.add(dst)
        pairs.append({"from": str(src), "to": str(dst)})
    return pairs


def execute_context_rename(
    pairs: list[dict[str, str]],
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Execute a confirmed context rename safely with two-phase temp moves and Action Journal undo."""
    import shutil

    if not pairs:
        return {"ok": False, "reply": "There were no files to rename.", "renamed": 0}

    validated: list[tuple[Path, Path]] = []
    for item in pairs:
        src = Path(str(item.get("from") or ""))
        dst = Path(str(item.get("to") or ""))
        if not src.exists():
            return {"ok": False, "reply": f"Stopped: '{src.name}' no longer exists.", "renamed": 0}
        b_src, why_src = is_secret_path(src)
        b_dst, why_dst = is_secret_path(dst)
        if b_src or b_dst:
            return {"ok": False, "reply": f"Refused: {why_src or why_dst}.", "renamed": 0, "blocked": True}
        if src.parent.resolve() != dst.parent.resolve():
            return {"ok": False, "reply": "Refused: context rename only renames files inside their folder.", "renamed": 0}
        validated.append((src, dst))

    temps: list[tuple[Path, Path, Path]] = []
    try:
        for idx, (src, dst) in enumerate(validated):
            tmp = src.parent / f".sios-rename-tmp-{os.getpid()}-{idx}-{src.name}"
            shutil.move(str(src), str(tmp))
            temps.append((src, tmp, dst))
        moves: list[dict[str, str]] = []
        for src, tmp, dst in temps:
            shutil.move(str(tmp), str(dst))
            moves.append({"from": str(src), "to": str(dst)})
    except Exception as exc:
        for src, tmp, _dst in reversed(temps):
            if tmp.exists() and not src.exists():
                try:
                    shutil.move(str(tmp), str(src))
                except Exception:
                    pass
        return {"ok": False, "reply": f"Could not finish renaming: {exc}", "renamed": 0}

    entry_id = ""
    try:
        from sios import journal

        entry = journal.record(
            "context_rename",
            f"Renamed {len(moves)} file(s)",
            {"type": "move_back", "moves": moves, "message": f"Restored {len(moves)} original filename(s)."},
            request="context rename",
        )
        entry_id = str(entry.get("id") or "")
    except Exception:
        pass

    preview = ", ".join(Path(m["to"]).name for m in moves[:3])
    suffix = f" and {len(moves) - 3} more" if len(moves) > 3 else ""
    return {
        "ok": True,
        "reply": f"Renamed {len(moves)} file(s): {preview}{suffix}. Say 'undo' if you want the old names back.",
        "renamed": len(moves),
        "moves": moves,
        "undo_available": True,
        "journal_entry_id": entry_id,
    }


def _resolve_move_destination(
    destination: str,
    *,
    home: Path,
    focused_folder: str | None = None,
) -> Path | None:
    from sios.core.task_planner import _sanitize_project_name

    raw = (destination or "").strip().strip("'\"").rstrip(".!?")
    if not raw:
        return None
    low = raw.lower()
    if low in _MOVE_FOLDER_ALIASES:
        dst = home / _MOVE_FOLDER_ALIASES[low]
    elif low.startswith(("~/", "/")):
        dst = Path(raw).expanduser()
    else:
        parts = [p for p in raw.replace("\\", "/").split("/") if p]
        if parts and parts[0].lower() in _MOVE_FOLDER_ALIASES:
            dst = home / _MOVE_FOLDER_ALIASES[parts[0].lower()]
            for sub in parts[1:]:
                dst = dst / _sanitize_project_name(sub)
        elif focused_folder and Path(focused_folder).is_dir():
            dst = Path(focused_folder) / _sanitize_project_name(raw)
        else:
            dst = home / _sanitize_project_name(raw)
    try:
        dst.resolve().relative_to(home.resolve())
    except ValueError:
        return None
    blocked, _ = is_secret_path(dst)
    if blocked:
        return None
    return dst


def plan_context_move(
    selected_files: list[str] | tuple[str, ...],
    destination: str,
    *,
    home_dir: Path | str | None = None,
    focused_folder: str | None = None,
) -> tuple[Path | None, list[dict[str, str]]]:
    """Build a non-mutating move plan for selected files (secret paths dropped)."""
    from sios.core.task_planner import _unique_destination

    home = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    dst_dir = _resolve_move_destination(destination, home=home, focused_folder=focused_folder)
    if dst_dir is None:
        return None, []
    pairs: list[dict[str, str]] = []
    reserved: set[str] = set()
    for raw_p in selected_files:
        p = Path(raw_p)
        blocked, _ = is_secret_path(p)
        if blocked or not p.exists():
            continue
        target = _unique_destination(dst_dir, p.name)
        n = 2
        while str(target) in reserved:
            target = dst_dir / f"{p.stem}-{n}{p.suffix}"
            n += 1
        b_dst, _ = is_secret_path(target)
        if b_dst:
            continue
        reserved.add(str(target))
        pairs.append({"from": str(p), "to": str(target)})
    return dst_dir, pairs


def execute_context_move(
    pairs: list[dict[str, str]],
    *,
    base_dir: Path | str,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Execute a confirmed batch move and record an undoable Action Journal entry."""
    import shutil

    home = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    moves: list[dict[str, str]] = []
    created_dirs: list[str] = []
    try:
        for pair in pairs:
            src = Path(str(pair.get("from") or ""))
            dst = Path(str(pair.get("to") or ""))
            b1, w1 = is_secret_path(src)
            b2, w2 = is_secret_path(dst)
            if b1 or b2:
                return {"ok": False, "reply": f"Refused: {w1 or w2}.", "moved": len(moves)}
            try:
                dst.resolve().relative_to(home.resolve())
            except ValueError:
                return {"ok": False, "reply": "Refused: destination is outside your home directory.", "moved": len(moves)}
            if not src.exists():
                return {"ok": False, "reply": f"Stopped: '{src.name}' no longer exists.", "moved": len(moves)}
            if not dst.parent.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                created_dirs.append(str(dst.parent))
            shutil.move(str(src), str(dst))
            moves.append({"from": str(src), "to": str(dst)})
    except OSError as exc:
        for m in reversed(moves):
            if Path(m["to"]).exists() and not Path(m["from"]).exists():
                try:
                    shutil.move(m["to"], m["from"])
                except Exception:
                    pass
        return {"ok": False, "reply": f"Could not finish moving: {exc}", "moved": 0}

    entry_id = ""
    try:
        from sios import journal

        entry = journal.record(
            "context_move",
            f"Moved {len(moves)} file(s)",
            {
                "type": "move_back",
                "moves": moves,
                "created_dirs": created_dirs,
                "message": f"Moved {len(moves)} file(s) back to their original location.",
            },
            request="context move",
        )
        entry_id = str(entry.get("id") or "")
    except Exception:
        pass

    dest_name = Path(moves[0]["to"]).parent.name if moves else ""
    return {
        "ok": True,
        "reply": f"Moved {len(moves)} item(s) to {dest_name}. Say 'undo' to move them back.",
        "moved": len(moves),
        "moves": moves,
        "undo_available": True,
        "journal_entry_id": entry_id,
    }


def _inspect_selected_files(paths: tuple[str, ...]) -> dict[str, Any]:
    if len(paths) == 1:
        return _inspect_file(paths[0])
    summaries: list[str] = []
    total_bytes = 0
    for raw_p in paths[:8]:
        p = Path(raw_p)
        blocked, _ = is_secret_path(p)
        if blocked:
            continue
        if not p.exists():
            summaries.append(f"{p.name} (missing)")
            continue
        st = p.stat()
        if p.is_dir():
            summaries.append(f"{p.name} (folder)")
        else:
            total_bytes += st.st_size
            kind = f"{p.suffix.lstrip('.').upper()} file" if p.suffix else "file"
            summaries.append(f"{p.name} ({kind}, {_human_size(st.st_size)})")
    if not summaries:
        return {"ok": False, "reply": "None of the selected files could be inspected.", "intent": "context_inspect"}
    extra = f", and {len(paths) - 8} more" if len(paths) > 8 else ""
    reply = f"You have {len(paths)} selected items ({_human_size(total_bytes)} total): " + "; ".join(summaries) + extra + "."
    return {
        "ok": True,
        "reply": reply,
        "intent": "context_inspect",
        "data": {"paths": list(paths), "count": len(paths), "total_bytes": total_bytes, "read_only": True},
    }


def _inspect_file(path_str: str) -> dict[str, Any]:
    p = Path(path_str)
    blocked, why = is_secret_path(p)
    if blocked:
        return {"ok": False, "reply": f"Refused: {why}.", "intent": "context_inspect_blocked", "blocked": True}
    if not p.exists():
        return {"ok": False, "reply": f"I couldn't find '{p.name}' on disk anymore.", "intent": "context_inspect"}
    st = p.stat()
    kind = "folder" if p.is_dir() else (f"{p.suffix.lstrip('.').upper()} file" if p.suffix else "file")
    mtime = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
    if p.is_dir():
        try:
            count = sum(1 for c in p.iterdir() if not c.name.startswith("."))
        except OSError:
            count = 0
        reply = f"{p.name} is a folder with {count} item(s), last modified {mtime}."
        return {"ok": True, "reply": reply, "intent": "context_inspect", "data": {"path": str(p), "kind": kind}}

    size_str = _human_size(st.st_size)
    snippet = ""
    if p.suffix.lower() in _TEXT_PREVIEW_EXTS and st.st_size <= 256 * 1024:
        try:
            lines = [ln.strip() for ln in p.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            if lines:
                snippet = " Preview: " + " / ".join(lines[:2])[:140]
        except OSError:
            snippet = ""
    reply = f"{p.name} is a {kind} ({size_str}, modified {mtime}).{snippet}"
    return {
        "ok": True,
        "reply": reply,
        "intent": "context_inspect",
        "data": {"path": str(p), "kind": kind, "size_bytes": st.st_size, "read_only": True},
    }


def resolve_context_request(
    raw: str,
    context: AssistantContext | dict[str, Any] | None,
    *,
    base_dir: Path | str,
    home_dir: Path | str | None = None,
    confirm_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any] | None:
    """Resolve deictic file requests ('open this', 'what's this file?', 'rename these to ...').

    Returns None when the message is not a context-deictic request so normal routing runs unchanged.
    """
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    ctx = sanitize_context(context)

    if _OPEN_THIS_RE.match(cleaned):
        if not ctx.selected_files:
            if ctx.suppressed_secret_count > 0:
                return {
                    "ok": False,
                    "reply": "I can't open or expose sensitive files from selection.",
                    "intent": "context_open_blocked",
                    "tab": "files",
                    "data": {"read_only": True, "mutated": False, "blocked": True},
                }
            return {
                "ok": False,
                "reply": "No file is selected right now. Pick a file in Files first, then say 'open this'.",
                "intent": "context_open_empty",
                "tab": "files",
                "data": {"read_only": True, "mutated": False},
            }
        target = ctx.selected_files[0]
        blocked, why = is_secret_path(target)
        if blocked:
            return {
                "ok": False,
                "reply": f"Refused: {why}.",
                "intent": "context_open_blocked",
                "tab": "files",
                "data": {"read_only": True, "mutated": False, "blocked": True},
            }
        from sios.opener.resolve import open_anything

        res = open_anything(target, confirm=confirm_fn)
        return {
            "ok": bool(res.ok),
            "reply": str(res.reply or (f"Opened {Path(target).name}." if res.ok else f"Could not open {Path(target).name}.")),
            "intent": "context_open",
            "tab": "files",
            "data": {"path": target, "ok": bool(res.ok)},
        }

    if _INSPECT_THIS_RE.match(cleaned):
        if not ctx.selected_files:
            if ctx.suppressed_secret_count > 0:
                return {
                    "ok": False,
                    "reply": "I can't inspect or expose sensitive files from selection.",
                    "intent": "context_inspect_blocked",
                    "tab": "files",
                    "data": {"read_only": True, "mutated": False, "blocked": True},
                }
            return {
                "ok": False,
                "reply": "No file is selected right now. Select a file in Files and ask again.",
                "intent": "context_inspect_empty",
                "tab": "files",
                "data": {"read_only": True, "mutated": False},
            }
        out = _inspect_selected_files(ctx.selected_files)
        out.setdefault("tab", "files")
        out.setdefault("data", {"read_only": True, "mutated": False})
        return out

    m_ren = _RENAME_THIS_RE.match(cleaned)
    if m_ren:
        if not ctx.selected_files:
            if ctx.suppressed_secret_count > 0:
                return {
                    "ok": False,
                    "reply": "I can't rename or access sensitive files from selection.",
                    "intent": "context_rename_blocked",
                    "tab": "files",
                    "data": {"read_only": True, "mutated": False, "blocked": True},
                }
            return {
                "ok": False,
                "reply": "No files are selected right now. Select one or more files in Files first.",
                "intent": "context_rename_empty",
                "tab": "files",
                "data": {"read_only": True, "mutated": False},
            }
        pairs = plan_context_rename(ctx.selected_files, m_ren.group(1))
        if not pairs:
            return {
                "ok": False,
                "reply": "None of the selected files are available to rename.",
                "intent": "context_rename_empty",
                "tab": "files",
                "data": {"read_only": True, "mutated": False},
            }
        from sios.core.pending_confirm import set_pending_proposal

        lines = [f"{i}. {Path(p['from']).name} -> {Path(p['to']).name}" for i, p in enumerate(pairs, start=1)]
        set_pending_proposal(
            base_dir,
            action="context_rename_execute",
            target_id=f"rename-{len(pairs)}",
            summary=f"rename {len(pairs)} selected file(s)",
            meta={"pairs": pairs},
        )
        reply = (
            f"Here's the rename preview ({len(pairs)} file(s), nothing changed yet):\n"
            + "\n".join(lines[:8])
            + ("\n…" if len(lines) > 8 else "")
            + "\n\nSay 'yes' to rename them, or 'no' to cancel."
        )
        return {
            "ok": True,
            "reply": reply,
            "intent": "context_rename_preview",
            "tab": "files",
            "data": {"read_only": True, "mutated": False, "pairs": pairs, "pending_proposal": True},
        }

    m_mv = _MOVE_THIS_RE.match(cleaned)
    if m_mv:
        if not ctx.selected_files:
            if ctx.suppressed_secret_count > 0:
                return {
                    "ok": False,
                    "reply": "I can't move or access sensitive files from selection.",
                    "intent": "context_move_blocked",
                    "tab": "files",
                    "data": {"read_only": True, "mutated": False, "blocked": True},
                }
            return {
                "ok": False,
                "reply": "No files are selected right now. Select one or more files in Files first.",
                "intent": "context_move_empty",
                "tab": "files",
                "data": {"read_only": True, "mutated": False},
            }
        dest_tok = m_mv.group(1).strip()
        dst_dir, pairs = plan_context_move(
            ctx.selected_files,
            dest_tok,
            home_dir=home_dir,
            focused_folder=ctx.focused_folder,
        )
        if dst_dir is None:
            return {
                "ok": False,
                "reply": "Refused: destination must be a safe folder inside your home directory.",
                "intent": "context_move_blocked",
                "tab": "files",
                "data": {"read_only": True, "mutated": False, "blocked": True},
            }
        if not pairs:
            return {
                "ok": False,
                "reply": "None of the selected files are available to move.",
                "intent": "context_move_empty",
                "tab": "files",
                "data": {"read_only": True, "mutated": False},
            }
        from sios.core.pending_confirm import set_pending_proposal

        lines = [f"{i}. {Path(p['from']).name} -> {dst_dir.name}/{Path(p['to']).name}" for i, p in enumerate(pairs, start=1)]
        set_pending_proposal(
            base_dir,
            action="context_move_execute",
            target_id=f"move-{len(pairs)}",
            summary=f"move {len(pairs)} selected file(s) to {dst_dir.name}",
            meta={
                "pairs": pairs,
                "home_dir": str(home_dir) if home_dir is not None else "",
            },
        )
        reply = (
            f"Here's the move preview ({len(pairs)} item(s) to {dst_dir.name}, nothing changed yet):\n"
            + "\n".join(lines[:8])
            + ("\n…" if len(lines) > 8 else "")
            + "\n\nSay 'yes' to move them, or 'no' to cancel."
        )
        return {
            "ok": True,
            "reply": reply,
            "intent": "context_move_preview",
            "tab": "files",
            "data": {"read_only": True, "mutated": False, "pairs": pairs, "pending_proposal": True},
        }

    return None
