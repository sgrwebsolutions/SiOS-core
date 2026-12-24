"""Comfort-budget, bandwidth cap, and metered-connection gate for Ants P2P.

Ants must NEVER make the PC lag, overheat, or burn mobile data.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from typing import Callable

from sios.comfort.budget import compute, get_mode
from sios.comfort.sensors import Reading, sample
from sios.hive import settings

# Default outgoing P2P bandwidth limits (bytes/sec) per comfort mode.
BANDWIDTH_CAPS_BPS: dict[str, int] = {
    "quiet": 16 * 1024,      # 16 KB/s
    "balanced": 64 * 1024,   # 64 KB/s
    "turbo": 256 * 1024,     # 256 KB/s
}


def detect_metered_connection() -> bool:
    """Return True if NetworkManager reports the active connection is metered."""
    if not shutil.which("nmcli"):
        return False
    try:
        proc = subprocess.run(
            ["nmcli", "-t", "-f", "GENERAL.METERED", "dev", "show"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        out = (proc.stdout or "").lower()
        return "yes" in out
    except Exception:
        return False


class ComfortGate:
    """Decides whether Ants may run background sync and caps outgoing bandwidth."""

    def __init__(
        self,
        *,
        sensor_fn: Callable[[], Reading] | None = None,
        metered_fn: Callable[[], bool] | None = None,
        mode_fn: Callable[[], str] | None = None,
        bandwidth_cap_bps: int | None = None,
    ) -> None:
        self._sensor_fn = sensor_fn or sample
        self._metered_fn = metered_fn or detect_metered_connection
        self._mode_fn = mode_fn or get_mode
        self._override_cap = bandwidth_cap_bps
        self._bucket_bytes: float = float(self.bandwidth_cap_bps())
        self._last_refill: float = time.monotonic()

    def bandwidth_cap_bps(self) -> int:
        if self._override_cap is not None:
            return max(0, self._override_cap)
        mode = self._mode_fn()
        return BANDWIDTH_CAPS_BPS.get(mode, BANDWIDTH_CAPS_BPS["balanced"])

    def allow_background_sync(self, *, level: str | None = None, os_mode: str | None = None) -> tuple[bool, str]:
        """Return (allowed, reason) for background P2P gossip/DHT refresh/re-sandbox."""
        lvl = level if level is not None else settings.get_level()
        if lvl == "off":
            return False, "Ants is off"
        om = os_mode if os_mode is not None else settings.mode()
        if om == "local":
            return False, "SiOS is in offline local mode"
        if self._metered_fn():
            return False, "paused on metered connection"
        try:
            reading = self._sensor_fn()
            budget = compute(reading, self._mode_fn())
            if budget.memory_tight:
                return False, "paused while memory is tight"
            if not budget.background_allowed:
                why = ", ".join(budget.reasons) if budget.reasons else "comfort budget busy"
                return False, f"paused for comfort ({why})"
        except Exception:
            pass
        return True, "comfortable"

    def consume_bandwidth(self, nbytes: int, now: float | None = None) -> bool:
        """Token-bucket outgoing bandwidth limiter; returns True if bytes fit budget."""
        cap = self.bandwidth_cap_bps()
        if cap <= 0:
            return False
        t = time.monotonic() if now is None else now
        elapsed = max(0.0, t - self._last_refill)
        burst = float(max(cap * 2, 64 * 1024))
        self._bucket_bytes = min(burst, self._bucket_bytes + elapsed * cap)
        self._last_refill = t
        if self._bucket_bytes >= nbytes:
            self._bucket_bytes -= nbytes
            return True
        return False

    def status(self, *, level: str | None = None, os_mode: str | None = None) -> dict[str, object]:
        ok, reason = self.allow_background_sync(level=level, os_mode=os_mode)
        return {
            "background_allowed": ok,
            "reason": reason,
            "metered": bool(self._metered_fn()),
            "comfort_mode": self._mode_fn(),
            "bandwidth_cap_bps": self.bandwidth_cap_bps(),
        }
