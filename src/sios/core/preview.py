"""Preview Before Doing: read-only dry-run diff and explicit confirmation gate (ADR 0075)."""

from __future__ import annotations

import difflib
import os
import shutil
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from sios.security.broker import PermissionBroker

OpKind = Literal["create", "modify", "delete", "move"]
ConfirmCallback = Callable[[str], bool]


@dataclass(frozen=True)
class PlannedFileOp:
    """Single planned filesystem mutation to preview before execution."""

    op: OpKind
    path: str
    new_content: str | None = None
    destination: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class FileDiffEntry:
    """Dry-run diff details for one planned file change."""

    op: str
    path: str
    destination: str | None
    exists_before: bool
    bytes_before: int
    bytes_after: int
    byte_delta: int
    unified_diff: str
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ActionPreview:
    """Read-only dry-run summary of a multi-file or risky action."""

    preview_id: str
    title: str
    entries: list[FileDiffEntry] = field(default_factory=list)
    files_to_create: list[str] = field(default_factory=list)
    files_to_modify: list[str] = field(default_factory=list)
    files_to_delete: list[str] = field(default_factory=list)
    files_to_move: list[str] = field(default_factory=list)
    total_byte_delta: int = 0
    risk_level: str = "low"
    rewind_ready: bool = False
    requires_confirmation: bool = True
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "preview_id": self.preview_id,
            "title": self.title,
            "entries": [e.to_dict() for e in self.entries],
            "files_to_create": list(self.files_to_create),
            "files_to_modify": list(self.files_to_modify),
            "files_to_delete": list(self.files_to_delete),
            "files_to_move": list(self.files_to_move),
            "total_byte_delta": self.total_byte_delta,
            "risk_level": self.risk_level,
            "rewind_ready": self.rewind_ready,
            "requires_confirmation": self.requires_confirmation,
            "summary": self.summary,
        }

    def format_text(self) -> str:
        """Render a plain-language dry-run diff for user confirmation."""
        lines = [
            f"Preview: {self.title} (risk={self.risk_level}, rewind={'ready' if self.rewind_ready else 'unavailable'})",
            self.summary,
        ]
        for e in self.entries:
            sign = "+" if e.byte_delta >= 0 else ""
            dest_part = f" -> {e.destination}" if e.destination else ""
            lines.append(f"  [{e.op.upper()}] {e.path}{dest_part} ({sign}{e.byte_delta} B)")
            if e.unified_diff:
                for dl in e.unified_diff.splitlines()[:24]:
                    lines.append(f"    {dl}")
        return "\n".join(lines)


@dataclass(frozen=True)
class ApplyPreviewResult:
    """Outcome of applying (or declining) a previewed action."""

    ok: bool
    confirmed: bool
    applied_count: int
    rewind_snapshot_id: str | None
    message: str
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _check_rewind_ready(rewind_base_dir: Path | None = None) -> bool:
    """Check Rewind availability strictly read-only (never creates directories on disk)."""
    try:
        import sios.rewind.engine  # noqa: F401
        import sios.rewind.store  # noqa: F401

        if rewind_base_dir is not None:
            return Path(rewind_base_dir).exists() and os.access(Path(rewind_base_dir), os.W_OK)
        home = Path(os.environ.get("SIOS_HOME") or (Path.home() / ".sios"))
        probe = home if home.exists() else home.parent
        return probe.exists() and os.access(probe, os.W_OK)
    except (ImportError, OSError, RuntimeError, ValueError):
        return False


def _unified_diff(path: str, old_text: str, new_text: str, max_lines: int = 80) -> str:
    diff_lines = list(
        difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"a/{Path(path).name}",
            tofile=f"b/{Path(path).name}",
            n=2,
        )
    )
    if len(diff_lines) > max_lines:
        diff_lines = diff_lines[:max_lines] + ["... (diff truncated)\n"]
    return "".join(diff_lines)


