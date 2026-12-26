"""Protected SiOS core.

Modules in this package are the recovery path: boot-adjacent helpers,
rollback, and the minimal chat loop. The improvement loop must never
modify this package. See sios.protected.
"""

from sios.core.preview import (
    ActionPreview,
    ApplyPreviewResult,
    FileDiffEntry,
    PlannedFileOp,
    apply_preview,
    build_file_preview,
)

__all__ = [
    "ActionPreview",
    "ApplyPreviewResult",
    "FileDiffEntry",
    "PlannedFileOp",
    "apply_preview",
    "build_file_preview",
]
