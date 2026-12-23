"""Minimal recovery helpers that must keep working after a bad change."""

from __future__ import annotations

from sios.improve import rollback_last
from sios.paths import ensure_home


def recover() -> str:
    """Restore the last snapshot and confirm the chat entry point still imports."""
    ensure_home()
    restored = rollback_last()
    # Import the chat stack after rollback so a broken agent module is noticed.
    from sios.agent import Agent  # noqa: F401
    from sios.cli import main  # noqa: F401

    if restored:
        return "SiOS recovered the previous version. You can keep talking to me."
    return "Nothing to roll back. SiOS is still able to talk with you."
