"""Smart retention & adaptive disk budget for SiOS Rewind Anything.

Retention policy (default):
- Hourly: 1 snapshot per hour for the last 24 hours
- Daily:  1 snapshot per day for the last 14 days (2 weeks)
- Weekly: 1 snapshot per week for the last 60 days (~2 months)

Disk budget adapts automatically to free disk space so Rewind NEVER fills the
disk, even on a weak PC with a small SSD.
"""

from __future__ import annotations

import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.rewind.store import RewindStore, SnapshotMeta


@dataclass
class RetentionPolicy:
    hourly_hours: int = 24
    daily_days: int = 14
    weekly_days: int = 60
    keep_recent_actions: int = 12
    budget_fraction_of_free: float = 0.15
    min_free_floor_bytes: int = 256 * 1024 * 1024  # 256 MB safety floor
    max_budget_bytes: int = 10 * 1024 * 1024 * 1024  # 10 GB cap
    min_budget_bytes: int = 64 * 1024 * 1024  # 64 MB minimum budget


@dataclass
class PruneReport:
    kept_ids: list[str]
    deleted_ids: list[str]
    blobs_removed: int
    bytes_freed: int
    store_bytes_after: int
    budget_bytes: int
    free_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "kept": len(self.kept_ids),
            "deleted": len(self.deleted_ids),
            "deleted_ids": self.deleted_ids,
            "blobs_removed": self.blobs_removed,
            "bytes_freed": self.bytes_freed,
            "store_bytes_after": self.store_bytes_after,
            "budget_bytes": self.budget_bytes,
            "free_bytes": self.free_bytes,
        }


def compute_disk_budget(
    path: Path,
    policy: RetentionPolicy | None = None,
    *,
    override_budget_bytes: int | None = None,
) -> tuple[int, int, bool]:
    """Return (budget_bytes, free_bytes, has_headroom)."""
    pol = policy or RetentionPolicy()
    usage = shutil.disk_usage(path)
    free = int(usage.free)
    floor = min(pol.min_free_floor_bytes, max(4 * 1024 * 1024, int(usage.total * 0.10)))
    if override_budget_bytes is not None:
        return override_budget_bytes, free, free > floor
    usable_free = max(0, free - floor)
    adaptive = int(usable_free * pol.budget_fraction_of_free)
    budget = min(pol.max_budget_bytes, max(pol.min_budget_bytes, adaptive)) if usable_free > 0 else 0
    return budget, free, usable_free > 0


def select_retention_keepers(
    snaps: list[SnapshotMeta],
    *,
    now_epoch: float | None = None,
    policy: RetentionPolicy | None = None,
) -> set[str]:
    """Return the set of snapshot IDs that satisfy the hourly/daily/weekly policy."""
    if not snaps:
        return set()
    pol = policy or RetentionPolicy()
    now = float(now_epoch) if now_epoch is not None else time.time()
    ordered = sorted(snaps, key=lambda s: s.epoch, reverse=True)

    keep: set[str] = set()
    # Always keep the newest snapshot and any pinned or pre_rewind safety snapshots
    keep.add(ordered[0].id)
    for s in ordered:
        if s.pinned or s.trigger == "pre_rewind":
            keep.add(s.id)

    # Keep the most recent N pre-action/manual snapshots inside the last 24h
    recent_actions = 0
    for s in ordered:
        if now - s.epoch <= pol.hourly_hours * 3600 and s.trigger in (
            "pre_action",
            "pre_install",
            "pre_update",
            "pre_self_improve",
            "pre_driver",
            "manual",
        ):
            if recent_actions < pol.keep_recent_actions:
                keep.add(s.id)
                recent_actions += 1

    hourly_buckets: set[str] = set()
    daily_buckets: set[str] = set()
    weekly_buckets: set[str] = set()

    for s in ordered:
        age = max(0.0, now - s.epoch)
        dt = datetime.fromtimestamp(s.epoch, tz=timezone.utc)
        if age <= pol.hourly_hours * 3600:
            key = dt.strftime("%Y-%m-%d-%H")
            if key not in hourly_buckets:
                hourly_buckets.add(key)
                keep.add(s.id)
        elif age <= pol.daily_days * 86400:
            key = dt.strftime("%Y-%m-%d")
            if key not in daily_buckets:
                daily_buckets.add(key)
                keep.add(s.id)
        elif age <= pol.weekly_days * 86400:
            iso_year, iso_week, _ = dt.isocalendar()
            key = f"{iso_year}-W{iso_week:02d}"
            if key not in weekly_buckets:
                weekly_buckets.add(key)
                keep.add(s.id)
    return keep


def prune_snapshots(
    store: RewindStore,
    *,
    policy: RetentionPolicy | None = None,
    now_epoch: float | None = None,
    override_budget_bytes: int | None = None,
) -> PruneReport:
    """Apply time-based retention AND enforce the adaptive disk budget."""
    pol = policy or RetentionPolicy()
    snaps = store.load_index()
    keep_ids = select_retention_keepers(snaps, now_epoch=now_epoch, policy=pol)
    deleted: list[str] = []

    # Pass 1: time-based retention
    for s in snaps:
        if s.id not in keep_ids:
            if store.delete_snapshot(s.id):
                deleted.append(s.id)

    blobs_removed, bytes_freed = store.garbage_collect()
    budget, free, _ = compute_disk_budget(store.root, pol, override_budget_bytes=override_budget_bytes)

    # Pass 2: disk-budget enforcement — drop oldest unpinned snapshots until under budget
    used = store.store_bytes()
    if budget > 0 and used > budget:
        remaining = sorted(store.load_index(), key=lambda s: s.epoch)
        # Never delete the single latest snapshot
        latest_id = remaining[-1].id if remaining else ""
        for s in remaining:
            if used <= budget:
                break
            if s.id == latest_id or s.pinned:
                continue
            if store.delete_snapshot(s.id):
                deleted.append(s.id)
                b_rm, b_fr = store.garbage_collect()
                blobs_removed += b_rm
                bytes_freed += b_fr
                used = store.store_bytes()

    kept_final = [s.id for s in store.load_index()]
    return PruneReport(
        kept_ids=kept_final,
        deleted_ids=deleted,
        blobs_removed=blobs_removed,
        bytes_freed=bytes_freed,
        store_bytes_after=store.store_bytes(),
        budget_bytes=budget,
        free_bytes=free,
    )
