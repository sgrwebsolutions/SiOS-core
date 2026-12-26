"""Apply, Watchdog auto-rollback, one-command rollback, and opt-in Ants sharing."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import shutil
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from sios.paths import ensure_home, project_root, sios_home
from sios.self_improve.guard import check_all_targets, check_tuning_keys
from sios.self_improve.journal import (
    JournalEntry,
    append_journal,
    load_improve_settings,
    read_journal,
)
from sios.self_improve.measure import MeasureReport
from sios.self_improve.propose import ImprovementCandidate


@dataclass
class ApplyOutcome:
    applied: bool
    auto_rolled_back: bool
    snapshot_id: str | None
    reason: str
    shared_via_ants: bool = False
    what_changed: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _snapshots_dir() -> Path:
    ensure_home()
    d = sios_home() / "snapshots"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _resolve_target(target: str, root: Path) -> Path:
    p = Path(target).expanduser()
    return p.resolve() if p.is_absolute() else (root / p).resolve()


def create_atomic_snapshot(
    targets: list[Path],
    snapshot_id: str,
    *,
    btrfs_top: Path | None = None,
) -> Path:
    """Backup every target file byte-for-byte before modifying the live system."""
    snap_dir = _snapshots_dir() / snapshot_id
    snap_dir.mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, Any]] = []
    for idx, path in enumerate(targets):
        rec: dict[str, Any] = {"path": str(path), "existed": path.is_file(), "backup": None}
        if path.is_file():
            bname = f"file_{idx}.bak"
            shutil.copy2(path, snap_dir / bname)
            rec["backup"] = bname
        entries.append(rec)

    btrfs_snap_name = None
    if btrfs_top is not None:
        try:
            from sios.install.snapshots import create_snapshot

            snap = create_snapshot(btrfs_top, label=snapshot_id, reason="self-improvement pre-apply")
            btrfs_snap_name = snap.name
        except Exception:
            btrfs_snap_name = None

    manifest = {
        "snapshot_id": snapshot_id,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "files": entries,
        "btrfs_snapshot": btrfs_snap_name,
    }
    (snap_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return snap_dir


def restore_atomic_snapshot(snapshot_id: str) -> tuple[bool, str]:
    """Restore every file recorded in snapshot_id (and remove newly created files)."""
    snap_dir = _snapshots_dir() / snapshot_id
    manifest_path = snap_dir / "manifest.json"
    if not manifest_path.is_file():
        return False, f"Snapshot {snapshot_id} not found."
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    restored = 0
    for rec in manifest.get("files", []):
        target = Path(rec["path"])
        if rec.get("existed") and rec.get("backup"):
            backup = snap_dir / rec["backup"]
            if backup.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp = target.with_name(target.name + ".sios-restore.tmp")
                shutil.copy2(backup, tmp)
                os.replace(tmp, target)
                restored += 1
        else:
            if target.exists():
                target.unlink()
                restored += 1
    return True, f"Restored {restored} file(s) from snapshot {snapshot_id}."


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".sios-apply.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def watchdog_health_check(
    candidate: ImprovementCandidate,
    *,
    extra_health_check: Callable[[], tuple[bool, str]] | None = None,
) -> tuple[bool, str]:
    """Post-apply health watchdog: verifies core chat/voice/recovery and candidate probes."""
    core_modules = (
        "sios.protected",
        "sios.agent",
        "sios.cli",
        "sios.core.recovery",
        "sios.voice.config",
    )
    for mod in core_modules:
        try:
            importlib.import_module(mod)
        except Exception as exc:
            return False, f"Core health check failed importing {mod}: {exc}"

    # Boot + chat canary: verify protected boot/chat guards intact and chat responds
    try:
        from sios.protected import is_core_path, is_system_protected

        if not is_system_protected("/boot/grub/grub.cfg"):
            return False, "Boot canary failed: /boot/grub/grub.cfg is not protected"
        if not is_core_path(project_root() / "src/sios/agent.py", root=project_root()):
            return False, "Chat canary failed: src/sios/agent.py is not protected"
    except Exception as exc:
        return False, f"Boot canary raised: {exc}"

    try:
        from sios.agent import Agent
        from sios.llm import MockLLM

        canary_turn = Agent(backend=MockLLM()).handle("what did you improve this week?")
        if not (canary_turn and isinstance(canary_turn.reply, str) and canary_turn.reply.strip()):
            return False, "Chat canary failed: empty reply"
    except Exception as exc:
        return False, f"Chat canary raised: {exc}"

    if candidate.post_apply_probe is not None:
        try:
            ok, msg = candidate.post_apply_probe()
            if not ok:
                return False, f"Post-apply candidate probe failed: {msg}"
        except Exception as exc:
            return False, f"Post-apply candidate probe raised: {exc}"

    if extra_health_check is not None:
        try:
            ok, msg = extra_health_check()
            if not ok:
                return False, f"Watchdog health check failed: {msg}"
        except Exception as exc:
            return False, f"Watchdog health check raised: {exc}"

    return True, "All post-apply health checks passed."


def share_improvement_via_ants(
    candidate: ImprovementCandidate,
    report: MeasureReport,
) -> tuple[bool, str]:
    """Opt-in sharing of an accepted improvement via Ants privacy schema + PrivacyLedger."""
    settings = load_improve_settings()
    if not settings.share_via_ants:
        return False, "share_via_ants is off"
    try:
        from sios.ants.ledger import PrivacyLedger
        from sios.ants.schema import make_wire_message, validate_wire_message
        from sios.ants import settings as ants_settings
        from sios.ants.packet import Signer, canonical, make_packet, packet_id
        from sios.ants.scrub import injection_findings, privacy_findings

        if ants_settings.get_level() != "full":
            return False, "Ants level is not full"

        body = {
            "kind": candidate.kind,
            "title": candidate.title[:120],
            "metric_name": report.metric_name,
            "baseline": round(report.baseline.median, 4),
            "candidate": round(report.candidate.median, 4),
            "trials": report.trials,
            "tuning_patch": candidate.tuning_patch if candidate.tuning_patch else {},
        }
        if privacy_findings(body) or injection_findings(body):
            return False, "Blocked by Ants privacy/injection scrubber"

        signer = Signer.generate()
        pkt = make_packet(signer, "improvement", "mid", body)
        pid = packet_id(pkt)
        if not pid or len(pid) != 64:
            pid = hashlib.sha256(canonical(pkt)).hexdigest()

        wire_msg = make_wire_message(
            signer,
            "STORE",
            {
                "key": pid,
                "packet_type": "improvement",
                "tier": "mid",
                "provider_port": 47770,
            },
        )
        ok_w, why_w = validate_wire_message(wire_msg)
        if not ok_w:
            return False, f"Ants wire schema rejected: {why_w}"

        wire_bytes = canonical(wire_msg)
        PrivacyLedger().record_outgoing(wire_msg, wire_bytes, dest="ants-mesh:self-improve")
        return True, f"Shared via Ants (packet {pid[:12]}) and recorded in PrivacyLedger."
    except Exception as exc:
        return False, f"Ants share skipped: {exc}"


def apply_candidate_with_watchdog(
    candidate: ImprovementCandidate,
    report: MeasureReport,
    *,
    root: Path | None = None,
    home: Path | None = None,
    extra_health_check: Callable[[], tuple[bool, str]] | None = None,
    btrfs_top: Path | None = None,
) -> ApplyOutcome:
    """Atomically snapshot, apply candidate, run watchdog, and auto-rollback on failure."""
    root_p = (root or project_root()).resolve()
    home_p = (home or sios_home()).resolve()

    # Final guard check right before any write
    writes: list[tuple[Path, str]] = []
    changed_desc: list[str] = []

    if candidate.files:
        ok_t, why_t = check_all_targets(candidate.files.keys(), root=root_p, home=home_p)
        if not ok_t:
            return ApplyOutcome(False, False, None, f"Blocked by guard: {why_t}")
        for raw_target, content in candidate.files.items():
            resolved = _resolve_target(raw_target, root_p)
            writes.append((resolved, content))
            changed_desc.append(raw_target)

    if candidate.tuning_patch:
        ok_k, why_k = check_tuning_keys(candidate.tuning_patch)
        if not ok_k:
            return ApplyOutcome(False, False, None, f"Blocked by tuning allowlist: {why_k}")
        tuning_file = (home_p / "tuning.json").resolve()
        cur: dict[str, Any] = {}
        if tuning_file.is_file():
            try:
                cur = json.loads(tuning_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                cur = {}
        cur.update(candidate.tuning_patch)
        writes.append((tuning_file, json.dumps(cur, indent=2, sort_keys=True) + "\n"))
        changed_desc.append("tuning.json(" + ", ".join(f"{k}={v}" for k, v in candidate.tuning_patch.items()) + ")")

    if not writes:
        return ApplyOutcome(False, False, None, "Candidate has no concrete changes to apply.")

    # Record a read-only Preview-Before-Doing unified diff audit entry before mutating disk
    preview_id = ""
    preview_summary = ""
    preview_diffs: list[dict[str, Any]] = []
    try:
        from sios.core.preview import PlannedFileOp, build_file_preview

        planned_ops = [
            PlannedFileOp(
                op="modify" if dest.exists() else "create",
                path=str(dest),
                new_content=content,
                reason=f"self_improve:{candidate.id}",
            )
            for dest, content in writes
        ]
        action_preview = build_file_preview(
            planned_ops,
            title=f"Self-improve: {candidate.title[:80]}",
            rewind_base_dir=home_p,
        )
        preview_id = action_preview.preview_id
        preview_summary = action_preview.summary
        preview_diffs = [
            {"path": e.path, "op": e.op, "byte_delta": e.byte_delta, "unified_diff": e.unified_diff}
            for e in action_preview.entries
        ]
        preview_log = home_p / "improve" / "previews.jsonl"
        preview_log.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "candidate_id": candidate.id,
            "preview": action_preview.to_dict(),
        }
        with open(preview_log, "a", encoding="utf-8") as pfh:
            pfh.write(json.dumps(record, sort_keys=True) + "\n")
    except (ImportError, OSError, ValueError):
        pass

    snap_id = f"imp-{candidate.id}-{datetime.now(timezone.utc).strftime('%H%M%S%f')[:10]}"
    create_atomic_snapshot([p for p, _ in writes], snap_id, btrfs_top=btrfs_top)

    # Atomic apply
    try:
        for dest, content in writes:
            _atomic_write_text(dest, content)
    except Exception as exc:
        restore_atomic_snapshot(snap_id)
        return ApplyOutcome(False, True, snap_id, f"Write failed ({exc}); rolled back snapshot {snap_id}.")

    # Watchdog post-apply health check
    healthy, health_msg = watchdog_health_check(candidate, extra_health_check=extra_health_check)
    if not healthy:
        rb_ok, rb_msg = restore_atomic_snapshot(snap_id)
        return ApplyOutcome(
            applied=False,
            auto_rolled_back=True,
            snapshot_id=snap_id,
            reason=f"{health_msg}. Auto-rollback: {rb_msg}",
            what_changed=", ".join(changed_desc),
            details={"rollback_ok": rb_ok, "health_msg": health_msg},
        )

    # Record a lightweight Rewind checkpoint so the improvement appears in Rewind
    rewind_snap_id = ""
    try:
        from sios.rewind.store import RewindStore

        rw_roots: dict[str, Path] = {}
        for scope_name, rel_dir in (("improve", "improve"), ("recipes", "recipes/learned")):
            d = home_p / rel_dir
            d.mkdir(parents=True, exist_ok=True)
            rw_roots[scope_name] = d
        rw_meta = RewindStore(home_p / "rewind").create_snapshot(
            rw_roots,
            trigger="self_improve",
            label=f"Self-improve: {candidate.title[:60]}",
            extra={"candidate_id": candidate.id, "snapshot_id": snap_id},
        )
        rewind_snap_id = rw_meta.id
    except Exception:
        rewind_snap_id = ""

    # Optional opt-in Ants sharing
    shared, share_msg = share_improvement_via_ants(candidate, report)

    return ApplyOutcome(
        applied=True,
        auto_rolled_back=False,
        snapshot_id=snap_id,
        reason=health_msg,
        shared_via_ants=shared,
        what_changed=", ".join(changed_desc),
        details={
            "ants_share": share_msg,
            "rewind_snapshot_id": rewind_snap_id,
            "preview_id": preview_id,
            "preview_summary": preview_summary,
            "preview_diffs": preview_diffs,
        },
    )


def rollback_last_improvement(*, lang: str = "en") -> tuple[bool, str]:
    """One-command rollback of the most recently applied self-improvement."""
    try:
        from sios.rewind.engine import auto_snapshot_hook
        auto_snapshot_hook("pre_self_improve_rollback", label="Before self-improve rollback")
    except Exception:
        pass
    entries = read_journal(limit=100)
    rolled_ids = {e.snapshot_id for e in entries if e.decision in {"rolled_back", "auto_rolled_back"} and e.snapshot_id}
    target: JournalEntry | None = None
    for e in reversed(entries):
        if e.decision == "applied" and e.snapshot_id and e.snapshot_id not in rolled_ids:
            target = e
            break

    if target is None or not target.snapshot_id:
        if lang == "fr":
            return False, "Il n'y a aucune amélioration appliquée à annuler."
        if lang == "ru":
            return False, "Нет применённых улучшений для отката."
        return False, "There is no applied self-improvement to undo."

    ok, msg = restore_atomic_snapshot(target.snapshot_id)
    if not ok:
        return False, msg

    append_journal(
        JournalEntry(
            id=f"undo-{target.id}",
            timestamp=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            kind=target.kind,
            title=f"Undid: {target.title}",
            why="Requested by user",
            what_changed=target.what_changed,
            decision="rolled_back",
            reason=msg,
            snapshot_id=target.snapshot_id,
            source="user-undo",
        )
    )
    if lang == "fr":
        return True, f"Dernière amélioration annulée (« {target.title} »). {msg}"
    if lang == "ru":
        return True, f"Последнее улучшение отменено («{target.title}»). {msg}"
    return True, f"Undid last improvement ({target.title}). {msg}"
