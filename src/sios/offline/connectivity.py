"""Cheap, privacy-respecting real offline/connectivity detection (Upgrade 124, ADR 0197).

Order of checks (total wall time bounded <= 300 ms):
1. Explicit overrides: SIOS_OFFLINE env var (1/true/yes/on -> offline;
   0/false/no/off -> online) and OfflineSettings.offline_mode == True.
2. Short-lived cache (default 5 s TTL) so repeated UI/opener checks are instant.
3. Local NetworkManager state via 'nmcli -t -f STATE general' if available
   (no outbound packets).
4. Local kernel default route via '/proc/net/route' (no subprocess, <1 ms).
5. Only when Connected mode is enabled AND a default route exists AND NM did not
   already decide: a short TCP check (<= 250 ms) to the configured GitHub mother
   repository host. In Local mode, zero outbound network probes are ever made.
"""

from __future__ import annotations

import contextvars
import os
import shutil
import socket
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import urlparse

DEFAULT_MOTHER_HOST = "github.com"
DEFAULT_TIMEOUT_S = 0.25
MAX_TIMEOUT_S = 0.25
DEFAULT_CACHE_TTL_S = 5.0

_TRUE_VALS = {"1", "true", "yes", "on"}
_FALSE_VALS = {"0", "false", "no", "off"}


@dataclass(frozen=True)
class ConnectivityStatus:
    online: bool
    source: str
    detail: str
    probed_network: bool
    checked_at: float


@dataclass(frozen=True)
class ConnectivityProbes:
    """Injectable probe functions (dependency injection, no test-mode branches)."""

    nmcli_state: Callable[[float], str | None] | None = None
    has_default_route: Callable[[], bool] | None = None
    tcp_probe: Callable[[str, int, float], bool] | None = None
    mode_getter: Callable[[], str] | None = None
    mother_host_getter: Callable[[], str] | None = None
    offline_setting_getter: Callable[[], bool] | None = None
    clock: Callable[[], float] | None = None


_SCOPED_PROBES: contextvars.ContextVar[ConnectivityProbes | None] = contextvars.ContextVar(
    "sios_connectivity_probes",
    default=None,
)

# Cache keyed by (probes_key, mode) -> ConnectivityStatus
_CACHE: dict[tuple[int, str], ConnectivityStatus] = {}


def clear_connectivity_cache() -> None:
    """Clear the cached connectivity status."""
    _CACHE.clear()


@contextmanager
def with_connectivity_probes(probes: ConnectivityProbes) -> Iterator[None]:
    """Temporarily bind *probes* for connectivity checks in this execution context."""
    token = _SCOPED_PROBES.set(probes)
    try:
        yield
    finally:
        _SCOPED_PROBES.reset(token)


