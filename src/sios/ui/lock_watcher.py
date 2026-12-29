"""Screen-lock and suspend guard for the local wake-word listener (Upgrade 94 / ADR 0170).

Subscribes to systemd-logind D-Bus signals (Manager.PrepareForSleep, Session.Lock,
Session.Unlock, and org.freedesktop.DBus.Properties.PropertiesChanged for LockedHint)
and supports the labwc/swaylock lock path.

Fail-safe invariant:
- If the lock state is unknown (e.g. D-Bus unavailable, session lookup failed,
  LockedHint unreadable, or bus disconnected), the wake listener is paused and
  does not listen while the screen may be locked.
- On unlock / wake, the listener resumes ONLY if wake_word_enabled is still True
  and no other lock/suspend source (swaylock, suspend) is active.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable


def default_swaylock_running(*, proc_root: Path | None = None, uid: int | None = None) -> bool:
    """Return True if a swaylock process belonging to the current user is running.

    Reads /proc directly without spawning subprocesses or using sudo.
    Raises OSError if /proc is unreadable so callers can fail safe.
    """
    root = proc_root if proc_root is not None else Path("/proc")
    target_uid = os.getuid() if uid is None else int(uid)
    if not root.exists():
        raise OSError(f"{root} does not exist")
    for entry in root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            comm = (entry / "comm").read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            continue
        if comm != "swaylock":
            continue
        try:
            st = entry.stat()
            if st.st_uid == target_uid:
                return True
        except OSError:
            continue
    return False


def _unpack_variant(value: Any) -> Any:
    """Unpack GLib.Variant-like objects or return plain Python values unchanged."""
    if value is None:
        return None
    unpack = getattr(value, "unpack", None)
    if callable(unpack):
        try:
            value = unpack()
        except Exception:
            return None
    if isinstance(value, tuple) and len(value) == 1:
        inner = value[0]
        inner_unpack = getattr(inner, "unpack", None)
        if callable(inner_unpack):
            try:
                return inner_unpack()
            except Exception:
                return inner
        return inner
    return value


class ScreenLockWakeGuard:
    """Fail-safe screen-lock and suspend guard for WakeOverlayListener."""

    def __init__(
        self,
        listener: Any = None,
        *,
        on_state_change: Callable[[], None] | None = None,
        swaylock_check_fn: Callable[[], bool] | None = None,
        dbus_flags: Any = 0,
        pid: int | None = None,
    ) -> None:
        self._listener = listener
        self._on_state_change = on_state_change
        self._swaylock_check_fn = swaylock_check_fn or default_swaylock_running
        self._dbus_flags = dbus_flags
        self._pid = os.getpid() if pid is None else int(pid)

        self._bus: Any = None
        self._subscription_ids: list[Any] = []
        self.session_path: str | None = None
        self.lock_state: str = "unknown"  # "unlocked" | "locked" | "unknown"
        self.suspended: bool = False
        self.swaylock_active: bool = False
        self.last_reason: str = "lock_state_unknown"

    @property
    def can_listen(self) -> bool:
        """True only when lock state is explicitly unlocked and neither suspended nor swaylocked."""
        return self.lock_state == "unlocked" and not self.suspended and not self.swaylock_active

    def set_listener(self, listener: Any) -> None:
        """Attach or replace the managed WakeOverlayListener and enforce current state."""
        self._listener = listener
        self.sync_listener()

    def attach(self, bus: Any, *, session_path: str | None = None) -> bool:
        """Subscribe to logind sleep/lock signals on *bus* and query initial LockedHint.

        Fails safe (pauses listener with reason 'lock_state_unknown') if *bus* is
        unavailable, session discovery fails, or LockedHint cannot be read.
        """
        self.detach()
        if bus is None:
            self._mark_unknown("lock_state_unknown")
            return False

        self._bus = bus
        try:
            self._subscribe_signal(
                "org.freedesktop.login1",
                "org.freedesktop.login1.Manager",
                "PrepareForSleep",
                "/org/freedesktop/login1",
                self._on_prepare_for_sleep,
            )
            resolved_path = session_path or self._discover_session_path(bus)
            if not resolved_path:
                self._mark_unknown("lock_state_unknown")
                return False
            self.session_path = resolved_path

            self._subscribe_signal(
                "org.freedesktop.login1",
                "org.freedesktop.login1.Session",
                "Lock",
                resolved_path,
                self._on_lock_signal,
            )
            self._subscribe_signal(
                "org.freedesktop.login1",
                "org.freedesktop.login1.Session",
                "Unlock",
                resolved_path,
                self._on_unlock_signal,
            )
            self._subscribe_signal(
                "org.freedesktop.login1",
                "org.freedesktop.DBus.Properties",
                "PropertiesChanged",
                resolved_path,
                self._on_properties_changed,
            )
        except Exception:
            self._mark_unknown("lock_state_unknown")
            return False

        locked_hint = self._query_locked_hint(bus, resolved_path)
        if locked_hint is None:
            self._mark_unknown("lock_state_unknown")
            return False

        self.lock_state = "locked" if locked_hint else "unlocked"
        self.last_reason = "locked" if locked_hint else ""
        self.poll_swaylock()
        self.sync_listener()
        return True

    def detach(self) -> None:
        """Unsubscribe from D-Bus signals."""
        bus = self._bus
        ids = list(self._subscription_ids)
        self._subscription_ids.clear()
        self._bus = None
        if bus is not None and hasattr(bus, "signal_unsubscribe"):
            for sub_id in ids:
                try:
                    bus.signal_unsubscribe(sub_id)
                except Exception:
                    pass

    def on_bus_closed(self) -> None:
        """Fail safe immediately when the system bus disconnects."""
        self._mark_unknown("lock_state_unknown")

    def poll_swaylock(self) -> bool:
        """Check the labwc/swaylock lock path. Returns True if swaylock is active."""
        try:
            running = bool(self._swaylock_check_fn())
        except Exception:
            self._mark_unknown("lock_state_unknown")
            return True
        prev = self.swaylock_active
        self.swaylock_active = running
        if running:
            self.last_reason = "swaylock"
            self.sync_listener()
        elif prev and not running:
            self.sync_listener()
        return running

    def notify_swaylock_state(self, locked: bool) -> None:
        """Explicit hook for labwc/swaylock lock transitions."""
        self.swaylock_active = bool(locked)
        if locked:
            self.last_reason = "swaylock"
        self.sync_listener()

    def sync_listener(self) -> bool:
        """Enforce pause/resume on the managed listener. Returns True if listener is active."""
        wl = self._listener
        if wl is None:
            self._notify()
            return False
        if not self.can_listen:
            reason = self._active_pause_reason()
            wl.pause_for_lock_or_suspend(reason)
            self._notify()
            return False
        if not getattr(wl, "enabled", False):
            self._notify()
            return False
        if getattr(wl, "paused_for_power", False):
            resumed = bool(wl.resume_after_unlock())
            self._notify()
            return resumed
        self._notify()
        return bool(getattr(wl, "running", False))

    def _active_pause_reason(self) -> str:
        if self.suspended:
            return "suspended"
        if self.swaylock_active:
            return "swaylock"
        if self.lock_state == "locked":
            return "locked"
        return "lock_state_unknown"

    def _mark_unknown(self, reason: str) -> None:
        self.lock_state = "unknown"
        self.last_reason = reason
        self.sync_listener()

    def _notify(self) -> None:
        if self._on_state_change is not None:
            try:
                self._on_state_change()
            except Exception:
                pass

    def _subscribe_signal(
        self,
        sender: str,
        iface: str,
        member: str,
        obj_path: str,
        callback: Callable[..., Any],
    ) -> None:
        sub_id = self._bus.signal_subscribe(
            sender,
            iface,
            member,
            obj_path,
            None,
            self._dbus_flags,
            callback,
        )
        self._subscription_ids.append(sub_id)

    def _discover_session_path(self, bus: Any) -> str | None:
        call_sync = getattr(bus, "call_sync", None)
        if not callable(call_sync):
            return None
        session_id = os.environ.get("XDG_SESSION_ID", "").strip()
        if session_id:
            path = self._call_get_session(call_sync, "GetSession", session_id)
            if path:
                return path
        path = self._call_get_session(call_sync, "GetSessionByPID", self._pid)
        if path:
            return path
        return self._call_get_session(call_sync, "GetSession", "auto")

    def _call_get_session(self, call_sync: Callable[..., Any], method: str, arg: Any) -> str | None:
        try:
            params = self._make_variant(arg)
            res = call_sync(
                "org.freedesktop.login1",
                "/org/freedesktop/login1",
                "org.freedesktop.login1.Manager",
                method,
                params,
                None,
                0,
                1000,
                None,
            )
            unpacked = _unpack_variant(res)
            if isinstance(unpacked, str) and unpacked.startswith("/"):
                return unpacked
        except Exception:
            return None
        return None

    def _query_locked_hint(self, bus: Any, session_path: str) -> bool | None:
        call_sync = getattr(bus, "call_sync", None)
        if not callable(call_sync):
            return None
        try:
            params = self._make_variant(("org.freedesktop.login1.Session", "LockedHint"))
            res = call_sync(
                "org.freedesktop.login1",
                session_path,
                "org.freedesktop.DBus.Properties",
                "Get",
                params,
                None,
                0,
                1000,
                None,
            )
            unpacked = _unpack_variant(res)
            if isinstance(unpacked, bool):
                return unpacked
        except Exception:
            return None
        return None

    def _make_variant(self, arg: Any) -> Any:
        try:
            from gi.repository import GLib  # type: ignore

            if isinstance(arg, int):
                return GLib.Variant("(u)", (arg,))
            if isinstance(arg, str):
                return GLib.Variant("(s)", (arg,))
            if isinstance(arg, tuple) and len(arg) == 2 and all(isinstance(x, str) for x in arg):
                return GLib.Variant("(ss)", arg)
        except Exception:
            pass
        return (arg,) if not isinstance(arg, tuple) else arg

    def _on_prepare_for_sleep(self, _conn: Any, _sender: Any, _path: Any, _iface: Any, _sig: Any, params: Any) -> None:
        val = _unpack_variant(params)
        if not isinstance(val, bool):
            self._mark_unknown("lock_state_unknown")
            return
        self.suspended = val
        if val:
            self.last_reason = "suspended"
        self.sync_listener()

    def _on_lock_signal(self, *_args: Any) -> None:
        self.lock_state = "locked"
        self.last_reason = "locked"
        self.sync_listener()

    def _on_unlock_signal(self, *_args: Any) -> None:
        self.lock_state = "unlocked"
        self.last_reason = ""
        self.sync_listener()

    def _on_properties_changed(self, _conn: Any, _sender: Any, _path: Any, _iface: Any, _sig: Any, params: Any) -> None:
        unpacked = _unpack_variant(params)
        if not isinstance(unpacked, (tuple, list)) or len(unpacked) < 2:
            return
        iface_name = unpacked[0]
        changed = unpacked[1]
        if iface_name != "org.freedesktop.login1.Session" or not isinstance(changed, dict):
            return
        if "LockedHint" not in changed:
            return
        val = _unpack_variant(changed["LockedHint"])
        if not isinstance(val, bool):
            self._mark_unknown("lock_state_unknown")
            return
        self.lock_state = "locked" if val else "unlocked"
        self.last_reason = "locked" if val else ""
        self.sync_listener()
