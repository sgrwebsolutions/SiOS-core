"""Fail-closed global hold-to-talk monitor for the SiOS session (Upgrade 98 / ADR 0174).

Design guarantees:
- Configurable allow-listed key only (no arbitrary key/command injection).
- Zero keylogging: every event whose keycode != configured key is discarded immediately.
- Fail-closed: inactive when disabled, when screen is locked, when suspended, or when
  no readable input backend is available (never uses sudo or escalates privileges).
- Cancels any active hold-to-talk capture immediately on screen lock, suspend, or disable
  (never submits a partial utterance on forced lock-release).
"""

from __future__ import annotations

import os
import select
import struct
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass(frozen=True)
class GlobalHTTKeySpec:
    """Allow-listed global hold-to-talk key definition."""

    id: str
    evdev_code: int
    xkb_key: str
    label: str


# Explicit allow-list of non-intrusive hold-to-talk keys.
GLOBAL_HTT_KEYS: dict[str, GlobalHTTKeySpec] = {
    "RightAlt": GlobalHTTKeySpec("RightAlt", 100, "Alt_R", "Right Alt"),
    "RightCtrl": GlobalHTTKeySpec("RightCtrl", 97, "Control_R", "Right Ctrl"),
    "F8": GlobalHTTKeySpec("F8", 66, "F8", "F8"),
    "F9": GlobalHTTKeySpec("F9", 67, "F9", "F9"),
    "Pause": GlobalHTTKeySpec("Pause", 119, "Pause", "Pause"),
    "ScrollLock": GlobalHTTKeySpec("ScrollLock", 70, "Scroll_Lock", "Scroll Lock"),
}

DEFAULT_GLOBAL_HTT_KEY = "RightAlt"

# Linux input_event struct on 64-bit: (tv_sec: q, tv_usec: q, type: H, code: H, value: i) = 24 bytes
_EVDEV_FMT = "llHHi"
_EVDEV_SIZE = struct.calcsize(_EVDEV_FMT)
_EV_KEY = 1


def is_valid_global_htt_key(key: Any) -> bool:
    return isinstance(key, str) and key.strip() in GLOBAL_HTT_KEYS


def normalize_global_htt_key(key: Any) -> str:
    if isinstance(key, str):
        cleaned = key.strip()
        if cleaned in GLOBAL_HTT_KEYS:
            return cleaned
    return DEFAULT_GLOBAL_HTT_KEY


def global_htt_key_choices() -> list[dict[str, str]]:
    return [{"id": spec.id, "label": spec.label, "xkb_key": spec.xkb_key} for spec in GLOBAL_HTT_KEYS.values()]


def discover_readable_keyboard_devices(input_dir: Path = Path("/dev/input")) -> list[Path]:
    """Return readable /dev/input/event* paths without escalating privileges."""
    if not input_dir.is_dir():
        return []
    found: list[Path] = []
    try:
        for entry in sorted(input_dir.glob("event*")):
            if os.access(entry, os.R_OK):
                found.append(entry)
    except OSError:
        return []
    return found


