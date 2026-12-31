"""Persistent per-user service for SiOS nearby TLS inbox and one-time share links (Upgrade 122, ADR 0195).

Survives SiOS UI restarts. Starts the TLS nearby inbox ONLY if the user enabled
receiving in SIOS_HOME/send_inbox.json. Serves persistent one-time share links
from SIOS_HOME/share_links.json (SHA-256 token hashes only, 0600) until expiry or use.

Weak-PC idle rule (ADR 0200): when receiving is off, no pairing is in progress and
no share link is still live, the service does not stay resident. It exits at start
(or after the last link expires) and is started again on demand by
ensure_nearby_service_running when receiving is turned on, pairing starts or a
share link is created.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import threading
import time
from pathlib import Path
from typing import Any

from sios.core.nearby_transfer import (
    DEFAULT_INBOX_PORT,
    DEFAULT_LINK_PORT,
    SERVICE_STATE_FILE,
    NearbyTLSServer,
    _base,
    _home,
    _write_private_json,
    get_inbox_config,
    has_active_pairing,
)
from sios.core.send_to_people import _LinkServer


def _links_file(base: Path) -> Path:
    return base / "share_links.json"


def has_live_share_links(base_dir: Path | str | None = None) -> bool:
    """True if at least one one-time share link is unused and not expired."""
    path = _links_file(_base(base_dir))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    now = time.time()
    for item in data.values():
        if isinstance(item, dict) and not item.get("used") and now <= float(item.get("expires", 0) or 0):
            return True
    return False


def service_needed(base_dir: Path | str | None = None) -> bool:
    """The resident service is needed only for receiving, pairing or live share links."""
    base = _base(base_dir)
    cfg = get_inbox_config(base)
    return bool(cfg.get("enabled")) or has_active_pairing(base) or has_live_share_links(base)


def ensure_nearby_service_running(base_dir: Path | str | None = None) -> bool:
    """Start the persistent user service if it is not running. Returns True if running."""
    import shutil
    import subprocess
    import sys

    from sios.core.nearby_transfer import read_service_state

    base = _base(base_dir)
    if read_service_state(base) is not None:
        return True
    if os.environ.get("SIOS_NEARBY_SERVICE_AUTOSTART", "").lower() in {"0", "off", "false"}:
        return False
    systemctl = shutil.which("systemctl")
    unit = Path("/usr/lib/systemd/user/sios-nearby.service")
    if not unit.is_file():
        # Not an installed SiOS session: the calling process serves links itself.
        return False
    if systemctl and os.environ.get("XDG_RUNTIME_DIR"):
        try:
            subprocess.run(
                [systemctl, "--user", "start", "sios-nearby.service"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=10, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        for _ in range(20):
            if read_service_state(base) is not None:
                return True
            time.sleep(0.1)
    try:
        subprocess.Popen(
            [sys.executable, "-m", "sios.core.nearby_service"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, close_fds=True,
        )
    except OSError:
        return False
    for _ in range(40):
        if read_service_state(base) is not None:
            return True
        time.sleep(0.1)
    return False


class NearbyUserService:
    """Per-user persistent daemon hosting the share-link server and gated TLS inbox."""

    def __init__(
        self,
        base_dir: Path | str | None = None,
        home_dir: Path | str | None = None,
        *,
        host: str = "0.0.0.0",
        inbox_port: int | None = None,
        link_port: int = DEFAULT_LINK_PORT,
    ) -> None:
        self.base = _base(base_dir)
        self.home = _home(home_dir)
        self.host = host
        self._explicit_inbox_port = inbox_port
        self.link_port = int(link_port)
        self._link_srv: _LinkServer | None = None
        self._inbox_srv: NearbyTLSServer | None = None
        self._stop = threading.Event()

    def _desired_inbox_port(self) -> int:
        if self._explicit_inbox_port is not None:
            return int(self._explicit_inbox_port)
        return int(get_inbox_config(self.base).get("port") or DEFAULT_INBOX_PORT)

    def _sync_inbox(self) -> None:
        cfg = get_inbox_config(self.base)
        should_run = bool(cfg.get("enabled")) or has_active_pairing(self.base)
        if should_run and self._inbox_srv is None:
            srv = NearbyTLSServer(self.base, self.home, host=self.host, port=self._desired_inbox_port())
            try:
                srv.start()
                self._inbox_srv = srv
            except OSError:
                self._inbox_srv = None
        elif not should_run and self._inbox_srv is not None:
            self._inbox_srv.stop()
            self._inbox_srv = None

    def _write_state(self) -> None:
        payload: dict[str, Any] = {
            "pid": os.getpid(),
            "host": self.host,
            "link_port": self._link_srv.port if self._link_srv else 0,
            "inbox_port": self._inbox_srv.port if self._inbox_srv else 0,
            "inbox_running": self._inbox_srv is not None,
            "updated": time.time(),
        }
        _write_private_json(self.base / SERVICE_STATE_FILE, payload)

    def start(self) -> None:
        self.base.mkdir(parents=True, exist_ok=True)
        self._link_srv = _LinkServer(self.base, host=self.host, port=self.link_port)
        self._sync_inbox()
        self._write_state()

    def run_forever(self, poll_s: float = 2.0, *, exit_when_idle: bool = True) -> None:
        if exit_when_idle and not service_needed(self.base):
            return
        self.start()
        idle_since: float | None = None
        links_path = _links_file(self.base)
        try:
            last_mtime = self._mtime(links_path)
            while not self._stop.is_set():
                self._sync_inbox()
                self._write_state()
                if exit_when_idle:
                    if service_needed(self.base):
                        idle_since = None
                    elif idle_since is None:
                        idle_since = time.monotonic()
                    elif time.monotonic() - idle_since >= 10.0:
                        break
                waited = 0.0
                while waited < poll_s and not self._stop.is_set():
                    step = min(1.0, poll_s - waited)
                    self._stop.wait(step)
                    waited += step
                    m = self._mtime(links_path)
                    if m != last_mtime:
                        last_mtime = m
                        break
        finally:
            self.stop()

    @staticmethod
    def _mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    def stop(self) -> None:
        self._stop.set()
        if self._inbox_srv is not None:
            self._inbox_srv.stop()
            self._inbox_srv = None
        if self._link_srv is not None:
            self._link_srv.stop()
            self._link_srv = None
        state_path = self.base / SERVICE_STATE_FILE
        try:
            if state_path.is_file():
                state_path.unlink()
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SiOS persistent nearby transfer & share-link service")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--inbox-port", type=int, default=None)
    parser.add_argument("--link-port", type=int, default=DEFAULT_LINK_PORT)
    args = parser.parse_args(argv)

    svc = NearbyUserService(host=args.host, inbox_port=args.inbox_port, link_port=args.link_port)

    def _on_signal(_signum: int, _frame: Any) -> None:
        svc.stop()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    svc.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
