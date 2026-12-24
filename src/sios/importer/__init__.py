"""Optional Old-OS File Import for SiOS (ADR 0027).

Never mandatory: offered once at first boot when installed alongside another OS
("Yes" / "Not now" / "Never"), and always available later in Settings or chat.
Read-only mount, copy-only (never move), size heads-up, resumable, full undo.
"""

from sios.importer.bookmarks import BookmarkEntry, collect_bookmarks, export_bookmarks_html
from sios.importer.detect import OldOSPartition, detect_old_os_partitions, find_user_homes, mount_readonly, unmount_readonly
from sios.importer.state import FIRST_BOOT_OPTIONS, ImportOffer, get_first_boot_offer, record_offer_response
from sios.importer.transfer import (
    DEFAULT_CATEGORIES,
    ImportResult,
    SizeHeadsUp,
    estimate_import_size,
    run_file_import,
    undo_file_import,
)

__all__ = [
    "BookmarkEntry",
    "DEFAULT_CATEGORIES",
    "FIRST_BOOT_OPTIONS",
    "ImportOffer",
    "ImportResult",
    "OldOSPartition",
    "SizeHeadsUp",
    "collect_bookmarks",
    "detect_old_os_partitions",
    "estimate_import_size",
    "export_bookmarks_html",
    "find_user_homes",
    "get_first_boot_offer",
    "mount_readonly",
    "record_offer_response",
    "run_file_import",
    "undo_file_import",
    "unmount_readonly",
]
