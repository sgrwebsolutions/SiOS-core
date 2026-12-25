"""Plain-Language Local Automations (EN/FR/RU) with strict allowlist & Rewind safety (ADR 0072).

Safety guarantees:
- Strict allowlisted actions only: move_files, organize_folder, backup_folder, notify, switch_workspace.
  NEVER compiles or executes arbitrary shell commands.
- Symlink-safe and path-traversal checked against user root.
- Dry-run preview before enabling.
- Automatic Rewind checkpoint before any file-modifying run (+ clean undo via RewindEngine).
- Rate & loop guard preventing infinite move loops.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import time
import uuid
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios.core.atomic import read_json_with_recovery, write_atomic_json
from sios.files.organizer import apply_folder_cleanup, plan_folder_cleanup, undo_folder_cleanup
from sios.paths import sios_home
from sios.rewind.store import RewindStore

ALLOWED_ACTIONS = frozenset({"move_files", "organize_folder", "backup_folder", "notify", "switch_workspace"})

_DAY_MAP = {
    "monday": "mon", "lundi": "mon", "понедельник": "mon",
    "tuesday": "tue", "mardi": "tue", "вторник": "tue",
    "wednesday": "wed", "mercredi": "wed", "среду": "wed", "среда": "wed",
    "thursday": "thu", "jeudi": "thu", "четверг": "thu",
    "friday": "fri", "vendredi": "fri", "пятницу": "fri", "пятница": "fri",
    "saturday": "sat", "samedi": "sat", "субботу": "sat", "суббота": "sat",
    "sunday": "sun", "dimanche": "sun", "воскресенье": "sun",
}


@dataclass
class AutomationRule:
    id: str
    name: str
    raw_text: str
    trigger_type: str  # "folder_watch" | "schedule"
    trigger_config: dict[str, Any]
    action: str
    action_config: dict[str, Any]
    enabled: bool = True
    max_runs_per_minute: int = 10
    run_count: int = 0
    last_run_at: float = 0.0
    last_rewind_snapshot_id: str = ""
    recent_hashes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AutomationRule":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


def _safe_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _sanitize_rel_folder(raw: str) -> str:
    cleaned = raw.strip().strip("\"'.,;:").replace("\\", "/")
    parts = [p for p in cleaned.split("/") if p and p not in (".", "..")]
    return "/".join(parts)


def compile_plain_language_rule(text: str) -> AutomationRule | None:
    """Compile EN/FR/RU plain-language automation text into a safe allowlisted AutomationRule."""
    raw = (text or "").strip()
    if not raw:
        return None
    low = raw.lower()

    # Reject any shell-execution attempts explicitly
    if any(bad in low for bad in ("bash", "sh -c", "rm -rf", "curl ", "wget ", "exec(", "sudo ")):
        return None

    # 1. Folder watch -> move_files (EN / FR / RU)
    m_move = re.search(
        r"(?:every time|whenever|chaque fois|каждый раз).*?\b(pdf|png|jpg|jpeg|zip|docx|csv|mp4)\b"
        r".*?(?:in|dans|в)\s+([\w./-]+).*?(?:move|déplace|перемести).*?(?:to|vers|в)\s+([\w./-]+)",
        raw,
        flags=re.I,
    )
    if m_move:
        ext = "." + m_move.group(1).lower().lstrip(".")
        src_rel = _sanitize_rel_folder(m_move.group(2))
        dst_rel = _sanitize_rel_folder(m_move.group(3))
        if not src_rel or not dst_rel or src_rel.lower() == dst_rel.lower():
            return None
        return AutomationRule(
            id=f"auto-{uuid.uuid4().hex[:8]}",
            name=f"Move {ext.upper()} from {src_rel} to {dst_rel}",
            raw_text=raw,
            trigger_type="folder_watch",
            trigger_config={"folder": src_rel, "ext": ext},
            action="move_files",
            action_config={"source": src_rel, "destination": dst_rel, "ext": ext},
        )

    # 2. Schedule -> backup_folder (EN / FR / RU)
    m_sched = re.search(
        r"(?:every|chaque|кажд[а-я]+)\s+([a-zа-яё]+)\s+(?:at|à|в)\s+(\d{1,2}:\d{2})"
        r".*?(?:back ?up|sauvegarde|бэкап).*?(?:my\s+|mon\s+dossier\s+|папки\s+|folder\s+)?([\w./-]+)",
        raw,
        flags=re.I,
    )
    if m_sched:
        day_raw = m_sched.group(1).lower()
        day = _DAY_MAP.get(day_raw)
        hhmm = m_sched.group(2)
        folder = _sanitize_rel_folder(m_sched.group(3))
        if day and folder:
            return AutomationRule(
                id=f"auto-{uuid.uuid4().hex[:8]}",
                name=f"Backup {folder} ({day} {hhmm})",
                raw_text=raw,
                trigger_type="schedule",
                trigger_config={"day": day, "time": hhmm},
                action="backup_folder",
                action_config={"folder": folder},
            )

    # 3. Clean / organize folder rule
    m_clean = re.search(r"(?:clean ?up|organize|nettoie|почисти)\s+(?:my\s+)?([\w./-]+)", low)
    if m_clean:
        folder = _sanitize_rel_folder(m_clean.group(1))
        if folder:
            return AutomationRule(
                id=f"auto-{uuid.uuid4().hex[:8]}",
                name=f"Organize {folder}",
                raw_text=raw,
                trigger_type="folder_watch",
                trigger_config={"folder": folder, "ext": "*"},
                action="organize_folder",
                action_config={"folder": folder},
            )

    return None


class AutomationEngine:
    """Safe local automation store & executor with dry-run, Rewind checkpoints, and loop guard."""

    def __init__(self, *, base_dir: Path | None = None, user_root: Path | None = None) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else sios_home()
        self.user_root = Path(user_root).resolve() if user_root is not None else Path.home().resolve()
        self.path = self.base_dir / "workspace" / "automations.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._recent_run_times: dict[str, list[float]] = {}

    def _load(self) -> list[AutomationRule]:
        raw, _ = read_json_with_recovery(self.path, default={"rules": []})
        return [AutomationRule.from_dict(r) for r in (raw.get("rules") or []) if isinstance(r, dict)]

    def _save(self, rules: list[AutomationRule]) -> None:
        write_atomic_json(self.path, {"rules": [r.to_dict() for r in rules]}, mode=0o600, keep_backup=True)

    def _resolve_folder(self, rel_or_name: str) -> Path | None:
        # Resolve case-insensitively under user_root and enforce containment
        cand = (self.user_root / rel_or_name)
        if not cand.exists():
            # Case-insensitive first-component match (e.g. "downloads" -> "Downloads")
            parts = Path(rel_or_name).parts
            if parts and self.user_root.is_dir():
                for child in self.user_root.iterdir():
                    if child.name.lower() == parts[0].lower():
                        cand = child.joinpath(*parts[1:])
                        break
        if cand.is_symlink():
            return None
        resolved = cand.resolve()
        if not _safe_within(resolved, self.user_root):
            return None
        return resolved

    def add_rule_from_text(self, text: str, *, enabled: bool = True) -> dict[str, Any]:
        rule = compile_plain_language_rule(text)
        if rule is None:
            return {"ok": False, "reason": "could_not_compile_safe_rule"}
        if rule.action not in ALLOWED_ACTIONS:
            return {"ok": False, "reason": "action_not_allowlisted"}
        rule.enabled = bool(enabled)
        rules = self._load()
        rules.append(rule)
        self._save(rules)
        preview = self.run_rule(rule.id, dry_run=True)
        return {"ok": True, "rule": rule.to_dict(), "preview": preview}

    def list_rules(self) -> list[dict[str, Any]]:
        return [r.to_dict() for r in self._load()]

    def set_enabled(self, query_or_id: str, enabled: bool) -> dict[str, Any]:
        rules = self._load()
        low = (query_or_id or "").strip().lower()
        for r in rules:
            if r.id == query_or_id or low in r.name.lower() or low in r.raw_text.lower():
                r.enabled = bool(enabled)
                self._save(rules)
                return {"ok": True, "rule": r.to_dict()}
        return {"ok": False, "reason": "rule_not_found"}

    def delete_rule(self, query_or_id: str) -> dict[str, Any]:
        rules = self._load()
        low = (query_or_id or "").strip().lower()
        kept = [r for r in rules if not (r.id == query_or_id or low in r.name.lower())]
        if len(kept) == len(rules):
            return {"ok": False, "reason": "rule_not_found"}
        self._save(kept)
        return {"ok": True, "deleted": len(rules) - len(kept)}

    def run_rule(self, rule_id: str, *, dry_run: bool = False, now: float | None = None) -> dict[str, Any]:
        ts_now = time.time() if now is None else float(now)
        rules = self._load()
        rule = next((r for r in rules if r.id == rule_id), None)
        if rule is None:
            return {"ok": False, "reason": "rule_not_found"}
        if not dry_run and not rule.enabled:
            return {"ok": False, "reason": "rule_paused"}
        if rule.action not in ALLOWED_ACTIONS:
            return {"ok": False, "reason": "action_not_allowlisted"}

        # Rate / loop guard
        if not dry_run:
            hist = [t for t in self._recent_run_times.get(rule.id, []) if ts_now - t < 60.0]
            if len(hist) >= rule.max_runs_per_minute:
                return {"ok": False, "reason": "rate_limit_loop_guard"}
            hist.append(ts_now)
            self._recent_run_times[rule.id] = hist

        if rule.action == "move_files":
            src_dir = self._resolve_folder(str(rule.action_config.get("source", "")))
            dst_dir = self._resolve_folder(str(rule.action_config.get("destination", "")))
            ext = str(rule.action_config.get("ext", "")).lower()
            if src_dir is None or dst_dir is None or not src_dir.is_dir():
                return {"ok": False, "reason": "invalid_or_missing_folder"}
            if src_dir == dst_dir:
                return {"ok": False, "reason": "loop_guard_same_folder"}

            candidates: list[Path] = []
            for item in sorted(src_dir.iterdir()):
                if item.is_symlink() or not item.is_file():
                    continue
                if item.suffix.lower() != ext:
                    continue
                h = hashlib.sha256(item.read_bytes()[:65536]).hexdigest()[:16]
                if h in rule.recent_hashes:
                    continue
                candidates.append(item)

            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "would_move": [{"src": str(p), "dst": str(dst_dir / p.name)} for p in candidates],
                }
            if not candidates:
                return {"ok": True, "dry_run": False, "moved": 0, "rewind_snapshot_id": ""}

            rw = RewindStore(self.base_dir / "rewind")
            snap = rw.create_snapshot({"folder": src_dir}, trigger="automation", label=f"Auto: {rule.name}")
            dst_dir.mkdir(parents=True, exist_ok=True)
            moved: list[dict[str, str]] = []
            for p in candidates:
                h = hashlib.sha256(p.read_bytes()[:65536]).hexdigest()[:16]
                dst = dst_dir / p.name
                idx = 1
                while dst.exists():
                    dst = dst_dir / f"{p.stem}_{idx}{p.suffix}"
                    idx += 1
                shutil.move(str(p), str(dst))
                moved.append({"src": str(p), "dst": str(dst)})
                rule.recent_hashes = (rule.recent_hashes + [h])[-100:]

            rule.run_count += 1
            rule.last_run_at = ts_now
            rule.last_rewind_snapshot_id = snap.id
            self._save(rules)
            return {
                "ok": True,
                "dry_run": False,
                "moved": len(moved),
                "moves": moved,
                "rewind_snapshot_id": snap.id,
            }

        if rule.action == "backup_folder":
            folder = self._resolve_folder(str(rule.action_config.get("folder", "")))
            if folder is None or not folder.is_dir():
                return {"ok": False, "reason": "invalid_or_missing_folder"}
            out_dir = self.base_dir / "workspace" / "backups"
            out_path = out_dir / f"{folder.name}_{int(ts_now)}.zip"
            if dry_run:
                return {"ok": True, "dry_run": True, "would_backup": str(folder), "output": str(out_path)}
            out_dir.mkdir(parents=True, exist_ok=True)
            count = 0
            with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for dp, dns, fns in os.walk(folder, followlinks=False):
                    dns[:] = [d for d in dns if not (Path(dp) / d).is_symlink()]
                    for fn in fns:
                        fp = Path(dp) / fn
                        if fp.is_symlink() or not fp.is_file() or not _safe_within(fp, folder):
                            continue
                        zf.write(fp, fp.relative_to(folder).as_posix())
                        count += 1
            rule.run_count += 1
            rule.last_run_at = ts_now
            self._save(rules)
            return {"ok": True, "dry_run": False, "backup_path": str(out_path), "files": count}

        if rule.action == "organize_folder":
            folder = self._resolve_folder(str(rule.action_config.get("folder", "")))
            if folder is None or not folder.is_dir():
                return {"ok": False, "reason": "invalid_or_missing_folder"}
            if dry_run:
                return {"ok": True, "dry_run": True, "plan": plan_folder_cleanup(folder)}
            res = apply_folder_cleanup(folder, base_dir=self.base_dir)
            rule.run_count += 1
            rule.last_run_at = ts_now
            rule.last_rewind_snapshot_id = str(res.get("rewind_snapshot_id", ""))
            self._save(rules)
            return res

        return {"ok": True, "dry_run": dry_run, "action": rule.action}

    def undo_last_move_run(self, rule_id: str) -> dict[str, Any]:
        """Undo the last file-modifying run of a rule via SiOS Rewind."""
        rules = self._load()
        rule = next((r for r in rules if r.id == rule_id), None)
        if rule is None or not rule.last_rewind_snapshot_id:
            return {"ok": False, "reason": "no_rewind_snapshot"}
        src_rel = str(rule.action_config.get("source") or rule.action_config.get("folder") or "")
        src_dir = self._resolve_folder(src_rel)
        if src_dir is None:
            return {"ok": False, "reason": "invalid_folder"}
        return undo_folder_cleanup(src_dir, rule.last_rewind_snapshot_id, base_dir=self.base_dir)

    def active_count(self) -> int:
        return sum(1 for r in self._load() if r.enabled)
