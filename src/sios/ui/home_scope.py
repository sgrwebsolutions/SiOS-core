"""One process-wide lock for temporarily binding SIOS_HOME (ADR 0098).

The Control Center loads several cards in parallel, and each card's API binds
SIOS_HOME to the shell base dir while it reads state. Separate per-module locks
did not exclude each other, so one request could restore SIOS_HOME while another
was still reading, and that reader then saw a different home. Every module that
binds SIOS_HOME shares this single re-entrant lock instead.
"""

from __future__ import annotations

import threading

HOME_LOCK = threading.RLock()
