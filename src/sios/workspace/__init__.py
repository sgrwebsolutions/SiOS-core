"""Secret-safe local clipboard, named workspaces, focus/gaming modes, and local automations (ADR 0072)."""

from sios.workspace.automations import (
    ALLOWED_ACTIONS,
    AutomationEngine,
    AutomationRule,
    compile_plain_language_rule,
)
from sios.workspace.clipboard import ClipboardStore, is_secret_text
from sios.workspace.modes import ModeController, WorkspaceStore

__all__ = [
    "ALLOWED_ACTIONS",
    "AutomationEngine",
    "AutomationRule",
    "ClipboardStore",
    "ModeController",
    "WorkspaceStore",
    "compile_plain_language_rule",
    "is_secret_text",
]