def _default_nmcli_state(timeout_s: float) -> str | None:
    nmcli = shutil.which("nmcli")
    if not nmcli:
        return None
    try:
        proc = subprocess.run(
            [nmcli, "-t", "-f", "STATE", "general"],
            capture_output=True,
            text=True,
            timeout=max(0.05, min(timeout_s, MAX_TIMEOUT_S)),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    text = (proc.stdout or "").strip().splitlines()
    return text[0].strip().lower() if text else None


def _default_has_default_route(
    route_path: Path = Path("/proc/net/route"),
    sys_net_root: Path = Path("/sys/class/net"),
) -> bool:
    try:
        lines = route_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    if len(lines) > 1:
        for line in lines[1:]:
            parts = line.split()
            if len(parts) < 4:
                continue
            dest = parts[1]
            try:
                flags = int(parts[3], 16)
            except ValueError:
                continue
            # RTF_UP (0x1) | RTF_GATEWAY (0x2) on destination 00000000
            if dest == "00000000" and (flags & 0x3) == 0x3:
                return True
        return False

    if sys_net_root.is_dir():
        try:
            for iface in sys_net_root.iterdir():
                if iface.name == "lo" or iface.name.startswith("."):
                    continue
                try:
                    state = (iface / "operstate").read_text(encoding="utf-8").strip().lower()
                except OSError:
                    state = ""
                if state == "up":
                    return True
        except OSError:
            pass
    return False


def _default_tcp_probe(host: str, port: int, timeout_s: float) -> bool:
    clean_host = (host or "").strip()
    if not clean_host:
        return False
    t = max(0.05, min(timeout_s, MAX_TIMEOUT_S))
    try:
        with socket.create_connection((clean_host, int(port)), timeout=t):
            return True
    except OSError:
        return False


def _default_mode_getter() -> str:
    try:
        from sios.modes import current_mode

        return current_mode()
    except Exception:
        return "local"


def _default_mother_host_getter() -> str:
    try:
        from sios.config import load_config

        remote = str(load_config().get("mother_remote") or "").strip()
    except Exception:
        remote = ""
    if not remote:
        return DEFAULT_MOTHER_HOST
    if "://" in remote:
        host = urlparse(remote).hostname or ""
        return host or DEFAULT_MOTHER_HOST
    # Handle SCP-style git@github.com:org/repo.git
    if "@" in remote and ":" in remote:
        after_at = remote.split("@", 1)[1]
        host = after_at.split(":", 1)[0].strip()
        if host:
            return host
    return DEFAULT_MOTHER_HOST


def _default_offline_setting_getter() -> bool:
    try:
        from sios.offline.config import load_offline_settings

        st = load_offline_settings()
        for attr in ("offline", "enabled", "offline_mode"):
            if getattr(st, attr, False) is True:
                return True
    except Exception:
        return False
    return False


def _interpret_nm_state(state: str) -> bool | None:
    s = state.strip().lower()
    if s in {"connected", "connected (global)"}:
        return True
    if s in {
        "disconnected",
        "asleep",
        "connecting",
        "disconnecting",
        "connected (local only)",
        "connected (site only)",
    }:
        return False
    return None


def check_connectivity(
    *,
    probes: ConnectivityProbes | None = None,
    force_refresh: bool = False,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
) -> ConnectivityStatus:
    """Return current connectivity status without blocking UI > 300 ms."""
    active_probes = probes if probes is not None else _SCOPED_PROBES.get()
    clock = (active_probes.clock if active_probes and active_probes.clock else time.monotonic)
    now = float(clock())

    env_val = os.environ.get("SIOS_OFFLINE", "").strip().lower()
    if env_val in _TRUE_VALS:
        return ConnectivityStatus(False, "env_override", "SIOS_OFFLINE enabled", False, now)
    if env_val in _FALSE_VALS:
        return ConnectivityStatus(True, "env_override", "SIOS_OFFLINE disabled", False, now)

    offline_setting_fn = (
        active_probes.offline_setting_getter
        if active_probes and active_probes.offline_setting_getter is not None
        else _default_offline_setting_getter
    )
    if offline_setting_fn():
        return ConnectivityStatus(False, "offline_setting", "offline_mode enabled in settings", False, now)

    mode_fn = (
        active_probes.mode_getter
        if active_probes and active_probes.mode_getter is not None
        else _default_mode_getter
    )
    mode = str(mode_fn() or "local").strip().lower()
    cache_key = (id(active_probes) if active_probes is not None else 0, mode)
    if not force_refresh and cache_ttl_s > 0:
        cached = _CACHE.get(cache_key)
        if cached is not None and (now - cached.checked_at) < cache_ttl_s:
            return cached

    budget = max(0.05, min(float(timeout_s), MAX_TIMEOUT_S))
    nm_fn = (
        active_probes.nmcli_state
        if active_probes and active_probes.nmcli_state is not None
        else _default_nmcli_state
    )
    nm_state = nm_fn(budget)
    if isinstance(nm_state, str) and nm_state.strip():
        verdict = _interpret_nm_state(nm_state)
        if verdict is not None:
            st = ConnectivityStatus(verdict, "nmcli", f"NetworkManager state: {nm_state.strip()}", False, now)
            _CACHE[cache_key] = st
            return st

    route_fn = (
        active_probes.has_default_route
        if active_probes and active_probes.has_default_route is not None
        else _default_has_default_route
    )
    if not route_fn():
        st = ConnectivityStatus(False, "local_route", "no default route", False, now)
        _CACHE[cache_key] = st
        return st

    if mode != "connected":
        st = ConnectivityStatus(
            True,
            "local_route",
            "default route present (Local mode: no outbound probes)",
            False,
            now,
        )
        _CACHE[cache_key] = st
        return st

    host_fn = (
        active_probes.mother_host_getter
        if active_probes and active_probes.mother_host_getter is not None
        else _default_mother_host_getter
    )
    tcp_fn = (
        active_probes.tcp_probe
        if active_probes and active_probes.tcp_probe is not None
        else _default_tcp_probe
    )
    host = str(host_fn() or DEFAULT_MOTHER_HOST).strip() or DEFAULT_MOTHER_HOST
    reachable = bool(tcp_fn(host, 443, budget))
    st = ConnectivityStatus(
        reachable,
        "mother_probe",
        f"{host}:443 {'reachable' if reachable else 'unreachable'}",
        True,
        now,
    )
    _CACHE[cache_key] = st
    return st


def is_offline(
    *,
    probes: ConnectivityProbes | None = None,
    force_refresh: bool = False,
) -> bool:
    """True when this PC is offline (explicit override or real connectivity signals)."""
    return not check_connectivity(probes=probes, force_refresh=force_refresh).online
