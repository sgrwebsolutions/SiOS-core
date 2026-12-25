"""100% Local File Intelligence & Everyday Organizer (ADR 0071)."""
from __future__ import annotations

from sios.files.index import LocalFileIndex, file_intelligence_receipt_section
from sios.files.organizer import (
    apply_batch_rename_by_date,
    apply_folder_cleanup,
    compress_folder_safe,
    deduplicate_to_trash,
    find_duplicates,
    plan_batch_rename_by_date,
    plan_folder_cleanup,
)

__all__ = [
    "LocalFileIndex",
    "file_intelligence_receipt_section",
    "plan_folder_cleanup",
    "apply_folder_cleanup",
    "find_duplicates",
    "deduplicate_to_trash",
    "plan_batch_rename_by_date",
    "apply_batch_rename_by_date",
    "compress_folder_safe",
]
