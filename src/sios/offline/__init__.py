"""SiOS Weeks Offline, Then Catch Up (ADR 0050)."""

from sios.offline.catchup import CatchupReport, CatchupUpdateItem, run_catchup, verify_catchup_tuf
from sios.offline.config import (
    ConnectionProfile,
    OfflineReadinessPlan,
    OfflineSettings,
    ReadinessItem,
    classify_connection,
    load_offline_settings,
    prepare_offline_plan,
    save_offline_settings,
)
from sios.offline.delta import (
    ResumableTransferServer,
    TransferResult,
    apply_chunked_delta,
    compute_chunked_delta,
    resumable_download,
)
from sios.offline.lan_cache import LanCachePeerServer, LanPeer, fetch_from_lan_peers
from sios.offline.queue import OfflineGoalQueue, QueuedTask

__all__ = [
    "ConnectionProfile", "OfflineReadinessPlan", "OfflineSettings", "ReadinessItem",
    "classify_connection", "load_offline_settings", "save_offline_settings", "prepare_offline_plan",
    "OfflineGoalQueue", "QueuedTask",
    "compute_chunked_delta", "apply_chunked_delta", "ResumableTransferServer", "TransferResult", "resumable_download",
    "LanPeer", "LanCachePeerServer", "fetch_from_lan_peers",
    "CatchupUpdateItem", "CatchupReport", "verify_catchup_tuf", "run_catchup",
]
