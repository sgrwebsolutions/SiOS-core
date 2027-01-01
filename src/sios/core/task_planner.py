"""Plain-English multi-step task planner with dry-run previews and one-click undo (ADR 0100).

Turns everyday natural-language requests into structured, jargon-free TaskPlans
that preview every step before touching disk, strictly enforce Audit 4 file
allowlists (Documents, Downloads, Pictures, Music, Videos, Desktop) and
secret-path guards, provide friendly "Open Anything" recovery without cryptic
errors, and record atomic checkpoints in SIOS_HOME/plans_history.json for
one-click undo.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from sios.core.atomic import write_atomic_json
from sios.paths import sios_home
# sios.security.guard loads on first use instead of at import, so importing the
# planner for chain splitting on a first chat reply stays cheap (ADR 0202).

def _token_hex(nbytes: int) -> str:
    import secrets

    return secrets.token_hex(nbytes)


def _guard():
    from sios.security import guard

    return guard


def is_secret_path(path):
    return _guard().is_secret_path(path)


def check_user_file_access(*args, **kwargs):
    return _guard().check_user_file_access(*args, **kwargs)


def has_hidden_component(*args, **kwargs):
    return _guard().has_hidden_component(*args, **kwargs)

HISTORY_FILENAME = "plans_history.json"
MAX_HISTORY_ENTRIES = 50
LARGE_FILE_DEFAULT_MB = 10

_CATEGORY_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "Documents": (".pdf", ".doc", ".docx", ".odt", ".rtf", ".txt", ".md", ".csv", ".xls", ".xlsx", ".ppt", ".pptx"),
    "Images": (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".heic", ".ico"),
    "Videos": (".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"),
    "Audio": (".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac"),
    "Archives": (".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar"),
    "Installers": (".exe", ".msi", ".dmg", ".pkg", ".deb", ".rpm", ".appimage"),
}

_SENSITIVE_TOKEN_RE = re.compile(
    r"(?:~/?|/(?:home|root|etc)/[^\s\"']*|\b)"
    r"(\.ssh|\.gnupg|\.aws|\.kube|\.docker|\.config|\.local|\.env(?:\.[^\s\"']*)?|"
    r"\.git-credentials|\.netrc|\.bash_history|\.zsh_history|etc/shadow|etc/passwd)(?:/[^\s\"']*)?",
    re.IGNORECASE,
)

_EXPLICIT_PATH_RE = re.compile(r"(?:~/[^\s\"']+|/[A-Za-z0-9._/\-]+)")

_ALLOWED_LOWER_MAP: dict[str, str] | None = None


def _allowed_lower_map() -> dict[str, str]:
    global _ALLOWED_LOWER_MAP
    if _ALLOWED_LOWER_MAP is None:
        _ALLOWED_LOWER_MAP = {name.lower(): name for name in _guard().ALLOWED_USER_HOME_DIRS}
    return _ALLOWED_LOWER_MAP


@dataclass
class PlanStep:
    step_id: str
    title: str
    description: str
    action: str
    mutating: bool
    reversible: bool
    target: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    status: str = "pending"
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "title": self.title,
            "description": self.description,
            "action": self.action,
            "mutating": self.mutating,
            "reversible": self.reversible,
            "target": self.target,
            "params": dict(self.params),
            "status": self.status,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "PlanStep":
        return cls(
            step_id=str(raw.get("step_id", "step-1")),
            title=str(raw.get("title", "")),
            description=str(raw.get("description", "")),
            action=str(raw.get("action", "note")),
            mutating=bool(raw.get("mutating", False)),
            reversible=bool(raw.get("reversible", False)),
            target=str(raw.get("target", "")),
            params=dict(raw.get("params") or {}),
            status=str(raw.get("status", "pending")),
            detail=str(raw.get("detail", "")),
        )


@dataclass
class TaskPlan:
    plan_id: str
    goal: str
    summary: str
    steps: list[PlanStep]
    requires_confirmation: bool
    reversible: bool
    created_at: str
    category: str = "general"
    status: str = "preview"
    undo_available: bool = False
    result_summary: str = ""
    undo_checkpoint: dict[str, Any] = field(default_factory=dict)

    def to_dict(self, *, include_checkpoint: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "plan_id": self.plan_id,
            "goal": self.goal,
            "summary": self.summary,
            "steps": [s.to_dict() for s in self.steps],
            "requires_confirmation": self.requires_confirmation,
            "reversible": self.reversible,
            "created_at": self.created_at,
            "category": self.category,
            "status": self.status,
            "undo_available": self.undo_available,
            "result_summary": self.result_summary,
        }
        if include_checkpoint:
            out["undo_checkpoint"] = dict(self.undo_checkpoint)
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TaskPlan":
        steps = [PlanStep.from_dict(s) for s in (raw.get("steps") or []) if isinstance(s, dict)]
        return cls(
            plan_id=str(raw.get("plan_id", "")),
            goal=str(raw.get("goal", "")),
            summary=str(raw.get("summary", "")),
            steps=steps,
            requires_confirmation=bool(raw.get("requires_confirmation", False)),
            reversible=bool(raw.get("reversible", False)),
            created_at=str(raw.get("created_at", "")),
            category=str(raw.get("category", "general")),
            status=str(raw.get("status", "preview")),
            undo_available=bool(raw.get("undo_available", False)),
            result_summary=str(raw.get("result_summary", "")),
            undo_checkpoint=dict(raw.get("undo_checkpoint") or {}),
        )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _base_dir(base_dir: Path | str | None = None) -> Path:
    return Path(base_dir) if base_dir is not None else sios_home()


def _home_dir(home_dir: Path | str | None = None) -> Path:
    if home_dir is not None:
        return Path(home_dir).resolve()
    env_home = os.environ.get("HOME")
    return Path(env_home).resolve() if env_home else Path.home().resolve()


def _history_path(base_dir: Path | str | None = None) -> Path:
    return _base_dir(base_dir) / HISTORY_FILENAME


def _load_history(base_dir: Path | str | None = None) -> list[dict[str, Any]]:
    path = _history_path(base_dir)
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    plans = raw.get("plans") if isinstance(raw, dict) else None
    if not isinstance(plans, list):
        return []
    return [item for item in plans if isinstance(item, dict) and item.get("plan_id")]


def _save_history(plans: list[dict[str, Any]], base_dir: Path | str | None = None) -> None:
    trimmed = plans[-MAX_HISTORY_ENTRIES:]
    write_atomic_json(_history_path(base_dir), {"version": 1, "plans": trimmed})


def _upsert_plan(plan: TaskPlan, base_dir: Path | str | None = None) -> None:
    plans = _load_history(base_dir)
    entry = plan.to_dict(include_checkpoint=True)
    updated = False
    for idx, item in enumerate(plans):
        if item.get("plan_id") == plan.plan_id:
            plans[idx] = entry
            updated = True
            break
    if not updated:
        plans.append(entry)
    _save_history(plans, base_dir)


def get_plan(plan_id: str, *, base_dir: Path | str | None = None) -> TaskPlan | None:
    wanted = (plan_id or "").strip()
    if not wanted:
        return None
    for item in reversed(_load_history(base_dir)):
        if item.get("plan_id") == wanted:
            return TaskPlan.from_dict(item)
    return None


def list_recent_plans(*, limit: int = 10, base_dir: Path | str | None = None) -> list[dict[str, Any]]:
    cap = max(1, min(int(limit), MAX_HISTORY_ENTRIES))
    plans = _load_history(base_dir)
    recent = list(reversed(plans))[:cap]
    out: list[dict[str, Any]] = []
    for item in recent:
        clean = dict(item)
        clean.pop("undo_checkpoint", None)
        out.append(clean)
    return out


def _human_size(num_bytes: int) -> str:
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{size:.1f} GB"


def _classify_extension(suffix: str) -> str:
    low = (suffix or "").lower()
    for category, exts in _CATEGORY_EXTENSIONS.items():
        if low in exts:
            return category
    return "Other"


def _extract_blocked_path_reason(request: str, home: Path) -> tuple[str, str] | None:
    """Detect explicit sensitive, hidden, or outside-allowlist paths in a request."""
    candidates: list[Path] = []
    for match in _SENSITIVE_TOKEN_RE.finditer(request):
        token = match.group(0).strip(".,;:'\"()")
        if token.startswith("~"):
            candidates.append(home / token[1:].lstrip("/"))
        elif token.startswith("/"):
            candidates.append(Path(token))
        else:
            candidates.append(home / token.lstrip("/"))

    for match in _EXPLICIT_PATH_RE.finditer(request):
        token = match.group(0).strip(".,;:'\"()")
        if token.startswith("~"):
            candidates.append(home / token[1:].lstrip("/"))
        else:
            candidates.append(Path(token))

    for cand in candidates:
        blocked, why = is_secret_path(cand)
        if blocked:
            return (
                str(cand),
                f"Blocked for your safety: SiOS will never read, move, or organize private security or credential files ({why}).",
            )
        allowed, needs_confirm, reason = check_user_file_access(
            cand,
            operation="move",
            confirmed=False,
            home_dir=home,
        )
        if not allowed:
            if has_hidden_component(cand, relative_to=home):
                return (
                    str(cand),
                    "Blocked for your safety: SiOS will never move, copy, or clean up hidden settings folders like ~/.config.",
                )
            return (
                str(cand),
                f"Blocked for your safety: {reason}",
            )
        if needs_confirm:
            return (str(cand), f"Blocked for your safety: {reason}")
    return None


def _resolve_allowed_folder(request: str, home: Path) -> tuple[str, Path]:
    low = request.lower()
    for folder_low, canonical in _allowed_lower_map().items():
        if re.search(rf"\b{re.escape(folder_low)}\b", low):
            return canonical, (home / canonical)
    return "Downloads", (home / "Downloads")


def _safe_folder_entries(folder: Path, home: Path) -> list[Path]:
    """Return non-hidden top-level regular files passing check_user_file_access."""
    if not folder.is_dir():
        return []
    entries: list[Path] = []
    try:
        children = sorted(folder.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    for child in children:
        if child.name.startswith("."):
            continue
        if child.is_symlink():
            allowed, _, _ = check_user_file_access(child, operation="move", confirmed=False, home_dir=home)
            if not allowed:
                continue
        if not child.is_file():
            continue
        allowed, _, _ = check_user_file_access(child, operation="move", confirmed=False, home_dir=home)
        if allowed:
            entries.append(child)
    return entries


def _build_blocked_plan(goal: str, target: str, reason: str) -> TaskPlan:
    return TaskPlan(
        plan_id=f"plan-{_token_hex(6)}",
        goal=goal,
        summary=reason,
        steps=[
            PlanStep(
                step_id="step-1",
                title="Safety check stopped this request",
                description=reason,
                action="blocked_path",
                mutating=False,
                reversible=False,
                target=target,
                status="blocked",
                detail=reason,
            )
        ],
        requires_confirmation=False,
        reversible=False,
        created_at=_now_iso(),
        category="blocked",
        status="blocked",
        undo_available=False,
        result_summary=reason,
    )


def _build_open_anything_plan(goal: str, target_raw: str, home: Path) -> TaskPlan:
    from sios.opener.detect import LABELS, detect

    clean_target = target_raw.strip(" \"'?.!")
    # Check if the file exists in allowed folders if not given an absolute path
    resolved_candidate: Path | None = None
    if "/" not in clean_target and not clean_target.startswith("~"):
        for folder_name in ("Downloads", "Desktop", "Documents", "Videos", "Pictures", "Music"):
            cand = home / folder_name / clean_target
            if cand.exists():
                resolved_candidate = cand
                break
    else:
        cand = Path(os.path.expanduser(clean_target))
        if cand.exists():
            resolved_candidate = cand

    if resolved_candidate is not None:
        blocked, why = is_secret_path(resolved_candidate)
        if blocked:
            return _build_blocked_plan(
                goal,
                str(resolved_candidate),
                f"Blocked for your safety: SiOS cannot open private security files ({why}).",
            )

    detected = detect(str(resolved_candidate) if resolved_candidate is not None else clean_target)
    kind = detected.kind
    if kind == "missing":
        ext = Path(clean_target).suffix.lower()
        from sios.opener.detect import EXT_KIND
        kind = EXT_KIND.get(ext, "unknown")
    label = LABELS.get(kind, "a file")

    guidance_map = {
        "windows_exe": (
            "Check if Windows compatibility (Wine) is installed",
            "Windows programs (.exe) need Wine on Linux. SiOS will check whether Wine is ready and ask before installing or running anything.",
        ),
        "windows_msi": (
            "Check Windows installer helper (Wine)",
            "Windows installers (.msi) run through Wine. SiOS will explain the safest option and ask before making any changes.",
        ),
        "macos_dmg": (
            "Inspect Mac disk image and suggest a Linux equivalent",
            "Mac .dmg files are built for macOS, not Linux. SiOS can check for a native Linux version of the same app or inspect the archive safely.",
        ),
        "appimage": (
            "Verify AppImage permissions and sandbox safety",
            "AppImages run directly on Linux. SiOS can check safety, make it runnable, and launch it in a sandbox only after you confirm.",
        ),
        "video": (
            "Find a video player already on this PC",
            "SiOS will check for a media player like MPV or VLC to play this video smoothly, or offer to install one if needed.",
        ),
        "audio": (
            "Find an audio player already on this PC",
            "SiOS will check for an audio player on this PC so it plays without cryptic codec errors.",
        ),
        "archive": (
            "Check archive contents safely",
            "SiOS can preview what is inside this archive before extracting anything into your allowed user folders.",
        ),
        "deb": (
            "Inspect Debian software package",
            "SiOS can inspect this .deb package and explain what it installs before asking for your confirmation.",
        ),
    }
    step2_title, step2_desc = guidance_map.get(
        kind,
        (
            "Find the best app to open this file",
            f"SiOS detected {label}. It will check installed apps first and suggest a friendly helper if one is missing, without installing anything silently.",
        ),
    )

    location_note = (
        f"Found locally at {resolved_candidate}."
        if resolved_candidate is not None
        else f"'{clean_target}' is not in your Downloads or Documents yet, so SiOS prepared a safe recovery guide."
    )

    steps = [
        PlanStep(
            step_id="step-1",
            title=f"Identify {clean_target}",
            description=f"Recognized as {label}. {location_note}",
            action="inspect_open_target",
            mutating=False,
            reversible=False,
            target=str(resolved_candidate) if resolved_candidate is not None else clean_target,
            params={"kind": kind, "label": label, "exists": resolved_candidate is not None, "filename": clean_target},
        ),
        PlanStep(
            step_id="step-2",
            title=step2_title,
            description=step2_desc,
            action="open_recovery_advice",
            mutating=False,
            reversible=False,
            target=clean_target,
            params={"kind": kind, "label": label},
        ),
    ]
    return TaskPlan(
        plan_id=f"plan-{_token_hex(6)}",
        goal=goal,
        summary=f"Inspect {clean_target} ({label}) and show the safest way to open it without silent installs.",
        steps=steps,
        requires_confirmation=False,
        reversible=False,
        created_at=_now_iso(),
        category="open_anything",
    )


def _build_organize_plan(goal: str, low: str, home: Path) -> TaskPlan:
    folder_name, folder_path = _resolve_allowed_folder(goal, home)
    wants_organize = bool(re.search(r"\b(clean\s*up|cleanup|organi[sz]e|sort|tidy|archive)\b", low))
    wants_large = bool(re.search(r"\b(large|big|biggest|largest|heavy)\s+files?\b", low))
    if not wants_organize and not wants_large:
        wants_organize = True

    allowed, _, reason = check_user_file_access(
        folder_path,
        operation="move" if wants_organize else "read",
        confirmed=False,
        home_dir=home,
    )
    if not allowed:
        return _build_blocked_plan(goal, str(folder_path), f"Blocked for your safety: {reason}")

    entries = _safe_folder_entries(folder_path, home)
    steps: list[PlanStep] = []
    idx = 1
    if wants_organize:
        steps.append(
            PlanStep(
                step_id=f"step-{idx}",
                title=f"Organize files in {folder_name} by type",
                description=(
                    f"Group {len(entries)} file(s) in {folder_name} into tidy subfolders "
                    "(Documents, Images, Videos, Audio, Archives, Installers, Other). Hidden files are untouched."
                ),
                action="organize_by_type",
                mutating=True,
                reversible=True,
                target=str(folder_path),
                params={"folder_name": folder_name, "preview_file_count": len(entries)},
            )
        )
        idx += 1
    if wants_large:
        steps.append(
            PlanStep(
                step_id=f"step-{idx}",
                title=f"Find the largest files in {folder_name}",
                description=(
                    f"Scan {folder_name} (read-only) and list the largest files so you can see what takes up space."
                ),
                action="find_large_files",
                mutating=False,
                reversible=False,
                target=str(folder_path),
                params={"folder_name": folder_name, "min_mb": LARGE_FILE_DEFAULT_MB},
            )
        )

    mutating = any(s.mutating for s in steps)
    reversible = mutating and all(s.reversible for s in steps if s.mutating)
    if wants_organize and wants_large:
        summary = f"Organize {len(entries)} file(s) in {folder_name} by type and list the largest files."
    elif wants_organize:
        summary = f"Organize {len(entries)} file(s) in {folder_name} into clean subfolders by file type."
    else:
        summary = f"Find the largest files inside {folder_name} without moving or deleting anything."

    return TaskPlan(
        plan_id=f"plan-{_token_hex(6)}",
        goal=goal,
        summary=summary,
        steps=steps,
        requires_confirmation=mutating,
        reversible=reversible,
        created_at=_now_iso(),
        category="organize",
    )


def _build_focus_plan(goal: str) -> TaskPlan:
    steps = [
        PlanStep(
            step_id="step-1",
            title="Switch to calm Talk mode",
            description="Switch the interface to Talk mode so desktop clutter stays out of sight while you focus.",
            action="set_interface_mode",
            mutating=True,
            reversible=True,
            target="talk",
            params={"mode": "talk"},
        ),
        PlanStep(
            step_id="step-2",
            title="Pause background self-improvement nudges",
            description="Keep background self-improvement quiet during focus time (restored cleanly on Undo).",
            action="pause_self_improve",
            mutating=True,
            reversible=True,
            target="focus_quiet",
            params={"paused": True},
        ),
        PlanStep(
            step_id="step-3",
            title="Check system health",
            description="Run a quick local health check to make sure everything is running smoothly.",
            action="check_health",
            mutating=False,
            reversible=False,
            target="system",
        ),
    ]
    return TaskPlan(
        plan_id=f"plan-{_token_hex(6)}",
        goal=goal,
        summary="Switch to Talk mode, quiet background self-improvement, and verify system health.",
        steps=steps,
        requires_confirmation=True,
        reversible=True,
        created_at=_now_iso(),
        category="focus",
    )


def _sanitize_project_name(raw_name: str) -> str:
    cleaned = re.sub(r"[^\w \-]+", "", (raw_name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._-")
    return cleaned[:60] or "NewProject"


def _build_workspace_plan(goal: str, project_raw: str, home: Path) -> TaskPlan:
    project_name = _sanitize_project_name(project_raw)
    folder_path = home / "Documents" / project_name
    allowed, _, reason = check_user_file_access(
        folder_path,
        operation="write",
        confirmed=False,
        home_dir=home,
    )
    if not allowed:
        return _build_blocked_plan(goal, str(folder_path), f"Blocked for your safety: {reason}")

    steps = [
        PlanStep(
            step_id="step-1",
            title=f"Create folder Documents/{project_name}",
            description=f"Create a clean project folder for {project_name} inside your Documents folder.",
            action="create_folder",
            mutating=True,
            reversible=True,
            target=str(folder_path),
            params={"project_name": project_name},
        ),
        PlanStep(
            step_id="step-2",
            title=f"Save '{project_name}' workspace preset",
            description=f"Save a reusable workspace preset pointing to Documents/{project_name} so you can return to it in one click.",
            action="save_workspace_preset",
            mutating=True,
            reversible=True,
            target=project_name,
            params={"project_name": project_name, "folder": str(folder_path)},
        ),
        PlanStep(
            step_id="step-3",
            title="Show workspace summary",
            description=f"Confirm your new {project_name} workspace folder and preset are ready.",
            action="workspace_summary",
            mutating=False,
            reversible=False,
            target=project_name,
            params={"project_name": project_name, "folder": str(folder_path)},
        ),
    ]
    return TaskPlan(
        plan_id=f"plan-{_token_hex(6)}",
        goal=goal,
        summary=f"Create Documents/{project_name}, save a '{project_name}' workspace preset, and show a summary.",
        steps=steps,
        requires_confirmation=True,
        reversible=True,
        created_at=_now_iso(),
        category="workspace",
    )


def build_task_plan(
    request: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    persist: bool = True,
    llm_planner: Callable[[str], list[dict[str, Any]] | None] | None = None,
) -> TaskPlan:
    """Turn a natural-language request into a plain-English dry-run TaskPlan."""
    raw = (request or "").strip()
    cleaned = re.sub(r"^plan\s*[:]\s*", "", raw, flags=re.IGNORECASE).strip()
    goal = cleaned or "Check my computer"
    low = goal.lower()
    home = _home_dir(home_dir)

    blocked = _extract_blocked_path_reason(goal, home)
    if blocked is not None:
        plan = _build_blocked_plan(goal, blocked[0], blocked[1])
        if persist:
            _upsert_plan(plan, base_dir)
        return plan

    open_match = re.search(
        r"\b(?:open|run|play|launch)\s+([^\s\"']+\.(?:exe|msi|dmg|pkg|appimage|mkv|mp4|avi|mov|mp3|flac|deb|rpm|pdf|zip|tar\.gz|7z|psd))\b",
        goal,
        re.IGNORECASE,
    )
    workspace_match = re.search(
        r"\b(?:prepare|create|set\s+up|make)\s+(?:a\s+)?(?:project\s+)?workspace\s+for\s+([A-Za-z0-9 _\-]{1,60})",
        goal,
        re.IGNORECASE,
    )

    if open_match:
        plan = _build_open_anything_plan(goal, open_match.group(1), home)
    elif workspace_match:
        plan = _build_workspace_plan(goal, workspace_match.group(1), home)
    elif re.search(r"\b(set\s+up\s+focus|prepare\s+for\s+focus|focus\s+mode|help\s+me\s+focus)\b", low):
        plan = _build_focus_plan(goal)
    elif re.search(r"\b(clean\s*up|cleanup|organi[sz]e|sort|tidy|archive|find\s+large\s+files|largest\s+files)\b", low):
        plan = _build_organize_plan(goal, low, home)
    else:
        custom_steps: list[PlanStep] = []
        if llm_planner is not None:
            try:
                proposed = llm_planner(goal) or []
            except Exception:
                proposed = []
            for idx, item in enumerate(proposed[:8], start=1):
                if not isinstance(item, dict):
                    continue
                custom_steps.append(
                    PlanStep(
                        step_id=f"step-{idx}",
                        title=str(item.get("title") or f"Step {idx}"),
                        description=str(item.get("description") or ""),
                        action="note",
                        mutating=False,
                        reversible=False,
                        target=str(item.get("target") or ""),
                    )
                )
        if not custom_steps:
            custom_steps = [
                PlanStep(
                    step_id="step-1",
                    title="Understand your request",
                    description=f"SiOS read: '{goal}'. No files or settings will be changed in preview mode.",
                    action="note",
                    mutating=False,
                    reversible=False,
                ),
                PlanStep(
                    step_id="step-2",
                    title="Try a guided action",
                    description=(
                        "You can ask SiOS to organize Downloads by type, find large files, "
                        "set up focus mode, prepare a workspace for ProjectAlpha, or open a file like setup.exe."
                    ),
                    action="note",
                    mutating=False,
                    reversible=False,
                ),
            ]
        plan = TaskPlan(
            plan_id=f"plan-{_token_hex(6)}",
            goal=goal,
            summary=f"Previewed a safe read-only plan for: {goal}",
            steps=custom_steps,
            requires_confirmation=False,
            reversible=False,
            created_at=_now_iso(),
            category="general",
        )

    if persist:
        _upsert_plan(plan, base_dir)
    return plan


def _unique_destination(dest_dir: Path, filename: str) -> Path:
    candidate = dest_dir / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for idx in range(1, 1000):
        alt = dest_dir / f"{stem}-{idx}{suffix}"
        if not alt.exists():
            return alt
    return dest_dir / f"{stem}-{_token_hex(3)}{suffix}"


def _exec_organize_by_type(
    step: PlanStep,
    home: Path,
    checkpoint: dict[str, Any],
) -> None:
    folder = Path(step.target)
    allowed, _, reason = check_user_file_access(folder, operation="move", confirmed=False, home_dir=home)
    if not allowed:
        step.status = "blocked"
        step.detail = f"Refused: {reason}"
        return
    if not folder.is_dir():
        step.status = "skipped"
        step.detail = f"{folder.name} does not exist yet — nothing to move."
        return

    entries = _safe_folder_entries(folder, home)
    if not entries:
        step.status = "done"
        step.detail = f"{folder.name} is already tidy (0 loose files to organize)."
        return

    moved: list[dict[str, str]] = checkpoint.setdefault("moved_files", [])
    created_dirs: list[str] = checkpoint.setdefault("created_dirs", [])

    for src in entries:
        cat = _classify_extension(src.suffix)
        dest_dir = folder / cat
        ok_dst_dir, _, _ = check_user_file_access(dest_dir, operation="move", confirmed=False, home_dir=home)
        if not ok_dst_dir:
            continue
        if not dest_dir.exists():
            dest_dir.mkdir(parents=True, exist_ok=True)
            created_dirs.append(str(dest_dir))
        dst = _unique_destination(dest_dir, src.name)
        ok_src, _, _ = check_user_file_access(src, operation="move", confirmed=False, home_dir=home)
        ok_dst, _, _ = check_user_file_access(dst, operation="move", confirmed=False, home_dir=home)
        if not (ok_src and ok_dst):
            continue
        shutil.move(str(src), str(dst))
        moved.append({"src": str(src), "dst": str(dst)})

    step.status = "done"
    step.detail = f"Organized {len(moved)} file(s) in {folder.name} into type subfolders."


def _exec_find_large_files(step: PlanStep, home: Path) -> None:
    folder = Path(step.target)
    allowed, _, reason = check_user_file_access(folder, operation="read", confirmed=False, home_dir=home)
    if not allowed:
        step.status = "blocked"
        step.detail = f"Refused: {reason}"
        return
    if not folder.is_dir():
        step.status = "skipped"
        step.detail = f"{folder.name} does not exist yet."
        return

    sized: list[tuple[int, Path]] = []
    for root_str, dirnames, filenames in os.walk(folder):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        root_p = Path(root_str)
        for fname in filenames:
            if fname.startswith("."):
                continue
            cand = root_p / fname
            ok, _, _ = check_user_file_access(cand, operation="read", confirmed=False, home_dir=home)
            if not ok:
                continue
            try:
                sz = cand.stat().st_size
            except OSError:
                continue
            sized.append((sz, cand))

    sized.sort(key=lambda item: item[0], reverse=True)
    top = sized[:5]
    if not top:
        step.status = "done"
        step.detail = f"No files found in {folder.name}."
        return
    parts = [f"{p.name} ({_human_size(sz)})" for sz, p in top]
    step.status = "done"
    step.detail = "Largest files: " + ", ".join(parts)


def _exec_set_interface_mode(
    step: PlanStep,
    base: Path,
    checkpoint: dict[str, Any],
) -> None:
    from sios.core.workspace_mode import get_interface_mode, set_interface_mode

    prior = get_interface_mode(base).get("mode", "talk")
    checkpoint["prior_interface_mode"] = prior
    target_mode = str(step.params.get("mode") or step.target or "talk")
    state = set_interface_mode(target_mode, base, source="task_planner")
    step.status = "done"
    step.detail = f"Switched interface mode from {prior} to {state['mode']}."


def _focus_state_path(base: Path) -> Path:
    return base / "focus_quiet.json"


def _exec_pause_self_improve(
    step: PlanStep,
    base: Path,
    checkpoint: dict[str, Any],
) -> None:
    fpath = _focus_state_path(base)
    prior_paused = False
    if fpath.is_file():
        try:
            prior_paused = bool(json.loads(fpath.read_text(encoding="utf-8")).get("self_improve_paused", False))
        except (OSError, json.JSONDecodeError):
            prior_paused = False
    checkpoint["prior_focus_paused"] = prior_paused
    write_atomic_json(fpath, {"self_improve_paused": True, "updated_at": _now_iso(), "source": "task_planner"})
    step.status = "done"
    step.detail = "Background self-improvement nudges paused for focus mode."


def _exec_check_health(step: PlanStep, base: Path) -> None:
    disk = shutil.disk_usage(base if base.exists() else Path.home())
    free_gb = disk.free / (1024.0 ** 3)
    step.status = "done"
    step.detail = f"System looks healthy ({free_gb:.1f} GB free disk space)."


def _exec_create_folder(
    step: PlanStep,
    home: Path,
    checkpoint: dict[str, Any],
) -> None:
    folder = Path(step.target)
    allowed, _, reason = check_user_file_access(folder, operation="write", confirmed=False, home_dir=home)
    if not allowed:
        step.status = "blocked"
        step.detail = f"Refused: {reason}"
        return
    existed = folder.exists()
    folder.mkdir(parents=True, exist_ok=True)
    if not existed:
        checkpoint.setdefault("created_dirs", []).append(str(folder))
    step.status = "done"
    step.detail = f"Folder ready at {folder}." if not existed else f"Folder already existed at {folder}."


def _exec_save_workspace_preset(
    step: PlanStep,
    base: Path,
    checkpoint: dict[str, Any],
) -> None:
    from sios.workspace.modes import WorkspaceStore

    name = str(step.params.get("project_name") or step.target or "Project")
    folder = str(step.params.get("folder") or "")
    store = WorkspaceStore(base_dir=base)
    existing = {w.get("name"): w for w in store.list_workspaces()}
    if name in existing:
        checkpoint["prior_workspace_entry"] = existing[name]
    else:
        checkpoint["created_workspace_name"] = name
    store.save_workspace(name=name, active_folder=folder, notes=f"Created by Task Planner for {name}")
    step.status = "done"
    step.detail = f"Saved reusable workspace preset '{name}'."


def _exec_inspect_open(step: PlanStep) -> None:
    kind = str(step.params.get("kind") or "unknown")
    label = str(step.params.get("label") or "a file")
    filename = str(step.params.get("filename") or step.target)
    helper_bins = {
        "windows_exe": ("wine", "Wine"),
        "windows_msi": ("wine", "Wine"),
        "video": ("mpv", "MPV/VLC"),
        "audio": ("mpv", "MPV/VLC"),
        "macos_dmg": ("7z", "7-Zip / native Linux alternative"),
    }
    if kind in helper_bins:
        binary, friendly = helper_bins[kind]
        found = shutil.which(binary) is not None
        if found:
            step.detail = f"{filename} is {label}. Helper {friendly} is already available on this PC."
        else:
            step.detail = (
                f"{filename} is {label}. Helper {friendly} is not installed yet — "
                "SiOS did not install anything silently and can help you install it if you confirm."
            )
    else:
        step.detail = f"{filename} is {label}. Ready to open with a matching app on this PC."
    step.status = "done"


def execute_plan(
    plan_or_id: TaskPlan | str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    confirmed: bool = False,
) -> TaskPlan:
    """Execute a previewed TaskPlan with strict security checks and undo checkpointing."""
    base = _base_dir(base_dir)
    home = _home_dir(home_dir)

    if isinstance(plan_or_id, str):
        plan = get_plan(plan_or_id, base_dir=base)
        if plan is None:
            raise KeyError(f"Unknown plan_id: {plan_or_id}")
    else:
        plan = plan_or_id

    if plan.category == "blocked" or plan.status == "blocked":
        plan.status = "blocked"
        plan.undo_available = False
        _upsert_plan(plan, base)
        return plan

    if plan.requires_confirmation and not confirmed:
        raise PermissionError("This plan changes files or settings and requires explicit confirmation.")

    checkpoint: dict[str, Any] = {}
    for step in plan.steps:
        if step.action == "blocked_path":
            step.status = "blocked"
        elif step.action == "organize_by_type":
            _exec_organize_by_type(step, home, checkpoint)
        elif step.action == "find_large_files":
            _exec_find_large_files(step, home)
        elif step.action == "set_interface_mode":
            _exec_set_interface_mode(step, base, checkpoint)
        elif step.action == "pause_self_improve":
            _exec_pause_self_improve(step, base, checkpoint)
        elif step.action == "check_health":
            _exec_check_health(step, base)
        elif step.action == "create_folder":
            _exec_create_folder(step, home, checkpoint)
        elif step.action == "save_workspace_preset":
            _exec_save_workspace_preset(step, base, checkpoint)
        elif step.action == "workspace_summary":
            step.status = "done"
            step.detail = f"Workspace '{step.target}' is ready at {step.params.get('folder', '')}."
        elif step.action == "inspect_open_target":
            _exec_inspect_open(step)
        elif step.action in ("open_recovery_advice", "note"):
            step.status = "done"
            step.detail = step.description
        else:
            step.status = "skipped"
            step.detail = "No automatic action needed."

    has_blocked = any(s.status == "blocked" for s in plan.steps)
    has_done = any(s.status == "done" for s in plan.steps)
    plan.status = "blocked" if (has_blocked and not has_done) else ("partial" if has_blocked else "done")
    plan.undo_checkpoint = checkpoint
    has_reversible_changes = bool(
        checkpoint.get("moved_files")
        or checkpoint.get("created_dirs")
        or ("prior_interface_mode" in checkpoint)
        or ("prior_focus_paused" in checkpoint)
        or checkpoint.get("created_workspace_name")
        or checkpoint.get("prior_workspace_entry")
    )
    plan.undo_available = plan.reversible and has_reversible_changes

    details = [s.detail for s in plan.steps if s.detail]
    plan.result_summary = " ".join(details) if details else plan.summary
    _upsert_plan(plan, base)
    return plan


def undo_plan(
    plan_id: str | None = None,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Reverse an executed TaskPlan in one click and report in plain English."""
    base = _base_dir(base_dir)
    home = _home_dir(home_dir)
    plans = _load_history(base)

    target_raw: dict[str, Any] | None = None
    if plan_id:
        for item in reversed(plans):
            if item.get("plan_id") == plan_id:
                target_raw = item
                break
    else:
        for item in reversed(plans):
            if item.get("undo_available"):
                target_raw = item
                break

    if target_raw is None:
        return {
            "ok": False,
            "plan_id": plan_id or "",
            "summary": "There is no recent plan available to undo.",
            "restored": [],
        }

    plan = TaskPlan.from_dict(target_raw)
    if not plan.undo_available:
        return {
            "ok": False,
            "plan_id": plan.plan_id,
            "summary": f"Plan '{plan.goal}' has nothing left to undo (status: {plan.status}).",
            "restored": [],
        }

    cp = plan.undo_checkpoint
    restored: list[str] = []

    moved = list(cp.get("moved_files") or [])
    moved_back = 0
    for item in reversed(moved):
        src = Path(str(item.get("src", "")))
        dst = Path(str(item.get("dst", "")))
        if not dst.exists():
            continue
        ok_src, _, _ = check_user_file_access(src, operation="move", confirmed=False, home_dir=home)
        ok_dst, _, _ = check_user_file_access(dst, operation="move", confirmed=False, home_dir=home)
        if not (ok_src and ok_dst):
            continue
        src.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(dst), str(src))
        moved_back += 1
    if moved_back:
        restored.append(f"moved {moved_back} file(s) back to their original spots")

    created_dirs = list(cp.get("created_dirs") or [])
    removed_dirs = 0
    for d_str in reversed(created_dirs):
        dpath = Path(d_str)
        if not dpath.is_dir():
            continue
        ok_dir, _, _ = check_user_file_access(dpath, operation="write", confirmed=False, home_dir=home)
        if not ok_dir:
            continue
        try:
            dpath.rmdir()
            removed_dirs += 1
        except OSError:
            pass
    if removed_dirs:
        restored.append(f"removed {removed_dirs} empty folder(s)")

    if "prior_interface_mode" in cp and cp["prior_interface_mode"]:
        from sios.core.workspace_mode import set_interface_mode

        prior_mode = str(cp["prior_interface_mode"])
        set_interface_mode(prior_mode, base, source="plan_undo")
        restored.append(f"restored interface mode to {prior_mode}")

    if "prior_focus_paused" in cp:
        prior_paused = bool(cp["prior_focus_paused"])
        write_atomic_json(
            _focus_state_path(base),
            {"self_improve_paused": prior_paused, "updated_at": _now_iso(), "source": "plan_undo"},
        )
        restored.append("restored background self-improvement state")

    if cp.get("created_workspace_name"):
        from sios.workspace.modes import WorkspaceStore

        ws_name = str(cp["created_workspace_name"])
        WorkspaceStore(base_dir=base).delete_workspace(ws_name)
        restored.append(f"removed workspace preset '{ws_name}'")
    elif isinstance(cp.get("prior_workspace_entry"), dict):
        from sios.workspace.modes import WorkspaceStore

        entry = cp["prior_workspace_entry"]
        WorkspaceStore(base_dir=base).save_workspace(
            name=str(entry.get("name", "Project")),
            active_folder=str(entry.get("active_folder") or ""),
            notes=str(entry.get("notes") or ""),
        )
        restored.append(f"restored previous workspace preset '{entry.get('name', '')}'")

    plan.status = "undone"
    plan.undo_available = False
    summary = (
        "Undid plan cleanly: " + ", ".join(restored) + "."
        if restored
        else "Marked plan as undone (files were already in their original state)."
    )
    plan.result_summary = summary
    _upsert_plan(plan, base)
    return {
        "ok": True,
        "plan_id": plan.plan_id,
        "summary": summary,
        "restored": restored,
        "plan": plan.to_dict(),
    }


def undo_last_plan(
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Undo the most recent executed reversible plan."""
    return undo_plan(None, base_dir=base_dir, home_dir=home_dir)
