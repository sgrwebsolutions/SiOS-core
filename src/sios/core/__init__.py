"""Protected SiOS core.

Modules in this package are the recovery path: boot-adjacent helpers,
rollback, and the minimal chat loop. The improvement loop must never
modify this package. See sios.protected.

The preview helpers are exported lazily (PEP 562) so importing a single
core submodule, such as the long-lived nearby service, does not pay for
the preview, security broker and HTTP client imports (ADR 0200).
"""

from typing import Any

_PREVIEW_EXPORTS = frozenset({
    "ActionPreview",
    "ApplyPreviewResult",
    "FileDiffEntry",
    "PlannedFileOp",
    "apply_preview",
    "build_file_preview",
})

__all__ = [
    "ActionPreview",
    "ApplyPreviewResult",
    "FileDiffEntry",
    "PlannedFileOp",
    "apply_preview",
    "build_file_preview",
]


def __getattr__(name: str) -> Any:
    if name in _PREVIEW_EXPORTS:
        from sios.core import preview

        value = getattr(preview, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module 'sios.core' has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _PREVIEW_EXPORTS)
