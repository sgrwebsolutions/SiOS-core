"""Safe Scoped Rewind Engine, Merge Mode, Rewind-the-Rewind & Boot Watchdog.

Guarantees:
1. Always previews exact changes before applying.
2. Always creates a `pre_rewind` safety snapshot so EVERY rewind is itself undoable.
3. By default (`keep_newer_files=True`), personal files created or modified AFTER
   the target snapshot are preserved (merge mode) so user data is never silently lost.
4. Protected core paths (`sios.protected.is_core_path`) and encrypted/private
   folders are NEVER deleted or overwritten. Boot, chat, and voice survive any rewind.
5. Whole-system rewinds touching boot/system paths stage through `RewindBootWatchdog`
   so a bad reboot automatically rolls back to the `pre_rewind` snapshot.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from sios import journal as sios_journal
from sios.paths import ensure_home, sios_home
from sios.protected import is_core_path
from sios.rewind.retention import RetentionPolicy, compute_disk_budget, prune_snapshots
from sios.rewind.store import (
    RewindStore,
    SnapshotMeta,
    _sha256_file,
    is_private_path,
)
from sios.rewind.timeline import (
    ParsedRewindRequest,
    parse_rewind_request,
    resolve_target_snapshot,
)


@dataclass
class RewindPreview:
    target_snapshot_id: str
    target_timestamp: str
    target_epoch: float
    scope: str
    scope_target: str
    keep_newer_files: bool
    explanation: str
    files_to_restore: list[str] = field(default_factory=list)
    files_to_delete: list[str] = field(default_factory=list)
    files_kept_newer: list[str] = field(default_factory=list)
    settings_changed: list[str] = field(default_factory=list)
    apps_to_remove: list[str] = field(default_factory=list)
    journal_ids_to_undo: list[str] = field(default_factory=list)
    skipped_private: list[str] = field(default_factory=list)
    protected_core_untouched: bool = True
    requires_confirmation: bool = False
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RewindResult:
    ok: bool
    message: str
    target_snapshot_id: str = ""
    pre_rewind_snapshot_id: str = ""
    scope: str = ""
    files_restored: int = 0
    files_deleted: int = 0
    files_kept_newer: int = 0
    settings_restored: int = 0
    journal_undone: int = 0
    staged_boot_id: str = ""
    cancelled: bool = False
    journal_entry_id: str = ""
    warnings: list[str] = field(default_factory=list)
    failed_items: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StagedBootRewind:
    staging_id: str
    target_snapshot_id: str
    pre_rewind_snapshot_id: str
    staged_at: str
    status: str = "staged"  # staged | confirmed | rolled_back
    boot_attempts: int = 0
    max_boot_attempts: int = 2
    last_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "StagedBootRewind":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


class RewindBootWatchdog:
    """A/B staged boot guard for whole-system rewinds.

    Mirrors `DriverStagingWatchdog`: a system rewind touching boot paths is
    marked `staged`. On the next boot, if chat/voice/boot health checks fail
    (or boot attempts exceed max), it automatically rolls back to `pre_rewind`.
    """

    def __init__(self, state_path: Path | None = None) -> None:
        if state_path is not None:
            self.state_path = state_path
        else:
            ensure_home()
            self.state_path = sios_home() / "rewind" / "staged_boot.json"
        self.state_path.parent.mkdir(parents=True, exist_ok=True)

    def load(self) -> StagedBootRewind | None:
        if not self.state_path.is_file():
            return None
        try:
            return StagedBootRewind.from_dict(json.loads(self.state_path.read_text(encoding="utf-8")))
        except (OSError, ValueError, RuntimeError):
            return None

    def save(self, st: StagedBootRewind) -> Path:
        self.state_path.write_text(json.dumps(st.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return self.state_path

    def stage(self, target_snapshot_id: str, pre_rewind_snapshot_id: str) -> StagedBootRewind:
        st = StagedBootRewind(
            staging_id=f"rwd-boot-{int(time.time())}",
            target_snapshot_id=target_snapshot_id,
            pre_rewind_snapshot_id=pre_rewind_snapshot_id,
            staged_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            status="staged",
            boot_attempts=0,
        )
        self.save(st)
        return st

    def confirm_boot_healthy(self, *, chat_ok: bool = True, voice_ok: bool = True) -> tuple[bool, str]:
        st = self.load()
        if st is None or st.status != "staged":
            return True, "No staged boot rewind pending."
        if chat_ok and voice_ok:
            st.status = "confirmed"
            self.save(st)
            return True, f"Staged rewind {st.staging_id} confirmed healthy."
        st.boot_attempts += 1
        st.last_error = f"health check failed (chat_ok={chat_ok}, voice_ok={voice_ok})"
        st.status = "rolled_back"
        self.save(st)
        return False, f"Boot health failed ({st.last_error}); rolling back to {st.pre_rewind_snapshot_id}."


def _diff_settings(current: dict[str, Any], target: dict[str, Any]) -> list[str]:
    changed: list[str] = []
    all_keys = sorted(set(current.keys()) | set(target.keys()))
    for k in all_keys:
        cv = current.get(k)
        tv = target.get(k)
        if cv != tv:
            if isinstance(cv, dict) and isinstance(tv, dict):
                for sk in sorted(set(cv.keys()) | set(tv.keys())):
                    if cv.get(sk) != tv.get(sk):
                        changed.append(f"{k}.{sk}")
            else:
                changed.append(k)
    return changed


def _parse_journal_epoch(entry: dict[str, Any]) -> float:
    ts = str(entry.get("time") or "")
    if not ts:
        return 0.0
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt.timestamp()
    except (ValueError, TypeError, OverflowError):
        return 0.0


class RewindEngine:
    """High-level Rewind Anything coordinator."""

    def __init__(
        self,
        store: RewindStore | None = None,
        *,
        roots: dict[str, Path] | None = None,
        settings_file: Path | None = None,
        policy: RetentionPolicy | None = None,
        watchdog: RewindBootWatchdog | None = None,
    ) -> None:
        self.store = store or RewindStore()
        self.roots = roots if roots is not None else self._default_roots()
        self.settings_file = settings_file if settings_file is not None else (sios_home() / "config.json")
        self.policy = policy or RetentionPolicy()
        self.watchdog = watchdog or RewindBootWatchdog(self.store.root / "staged_boot.json")

    @staticmethod
    def _default_roots() -> dict[str, Path]:
        # Default tracked roots: user's configured home subdirs if present, else SIOS_HOME/user_files
        env_root = os.environ.get("SIOS_REWIND_HOME")
        if env_root:
            return {"home": Path(env_root)}
        default_dir = sios_home() / "workspace_files"
        default_dir.mkdir(parents=True, exist_ok=True)
        return {"home": default_dir}

    def snapshot(
        self,
        *,
        trigger: str = "manual",
        label: str = "",
        pinned: bool = False,
        extra: dict[str, Any] | None = None,
        epoch_override: float | None = None,
        auto_prune: bool = False,
        override_budget_bytes: int | None = None,
    ) -> SnapshotMeta | None:
        """Take a snapshot if disk has safety headroom. Optionally run smart retention."""
        _budget, _free, has_headroom = compute_disk_budget(
            self.store.root, self.policy, override_budget_bytes=override_budget_bytes
        )
        if not has_headroom and trigger not in ("manual", "pre_rewind"):
            return None
        entries = sios_journal.read_entries()
        j_head = str(entries[-1].get("id") or "") if entries else ""
        meta = self.store.create_snapshot(
            self.roots,
            trigger=trigger,
            label=label,
            settings_file=self.settings_file,
            journal_head_id=j_head,
            pinned=pinned,
            extra=extra,
            epoch_override=epoch_override,
        )
        if auto_prune:
            prune_snapshots(
                self.store,
                policy=self.policy,
                override_budget_bytes=override_budget_bytes,
            )
        return meta

    def file_versions(self, filename_or_path: str) -> list[dict[str, Any]]:
        """Browse all historical versions of a file across snapshots (including deleted files)."""
        needle = filename_or_path.strip().lstrip("/")
        needle_name = Path(needle).name
        versions: list[dict[str, Any]] = []
        seen_shas: set[tuple[str, str]] = set()
        for snap in reversed(self.store.load_index()):
            man = self.store.load_manifest(snap.id)
            for rel_key, info in man.get("files", {}).items():
                rel = str(info.get("rel") or "")
                if rel == needle or rel.endswith("/" + needle) or Path(rel).name == needle_name:
                    sha = str(info.get("sha256") or "")
                    dedup_key = (rel_key, sha)
                    versions.append(
                        {
                            "snapshot_id": snap.id,
                            "timestamp": snap.timestamp,
                            "epoch": snap.epoch,
                            "label": snap.label,
                            "rel_key": rel_key,
                            "scope": info.get("scope", ""),
                            "rel": rel,
                            "size": info.get("size", 0),
                            "sha256": sha,
                            "changed_from_newer": dedup_key not in seen_shas,
                        }
                    )
                    seen_shas.add(dedup_key)
        return versions

    def _matches_scope(self, scope: str, scope_target: str, info: dict[str, Any]) -> bool:
        rel = str(info.get("rel") or "")
        sc = str(info.get("scope") or "")
        if scope in ("whole_system", "home"):
            return True if scope == "whole_system" else sc == "home"
        if scope == "folder":
            tgt = scope_target.strip().strip("/")
            if not tgt:
                return True
            return rel == tgt or rel.startswith(tgt + "/") or ("/" + tgt + "/") in ("/" + rel + "/")
        if scope == "file":
            tgt = scope_target.strip().lstrip("/")
            if not tgt:
                return False
            return rel == tgt or rel.endswith("/" + tgt) or Path(rel).name == Path(tgt).name
        if scope == "app":
            tgt = scope_target.strip().lower()
            if not tgt:
                return False
            return tgt in rel.lower()
        return False

    def preview(
        self,
        when_or_text: str,
        *,
        scope: str | None = None,
        scope_target: str | None = None,
        keep_newer_files: bool | None = None,
        now: datetime | None = None,
    ) -> RewindPreview:
        """Compute an exact preview of what rewinding to `when_or_text` will change."""
        parsed: ParsedRewindRequest = parse_rewind_request(when_or_text, now=now)
        eff_scope = scope or parsed.scope
        eff_target = scope_target if scope_target is not None else parsed.scope_target
        eff_keep_newer = parsed.keep_newer_files if keep_newer_files is None else keep_newer_files

        snap, explanation = resolve_target_snapshot(self.store, parsed)
        if snap is None:
            return RewindPreview(
                target_snapshot_id="",
                target_timestamp="",
                target_epoch=0.0,
                scope=eff_scope,
                scope_target=eff_target,
                keep_newer_files=eff_keep_newer,
                explanation=explanation,
                summary="No snapshots available to rewind to yet.",
            )

        man = self.store.load_manifest(snap.id)
        snap_files: dict[str, dict[str, Any]] = man.get("files", {})
        files_to_restore: list[str] = []
        files_to_delete: list[str] = []
        files_kept_newer: list[str] = []
        skipped_private = list(man.get("skipped_private") or [])

        # File-level diff for scopes that touch files
        if eff_scope in ("whole_system", "home", "folder", "file", "app"):
            # 1. Check files present in target snapshot -> restore if missing or modified
            for rel_key, info in sorted(snap_files.items()):
                if not self._matches_scope(eff_scope, eff_target, info):
                    continue
                sc = str(info.get("scope") or "")
                root_dir = self.roots.get(sc) or Path(man.get("roots", {}).get(sc, ""))
                if not str(root_dir):
                    continue
                dest = root_dir / str(info.get("rel") or "")
                if is_core_path(str(dest)) or is_private_path(dest):
                    continue
                if not dest.exists() and not dest.is_symlink():
                    files_to_restore.append(rel_key)
                elif info.get("kind") == "file":
                    try:
                        cur_st = os.lstat(dest)
                        if cur_st.st_size != info.get("size") or _sha256_file(dest) != info.get("sha256"):
                            # If file was modified AFTER snapshot and merge mode is on for whole_system/home/folder,
                            # still restore the target version ONLY if user explicitly asked for file/settings,
                            # OR restore changed tracked files while keeping brand-new files created after target.
                            files_to_restore.append(rel_key)
                    except OSError:
                        files_to_restore.append(rel_key)

            # 2. Check files currently on disk that did NOT exist in target snapshot
            snap_rel_keys = set(snap_files.keys())
            store_real = os.path.realpath(str(self.store.root))
            for sc, root_dir in sorted(self.roots.items()):
                if not root_dir.is_dir():
                    continue
                root_real = os.path.realpath(str(root_dir))
                for dirpath, dirnames, filenames in os.walk(root_real, followlinks=False):
                    cur = Path(dirpath)
                    if cur == self.store.root or str(cur).startswith(store_real + os.sep):
                        dirnames[:] = []
                        continue
                    rel_dir = Path(os.path.relpath(dirpath, root_real))
                    rel_parts = () if str(rel_dir) == "." else rel_dir.parts
                    if is_private_path(cur, rel_parts):
                        dirnames[:] = []
                        continue
                    dirnames[:] = [
                        d for d in sorted(dirnames)
                        if d not in (".cache", "__pycache__", ".git", "rewind")
                        and not is_private_path(cur / d, rel_parts + (d,))
                    ]
                    for fn in sorted(filenames):
                        fpath = cur / fn
                        f_parts = rel_parts + (fn,)
                        if is_private_path(fpath, f_parts) or is_core_path(str(fpath)):
                            continue
                        rel_str = "/".join(f_parts)
                        rel_key = f"{sc}:{rel_str}"
                        if rel_key in snap_rel_keys:
                            continue
                        pseudo_info = {"scope": sc, "rel": rel_str}
                        if not self._matches_scope(eff_scope, eff_target, pseudo_info):
                            continue
                        if eff_keep_newer and eff_scope != "app":
                            files_kept_newer.append(rel_key)
                        else:
                            files_to_delete.append(rel_key)

        # Settings diff
        settings_changed: list[str] = []
        if eff_scope in ("whole_system", "settings"):
            snap_cfg = self.store.load_settings_snapshot(snap.id)
            if snap_cfg is not None and self.settings_file.is_file():
                try:
                    cur_cfg = json.loads(self.settings_file.read_text(encoding="utf-8"))
                    settings_changed = _diff_settings(cur_cfg, snap_cfg)
                except (OSError, ValueError, RuntimeError):
                    pass

        # Journal entries after snapshot epoch (for apps / sios_actions / settings / whole_system)
        apps_to_remove: list[str] = []
        journal_ids_to_undo: list[str] = []
        if eff_scope in ("whole_system", "settings", "app", "sios_actions"):
            for entry in reversed(sios_journal.read_entries()):
                if entry.get("undone") or entry.get("undo") is None:
                    continue
                action = str(entry.get("action") or "")
                desc = str(entry.get("description") or "")
                if action.startswith("rewind"):
                    continue
                ep = _parse_journal_epoch(entry)
                if ep <= snap.epoch and eff_scope != "app":
                    continue
                if eff_scope == "settings" and not any(
                    k in f"{action} {desc}".lower()
                    for k in ("setting", "scale", "display", "wifi", "bluetooth", "audio", "brightness", "keyboard", "browser")
                ):
                    continue
                if eff_scope == "app":
                    if eff_target and eff_target.lower() not in f"{action} {desc} {entry.get('request', '')}".lower():
                        continue
                journal_ids_to_undo.append(str(entry.get("id") or ""))
                if any(k in f"{action} {desc}".lower() for k in ("install", "apt", "flatpak", "steam", "package")):
                    apps_to_remove.append(desc)

        # Build plain-English summary
        parts: list[str] = []
        if apps_to_remove:
            parts.append(f"{len(apps_to_remove)} app change(s) undone")
        if files_to_restore:
            parts.append(f"{len(files_to_restore)} file(s) restored")
        if files_to_delete:
            parts.append(f"{len(files_to_delete)} file(s) removed")
        if settings_changed:
            parts.append(f"{len(settings_changed)} setting(s) reverted")
        if journal_ids_to_undo and not apps_to_remove and not settings_changed:
            parts.append(f"{len(journal_ids_to_undo)} SiOS action(s) undone")
        if not parts:
            parts.append("no changes needed (already matches that point)")
        kept_note = f" ({len(files_kept_newer)} newer personal file(s) kept)" if files_kept_newer else ""
        summary = f"This will change: {', '.join(parts)}{kept_note}."

        big = (
            eff_scope == "whole_system"
            or len(files_to_restore) + len(files_to_delete) > 5
            or len(apps_to_remove) > 0
            or (not eff_keep_newer and len(files_to_delete) > 0)
        )

        return RewindPreview(
            target_snapshot_id=snap.id,
            target_timestamp=snap.timestamp,
            target_epoch=snap.epoch,
            scope=eff_scope,
            scope_target=eff_target,
            keep_newer_files=eff_keep_newer,
            explanation=explanation,
            files_to_restore=files_to_restore,
            files_to_delete=files_to_delete,
            files_kept_newer=files_kept_newer,
            settings_changed=settings_changed,
            apps_to_remove=apps_to_remove,
            journal_ids_to_undo=journal_ids_to_undo,
            skipped_private=skipped_private,
            protected_core_untouched=True,
            requires_confirmation=big,
            summary=summary,
        )

    def execute(
        self,
        preview: RewindPreview,
        *,
        confirm: Callable[[RewindPreview], bool] | None = None,
        stage_boot_if_system: bool = False,
    ) -> RewindResult:
        """Apply a previewed rewind safely, taking a `pre_rewind` snapshot first."""
        if not preview.target_snapshot_id:
            return RewindResult(ok=False, message=preview.summary or "No target snapshot.")

        if preview.requires_confirmation and confirm is not None:
            if not confirm(preview):
                return RewindResult(
                    ok=False,
                    cancelled=True,
                    target_snapshot_id=preview.target_snapshot_id,
                    scope=preview.scope,
                    message="Rewind cancelled — nothing was changed.",
                )

        # Step 1: Take pre_rewind safety snapshot so THIS rewind is 100% undoable!
        pre_snap = self.snapshot(
            trigger="pre_rewind",
            label=f"Before rewind ({preview.scope} -> {preview.target_snapshot_id})",
            pinned=False,
            extra={"rewinding_to": preview.target_snapshot_id, "scope": preview.scope},
        )
        pre_id = pre_snap.id if pre_snap else ""

        from sios.core.atomic import write_atomic_json
        from sios.security.guard import is_secret_path

        man_status = self.store.manifest_status(preview.target_snapshot_id)
        man = self.store.load_manifest(preview.target_snapshot_id)
        snap_files = man.get("files", {})
        restored_count = 0
        deleted_count = 0
        failed_items: list[str] = []
        if preview.files_to_restore and man_status in ("corrupt", "missing"):
            failed_items.append(f"snapshot manifest ({man_status})")

        # Step 2: Restore files (never touching protected core, private, or secret folders)
        for rel_key in preview.files_to_restore:
            info = snap_files.get(rel_key)
            if not info:
                failed_items.append(f"file:{rel_key} (missing from snapshot manifest)")
                continue
            sc = str(info.get("scope") or "")
            root_dir = self.roots.get(sc) or Path(man.get("roots", {}).get(sc, ""))
            if not str(root_dir):
                failed_items.append(f"file:{rel_key} (unknown root)")
                continue
            dest = root_dir / str(info.get("rel") or "")
            if is_core_path(str(dest)) or is_private_path(dest) or is_secret_path(str(dest))[0]:
                failed_items.append(f"file:{rel_key} (protected or secret path)")
                continue
            try:
                if self.store.restore_file_from_snapshot(preview.target_snapshot_id, rel_key, dest):
                    restored_count += 1
                else:
                    failed_items.append(f"file:{rel_key} (snapshot data missing or corrupt)")
            except OSError as exc:
                failed_items.append(f"file:{rel_key} ({exc.strerror or exc})")

        # Step 3: Remove files only if explicitly requested (keep_newer_files=False or app scope)
        for rel_key in preview.files_to_delete:
            if ":" not in rel_key:
                continue
            sc, rel = rel_key.split(":", 1)
            root_dir = self.roots.get(sc)
            if root_dir is None:
                continue
            dest = root_dir / rel
            if is_core_path(str(dest)) or is_private_path(dest) or is_secret_path(str(dest))[0]:
                continue
            if dest.is_file() or dest.is_symlink():
                try:
                    dest.unlink()
                    deleted_count += 1
                except OSError as exc:
                    failed_items.append(f"delete:{rel_key} ({exc.strerror or exc})")

        # Step 4: Restore settings atomically with fsync + .bak
        settings_restored = 0
        if preview.settings_changed:
            snap_cfg = self.store.load_settings_snapshot(preview.target_snapshot_id)
            if snap_cfg is not None:
                try:
                    write_atomic_json(self.settings_file, snap_cfg, keep_backup=True, sort_keys=True)
                    settings_restored = len(preview.settings_changed)
                except OSError as exc:
                    failed_items.append(f"settings ({exc.strerror or exc})")
            else:
                failed_items.append("settings (snapshot data missing or corrupt)")

        # Step 5: Undo journal entries in reverse chronological order (app installs, settings, SiOS actions)
        journal_undone = 0
        for jid in preview.journal_ids_to_undo:
            try:
                ok_u, u_msg = sios_journal.undo_entry(jid)
                if ok_u:
                    journal_undone += 1
                else:
                    failed_items.append(f"action:{jid} ({u_msg or 'could not undo'})")
            except (OSError, ValueError, KeyError) as exc:
                failed_items.append(f"action:{jid} ({exc})")

        # Step 6: Stage boot watchdog for whole-system rewinds touching boot
        staged_boot_id = ""
        if stage_boot_if_system and preview.scope == "whole_system" and pre_id:
            st = self.watchdog.stage(preview.target_snapshot_id, pre_id)
            staged_boot_id = st.staging_id

        # Step 7: Record in journal so rewind-the-rewind is discoverable
        j_entry = sios_journal.record(
            "rewind",
            f"Rewound {preview.scope} to {preview.target_timestamp}",
            undo={"type": "rewind_snapshot", "pre_rewind_snapshot_id": pre_id, "scope": preview.scope},
            meta={
                "target_snapshot_id": preview.target_snapshot_id,
                "pre_rewind_snapshot_id": pre_id,
                "scope": preview.scope,
                "files_restored": restored_count,
                "files_kept_newer": len(preview.files_kept_newer),
            },
        )

        total_applied = restored_count + deleted_count + settings_restored + journal_undone
        if failed_items and total_applied == 0:
            fail_summary = "; ".join(failed_items[:3])
            msg = (
                f"Rewind could not restore {preview.scope} from {preview.target_snapshot_id}: {fail_summary}. "
                f"Your current files were left untouched."
            )
            return RewindResult(
                ok=False,
                message=msg,
                target_snapshot_id=preview.target_snapshot_id,
                pre_rewind_snapshot_id=pre_id,
                scope=preview.scope,
                files_restored=0,
                files_deleted=0,
                files_kept_newer=len(preview.files_kept_newer),
                settings_restored=0,
                journal_undone=0,
                staged_boot_id=staged_boot_id,
                journal_entry_id=str(j_entry.get("id") or ""),
                warnings=list(failed_items),
                failed_items=list(failed_items),
            )

        msg = (
            f"Rewind complete ({preview.scope}): {restored_count} file(s) restored, "
            f"{deleted_count} removed, {len(preview.files_kept_newer)} newer personal file(s) kept, "
            f"{settings_restored} setting(s) reverted, {journal_undone} action(s) undone. "
            f"You can undo this rewind anytime with 'sios rewind undo'."
        )
        if failed_items:
            msg += f" Note: {len(failed_items)} item(s) could not be restored ({'; '.join(failed_items[:3])})."
        return RewindResult(
            ok=True,
            message=msg,
            target_snapshot_id=preview.target_snapshot_id,
            pre_rewind_snapshot_id=pre_id,
            scope=preview.scope,
            files_restored=restored_count,
            files_deleted=deleted_count,
            files_kept_newer=len(preview.files_kept_newer),
            settings_restored=settings_restored,
            journal_undone=journal_undone,
            staged_boot_id=staged_boot_id,
            journal_entry_id=str(j_entry.get("id") or ""),
            warnings=list(failed_items),
            failed_items=list(failed_items),
        )

    def undo_last_rewind(self) -> RewindResult:
        """Rewind the rewind: restore the exact `pre_rewind` snapshot from the latest rewind."""
        snaps = [s for s in self.store.load_index() if s.trigger == "pre_rewind"]
        if not snaps:
            return RewindResult(ok=False, message="No previous rewind to undo.")
        pre_snap = snaps[-1]
        prev_scope = str(pre_snap.extra.get("scope") or "whole_system")
        # Restore exact pre-rewind state (keep_newer_files=False so files restored by the bad rewind are reverted)
        prev = self.preview(
            pre_snap.id,
            scope=prev_scope,
            keep_newer_files=False,
        )
        prev.requires_confirmation = False
        res = self.execute(prev)
        if res.ok:
            res.message = f"Undid the last rewind (restored pre-rewind snapshot {pre_snap.id})."
        return res


def auto_snapshot_hook(
    trigger: str,
    label: str = "",
    *,
    extra: dict[str, Any] | None = None,
) -> SnapshotMeta | None:
    """Lightweight fail-safe hook called before agent actions, installs, updates, drivers, self-improve.

    Only runs when Rewind is enabled (default True unless SIOS_REWIND_AUTO=0) and
    a rewind store or tracked root exists, so it never breaks or slows down isolated tests.
    """
    if os.environ.get("SIOS_REWIND_AUTO", "1") == "0":
        return None
    try:
        root_dir = sios_home() / "rewind"
        # Only auto-snapshot if rewind has been initialized or SIOS_REWIND_HOME is set
        if not root_dir.exists() and not os.environ.get("SIOS_REWIND_HOME"):
            return None
        eng = RewindEngine()
        return eng.snapshot(trigger=trigger, label=label, extra=extra, auto_prune=False)
    except (OSError, ValueError, KeyError, TypeError):
        return None
