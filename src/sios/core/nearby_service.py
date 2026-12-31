"""Persistent per-user service for SiOS nearby TLS inbox and one-time share links (Upgrade 122, ADR 0195).

Survives SiOS UI restarts. Starts the TLS nearby inbox ONLY if the user enabled
receiving in SIOS_HOME/send_inbox.json. Serves persistent one-time share links
from SIOS_HOME/share_links.json (SHA-256 token hashes only, 0600) until expiry or use.
"""

from __future__ import annotations

import argparse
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

    def run_forever(self, poll_s: float = 0.5) -> None:
        self.start()
        try:
            while not self._stop.is_set():
                self._sync_inbox()
                self._write_state()
                self._stop.wait(poll_s)
        finally:
            self.stop()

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