class GlobalHoldToTalkMonitor:
    """Fail-closed session-wide hold-to-talk key monitor.

    Supports both:
    - Direct Linux evdev reading when /dev/input/event* is readable by the user.
    - Compositor IPC events (labwc onRelease keybind -> inject_press / inject_release).
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        key: str = DEFAULT_GLOBAL_HTT_KEY,
        on_press: Callable[[], None] | None = None,
        on_release: Callable[[], None] | None = None,
        on_cancel: Callable[[], None] | None = None,
        min_hold_s: float = 0.08,
        input_dir: Path = Path("/dev/input"),
    ) -> None:
        self._lock = threading.Lock()
        self._enabled = bool(enabled)
        self._key = normalize_global_htt_key(key)
        self._on_press = on_press
        self._on_release = on_release
        self._on_cancel = on_cancel
        self._min_hold_s = max(0.0, float(min_hold_s))
        self._input_dir = input_dir

        self._screen_locked = False
        self._suspended = False
        self._holding = False
        self._hold_started_at: float = 0.0
        self._running = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._backend = "ipc_only"
        self._status_text = self._compute_status_text()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def key(self) -> str:
        return self._key

    @property
    def key_spec(self) -> GlobalHTTKeySpec:
        return GLOBAL_HTT_KEYS[self._key]

    @property
    def holding(self) -> bool:
        return self._holding

    @property
    def screen_locked(self) -> bool:
        return self._screen_locked

    @property
    def suspended(self) -> bool:
        return self._suspended

    @property
    def paused(self) -> bool:
        return self._screen_locked or self._suspended or (not self._enabled)

    @property
    def backend(self) -> str:
        return self._backend

    @property
    def status_text(self) -> str:
        return self._status_text

    def _compute_status_text(self) -> str:
        if not self._enabled:
            return "Global hold-to-talk off"
        if self._screen_locked:
            return "Global hold-to-talk paused (screen locked)"
        if self._suspended:
            return "Global hold-to-talk paused (suspended)"
        label = GLOBAL_HTT_KEYS[self._key].label
        if self._holding:
            return f"Listening (holding {label})…"
        return f"Hold {label} anywhere to talk"

    def start(self) -> bool:
        """Start evdev reader thread if enabled, unlocked, and readable devices exist.

        Fail-closed: returns False if disabled, locked, suspended, or no evdev device
        is readable (IPC press/release still works when enabled and unlocked).
        """
        with self._lock:
            if not self._enabled or self._screen_locked or self._suspended:
                self._status_text = self._compute_status_text()
                return False
            if self._running:
                return True
            devices = discover_readable_keyboard_devices(self._input_dir)
            if not devices:
                self._backend = "ipc_only"
                self._status_text = self._compute_status_text()
                return False
            self._backend = "evdev"
            self._stop_event.clear()
            self._running = True
            self._status_text = self._compute_status_text()
            self._thread = threading.Thread(
                target=self._evdev_loop,
                args=(devices,),
                name="sios-global-htt",
                daemon=True,
            )
            self._thread.start()
            return True

    def stop(self) -> None:
        """Stop evdev reader thread and cancel any active hold."""
        cancel_cb: Callable[[], None] | None = None
        thread: threading.Thread | None = None
        with self._lock:
            if self._holding:
                self._holding = False
                self._hold_started_at = 0.0
                cancel_cb = self._on_cancel
            self._stop_event.set()
            self._running = False
            thread = self._thread
            self._thread = None
            self._status_text = self._compute_status_text()
        if thread is not None and thread.is_alive():
            thread.join(timeout=0.5)
        if cancel_cb is not None:
            cancel_cb()

    def set_enabled(self, enabled: bool) -> bool:
        """Enable or disable global hold-to-talk (fail-closed on disable)."""
        want = bool(enabled)
        if not want:
            with self._lock:
                self._enabled = False
            self.stop()
            return False
        with self._lock:
            self._enabled = True
            self._status_text = self._compute_status_text()
        if not self._screen_locked and not self._suspended:
            self.start()
        return True

    def set_key(self, key: str) -> str:
        """Change the configured hold-to-talk key (strict allow-list)."""
        norm = normalize_global_htt_key(key)
        cancel_cb: Callable[[], None] | None = None
        with self._lock:
            if self._holding and norm != self._key:
                self._holding = False
                self._hold_started_at = 0.0
                cancel_cb = self._on_cancel
            self._key = norm
            self._status_text = self._compute_status_text()
        if cancel_cb is not None:
            cancel_cb()
        return norm

    def on_screen_lock(self, locked: bool) -> None:
        """Pause and cancel any active hold on screen lock; resume on unlock if enabled."""
        if locked:
            with self._lock:
                self._screen_locked = True
            self.stop()
        else:
            with self._lock:
                self._screen_locked = False
                self._status_text = self._compute_status_text()
            if self._enabled and not self._suspended:
                self.start()

    def on_system_suspend(self, suspending: bool) -> None:
        """Pause and cancel any active hold on suspend; resume after wake if enabled."""
        if suspending:
            with self._lock:
                self._suspended = True
            self.stop()
        else:
            with self._lock:
                self._suspended = False
                self._status_text = self._compute_status_text()
            if self._enabled and not self._screen_locked:
                self.start()

    def inject_press(self, *, now: float | None = None) -> bool:
        """Handle a configured key press (from evdev or compositor IPC). Fail-closed."""
        cb: Callable[[], None] | None = None
        with self._lock:
            if not self._enabled or self._screen_locked or self._suspended:
                self._status_text = self._compute_status_text()
                return False
            if self._holding:
                return False
            self._holding = True
            self._hold_started_at = time.monotonic() if now is None else float(now)
            self._status_text = self._compute_status_text()
            cb = self._on_press
        if cb is not None:
            cb()
        return True

    def inject_release(self, *, now: float | None = None) -> bool:
        """Handle a configured key release. Submits if held >= min_hold_s, else cancels."""
        cb: Callable[[], None] | None = None
        submitted = False
        with self._lock:
            if not self._holding:
                return False
            elapsed = (time.monotonic() if now is None else float(now)) - self._hold_started_at
            self._holding = False
            self._hold_started_at = 0.0
            self._status_text = self._compute_status_text()
            if self._enabled and not self._screen_locked and not self._suspended and elapsed >= self._min_hold_s:
                cb = self._on_release
                submitted = True
            else:
                cb = self._on_cancel
                submitted = False
        if cb is not None:
            cb()
        return submitted

    def inject_cancel(self) -> bool:
        """Cancel an active hold-to-talk capture without submitting."""
        cb: Callable[[], None] | None = None
        with self._lock:
            if not self._holding:
                return False
            self._holding = False
            self._hold_started_at = 0.0
            self._status_text = self._compute_status_text()
            cb = self._on_cancel
        if cb is not None:
            cb()
        return True

    def inject_key_event(self, keycode: int, value: int, *, now: float | None = None) -> bool:
        """Process a single EV_KEY event. Non-matching keys are immediately discarded."""
        target_code = GLOBAL_HTT_KEYS[self._key].evdev_code
        if int(keycode) != target_code:
            return False
        if value == 1:
            return self.inject_press(now=now)
        if value == 0:
            return self.inject_release(now=now)
        # value == 2 is key auto-repeat while held: ignore cleanly
        return False

    def feed_evdev_bytes(self, raw: bytes, *, now: float | None = None) -> int:
        """Parse packed Linux input_event frames; discard all non-target events."""
        handled = 0
        n = len(raw) - (len(raw) % _EVDEV_SIZE)
        for off in range(0, n, _EVDEV_SIZE):
            _sec, _usec, ev_type, code, value = struct.unpack_from(_EVDEV_FMT, raw, off)
            if ev_type == _EV_KEY and self.inject_key_event(code, value, now=now):
                handled += 1
        return handled

    def _evdev_loop(self, devices: list[Path]) -> None:
        fds: list[int] = []
        try:
            for dev in devices:
                try:
                    fds.append(os.open(str(dev), os.O_RDONLY | os.O_NONBLOCK))
                except OSError:
                    continue
            if not fds:
                with self._lock:
                    self._backend = "ipc_only"
                    self._running = False
                return
            while not self._stop_event.is_set():
                try:
                    ready, _, _ = select.select(fds, [], [], 0.15)
                except (OSError, ValueError):
                    break
                for fd in ready:
                    try:
                        chunk = os.read(fd, _EVDEV_SIZE * 16)
                    except (BlockingIOError, OSError):
                        continue
                    if chunk:
                        self.feed_evdev_bytes(chunk)
        finally:
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            with self._lock:
                self._running = False
