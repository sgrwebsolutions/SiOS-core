#!/usr/bin/env python3
"""Tiny caching HTTP proxy for the SiOS ISO build.

Debian package files (.deb/.udeb/.ddeb) are stored under the cache directory
and served from disk on later builds. Package indexes (InRelease, Release,
Packages, ...) are always fetched fresh, so apt still picks the versions the
mirror currently publishes, and apt verifies every cached .deb against the
fresh index hashes. A cached file is therefore byte-identical to what a
download would have produced, or apt rejects it.

Usage: iso_pkg_cache_proxy.py --cache-dir DIR --port-file FILE
Listens on 127.0.0.1 only. Prints a stats line on SIGTERM.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import os
import signal
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CACHEABLE = (".deb", ".udeb", ".ddeb")
STATS = {"hit": 0, "miss": 0, "pass": 0, "error": 0}
LOCK = threading.Lock()
CACHE_DIR = Path("/workspace/sios-cache/apt")


def bump(key: str) -> None:
    with LOCK:
        STATS[key] += 1


def cache_path(url: str) -> Path:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    name = os.path.basename(urllib.parse.urlsplit(url).path)
    return CACHE_DIR / digest[:2] / f"{digest}-{name}"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def do_HEAD(self) -> None:  # noqa: N802
        self._proxy(head=True)

    def do_GET(self) -> None:  # noqa: N802
        self._proxy(head=False)

    def _serve_file(self, path: Path, head: bool) -> None:
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.end_headers()
        if not head:
            with path.open("rb") as fh:
                while True:
                    chunk = fh.read(1 << 16)
                    if not chunk:
                        break
                    self.wfile.write(chunk)

    def _proxy(self, head: bool) -> None:
        url = self.path
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "http" or not parts.hostname:
            self.send_error(400, "only absolute http URLs are proxied")
            return
        cacheable = (not head) and parts.path.endswith(CACHEABLE)
        if cacheable:
            cached = cache_path(url)
            if cached.is_file():
                bump("hit")
                self._serve_file(cached, head)
                return
        target = parts.path + ("?" + parts.query if parts.query else "")
        headers = {k: v for k, v in self.headers.items() if k.lower() not in ("proxy-connection", "connection")}
        headers["Connection"] = "close"
        try:
            conn = http.client.HTTPConnection(parts.hostname, parts.port or 80, timeout=120)
            conn.request("HEAD" if head else "GET", target, headers=headers)
            resp = conn.getresponse()
        except OSError as exc:
            bump("error")
            self.send_error(502, f"upstream error: {exc}")
            return
        try:
            body_len = resp.getheader("Content-Length")
            self.send_response(resp.status, resp.reason)
            for key, value in resp.getheaders():
                if key.lower() in ("connection", "transfer-encoding", "keep-alive", "proxy-connection"):
                    continue
                self.send_header(key, value)
            if body_len is None and not head and resp.status == 200:
                data = resp.read()
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)
                self.close_connection = True
                if cacheable and resp.status == 200:
                    self._store(url, data)
                return
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            if head:
                return
            store = cacheable and resp.status == 200
            tmp = None
            fh = None
            if store:
                dest = cache_path(url)
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp = dest.with_name(dest.name + f".tmp{os.getpid()}-{threading.get_ident()}")
                fh = tmp.open("wb")
            complete = True
            remaining = int(body_len) if body_len is not None else None
            try:
                while remaining is None or remaining > 0:
                    chunk = resp.read(1 << 16 if remaining is None else min(1 << 16, remaining))
                    if not chunk:
                        if remaining not in (None, 0):
                            complete = False
                        break
                    if remaining is not None:
                        remaining -= len(chunk)
                    self.wfile.write(chunk)
                    if fh is not None:
                        fh.write(chunk)
            except OSError:
                complete = False
            if fh is not None:
                fh.close()
                if complete and tmp is not None:
                    os.replace(tmp, cache_path(url))
                    bump("miss")
                elif tmp is not None:
                    tmp.unlink(missing_ok=True)
            elif not cacheable:
                bump("pass")
        finally:
            conn.close()

    def _store(self, url: str, data: bytes) -> None:
        dest = cache_path(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + f".tmp{os.getpid()}-{threading.get_ident()}")
        tmp.write_bytes(data)
        os.replace(tmp, dest)
        bump("miss")


def main() -> int:
    global CACHE_DIR
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache-dir", required=True)
    ap.add_argument("--port-file", required=True)
    args = ap.parse_args()
    CACHE_DIR = Path(args.cache_dir)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    Path(args.port_file).write_text(str(server.server_address[1]), encoding="utf-8")

    def stop(_sig: int, _frame: object) -> None:
        print(f"cache proxy stats: {STATS}", flush=True)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    server.serve_forever()
    print(f"cache proxy stats: {STATS}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
