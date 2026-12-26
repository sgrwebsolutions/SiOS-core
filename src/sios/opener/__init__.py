"""Open anything: find a way to open a file or get an app, by itself.

See docs/OPEN_ANYTHING.md.
"""

from sios.opener.ladder import HardenedOpenResult, hardened_open, inspect_wine_prefix, open_with, undo_hardened_open
from sios.opener.security import SafetyVerdict, build_sandbox_command, format_hexdump_preview, inspect_archive_safety, scan_file_safety

__all__ = [
    "HardenedOpenResult",
    "hardened_open",
    "inspect_wine_prefix",
    "open_with",
    "undo_hardened_open",
    "SafetyVerdict",
    "build_sandbox_command",
    "format_hexdump_preview",
    "inspect_archive_safety",
    "scan_file_safety",
]
