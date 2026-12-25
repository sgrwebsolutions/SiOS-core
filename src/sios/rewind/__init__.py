"""SiOS Rewind Anything — whole-PC time machine (ADR 0046)."""

from sios.rewind.engine import (
    RewindBootWatchdog,
    RewindEngine,
    RewindPreview,
    RewindResult,
    StagedBootRewind,
    auto_snapshot_hook,
)
from sios.rewind.retention import (
    PruneReport,
    RetentionPolicy,
    compute_disk_budget,
    prune_snapshots,
    select_retention_keepers,
)
from sios.rewind.store import (
    RewindStore,
    SnapshotMeta,
    detect_filesystem,
    is_private_path,
)
from sios.rewind.timeline import (
    ParsedRewindRequest,
    TimelineEvent,
    build_timeline,
    parse_rewind_request,
    resolve_target_snapshot,
)

__all__ = [
    "RewindStore",
    "SnapshotMeta",
    "detect_filesystem",
    "is_private_path",
    "RetentionPolicy",
    "PruneReport",
    "compute_disk_budget",
    "select_retention_keepers",
    "prune_snapshots",
    "TimelineEvent",
    "ParsedRewindRequest",
    "build_timeline",
    "parse_rewind_request",
    "resolve_target_snapshot",
    "RewindPreview",
    "RewindResult",
    "StagedBootRewind",
    "RewindBootWatchdog",
    "RewindEngine",
    "auto_snapshot_hook",
]