def build_file_preview(
    ops: list[PlannedFileOp],
    *,
    title: str = "Planned file changes",
    rewind_base_dir: Path | None = None,
) -> ActionPreview:
    """Compute a purely read-only dry-run diff for planned filesystem changes.

    This function NEVER mutates disk.
    """
    entries: list[FileDiffEntry] = []
    to_create: list[str] = []
    to_modify: list[str] = []
    to_delete: list[str] = []
    to_move: list[str] = []
    total_delta = 0

    for item in ops:
        p = Path(item.path)
        exists = p.exists()
        old_bytes = b""
        if exists and p.is_file():
            try:
                old_bytes = p.read_bytes()
            except OSError:
                old_bytes = b""
        old_text = old_bytes.decode("utf-8", errors="replace")

        if item.op == "create":
            new_text = item.new_content or ""
            new_bytes = new_text.encode("utf-8")
            delta = len(new_bytes) - len(old_bytes)
            diff_str = _unified_diff(item.path, old_text if exists else "", new_text)
            (to_modify if exists else to_create).append(item.path)
            entries.append(
                FileDiffEntry(
                    op="modify" if exists else "create",
                    path=item.path,
                    destination=None,
                    exists_before=exists,
                    bytes_before=len(old_bytes),
                    bytes_after=len(new_bytes),
                    byte_delta=delta,
                    unified_diff=diff_str,
                    reason=item.reason,
                )
            )
            total_delta += delta
        elif item.op == "modify":
            new_text = item.new_content or ""
            new_bytes = new_text.encode("utf-8")
            delta = len(new_bytes) - len(old_bytes)
            diff_str = _unified_diff(item.path, old_text, new_text)
            (to_modify if exists else to_create).append(item.path)
            entries.append(
                FileDiffEntry(
                    op="modify" if exists else "create",
                    path=item.path,
                    destination=None,
                    exists_before=exists,
                    bytes_before=len(old_bytes),
                    bytes_after=len(new_bytes),
                    byte_delta=delta,
                    unified_diff=diff_str,
                    reason=item.reason,
                )
            )
            total_delta += delta
        elif item.op == "delete":
            delta = -len(old_bytes)
            diff_str = _unified_diff(item.path, old_text, "") if exists else ""
            to_delete.append(item.path)
            entries.append(
                FileDiffEntry(
                    op="delete",
                    path=item.path,
                    destination=None,
                    exists_before=exists,
                    bytes_before=len(old_bytes),
                    bytes_after=0,
                    byte_delta=delta,
                    unified_diff=diff_str,
                    reason=item.reason,
                )
            )
            total_delta += delta
        elif item.op == "move":
            to_move.append(item.path)
            entries.append(
                FileDiffEntry(
                    op="move",
                    path=item.path,
                    destination=item.destination,
                    exists_before=exists,
                    bytes_before=len(old_bytes),
                    bytes_after=len(old_bytes),
                    byte_delta=0,
                    unified_diff="",
                    reason=item.reason,
                )
            )

    if to_delete or len(entries) >= 3:
        risk = "high"
    elif to_modify or to_move:
        risk = "medium"
    else:
        risk = "low"

    rewind_ready = _check_rewind_ready(rewind_base_dir)
    summary = (
        f"{len(to_create)} create, {len(to_modify)} modify, "
        f"{len(to_delete)} delete, {len(to_move)} move "
        f"(net {total_delta:+d} bytes)."
    )
    return ActionPreview(
        preview_id=f"prev-{uuid.uuid4().hex[:10]}",
        title=title,
        entries=entries,
        files_to_create=to_create,
        files_to_modify=to_modify,
        files_to_delete=to_delete,
        files_to_move=to_move,
        total_byte_delta=total_delta,
        risk_level=risk,
        rewind_ready=rewind_ready,
        requires_confirmation=bool(entries),
        summary=summary,
    )


def apply_preview(
    preview: ActionPreview,
    ops: list[PlannedFileOp],
    *,
    broker: PermissionBroker | None = None,
    confirm: ConfirmCallback | None = None,
    create_rewind_point: bool = True,
    rewind_base_dir: Path | None = None,
) -> ApplyPreviewResult:
    """Apply a previewed plan ONLY after explicit fail-closed confirmation."""
    if not ops:
        return ApplyPreviewResult(True, True, 0, None, "Nothing to apply.")

    prompt_text = preview.format_text()
    confirmed = False
    if broker is not None:
        decision = broker.authorize(
            "apply_preview",
            "confirm",
            {"title": preview.title, "preview_id": preview.preview_id, "file_count": len(ops)},
            prompt_text,
        )
        confirmed = decision.allowed
    elif confirm is not None:
        try:
            confirmed = bool(confirm(prompt_text))
        except Exception:  # Crash boundary: fail closed if user confirm callback raises
            confirmed = False

    if not confirmed:
        return ApplyPreviewResult(
            ok=False,
            confirmed=False,
            applied_count=0,
            rewind_snapshot_id=None,
            message="Preview cancelled: explicit confirmation was not granted.",
        )

    snap_id: str | None = None
    if create_rewind_point:
        try:
            from sios.rewind.engine import RewindEngine
            from sios.rewind.store import RewindStore

            store = RewindStore(store_dir=Path(rewind_base_dir) / "rewind") if rewind_base_dir is not None else RewindStore()
            eng = RewindEngine(store=store)
            meta = eng.snapshot(trigger="pre_action", label=f"Before preview: {preview.title[:60]}")
            snap_id = meta.id
        except (ImportError, OSError, RuntimeError, ValueError):
            snap_id = None

    applied = 0
    errors: list[str] = []
    for item in ops:
        p = Path(item.path)
        try:
            if item.op in ("create", "modify"):
                p.parent.mkdir(parents=True, exist_ok=True)
                tmp = p.with_name(f".{p.name}.sios-tmp-{uuid.uuid4().hex[:6]}")
                tmp.write_text(item.new_content or "", encoding="utf-8")
                os.replace(tmp, p)
                applied += 1
            elif item.op == "delete":
                if p.is_file() or p.is_symlink():
                    p.unlink()
                    applied += 1
            elif item.op == "move":
                if not item.destination:
                    errors.append(f"Missing destination for move of {item.path}")
                    continue
                dst = Path(item.destination)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(p), str(dst))
                applied += 1
        except OSError as exc:
            errors.append(f"{item.op} {item.path}: {exc}")

    ok = not errors
    msg = (
        f"Applied {applied} planned change(s)."
        if ok
        else f"Applied {applied} change(s) with {len(errors)} error(s)."
    )
    return ApplyPreviewResult(
        ok=ok,
        confirmed=True,
        applied_count=applied,
        rewind_snapshot_id=snap_id,
        message=msg,
        errors=errors,
    )
