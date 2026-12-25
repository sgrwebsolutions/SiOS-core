"""Offline Ship LAN / Mesh peer cache sharing (reusing Ants local LAN discovery, ADR 0050)."""

from __future__ import annotations

import hashlib
import json
import socket
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass
class LanPeer:
    peer_id: str
    host: str
    port: int
    mdns_service: str = "_sios-ants._tcp.local."

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class LanCachePeerServer:
    """Serves cached update deltas, packages, and Kiwix snippets to nearby SiOS PCs on a ship LAN."""

    def __init__(self, peer_id: str, cache_dir: Path, *, host: str = "127.0.0.1", port: int = 0) -> None:
        self.peer_id = peer_id
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.host = host
        self.port = port
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.bytes_served = 0

    def put(self, item_id: str, data: bytes) -> str:
        safe = item_id.replace("/", "_")
        (self.cache_dir / safe).write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def start(self) -> tuple[str, int]:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((self.host, self.port))
        s.listen(16)
        s.settimeout(0.2)
        self._sock = s
        self.host, self.port = s.getsockname()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self.host, self.port

    def peer(self) -> LanPeer:
        return LanPeer(peer_id=self.peer_id, host=self.host, port=self.port)

    def stop(self) -> None:
        self._stop.set()
        if self._sock:
            try: self._sock.close()
            except OSError: pass
        if self._thread:
            self._thread.join(timeout=2.0)

    def _loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        conn.settimeout(10.0)
        try:
            buf = b""
            while b"\n" not in buf and len(buf) < 4096:
                ch = conn.recv(1024)
                if not ch: return
                buf += ch
            req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
            item_id = str(req.get("item_id") or "").replace("/", "_")
            p = self.cache_dir / item_id
            if not p.is_file():
                conn.sendall((json.dumps({"ok": False, "error": "miss"}) + "\n").encode("utf-8"))
                return
            data = p.read_bytes()
            hdr = json.dumps({"ok": True, "peer_id": self.peer_id, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}) + "\n"
            conn.sendall(hdr.encode("utf-8"))
            conn.sendall(data)
            self.bytes_served += len(data)
        except OSError:
            pass
        finally:
            try: conn.close()
            except OSError: pass


def fetch_from_lan_peers(
    peers: list[LanPeer],
    item_id: str,
    expected_sha256: str,
    *,
    timeout_s: float = 3.0,
) -> tuple[bytes | None, str]:
    """Try to fetch a content-addressed item from local ship LAN peers before using satellite data."""
    for peer in peers:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout_s)
        try:
            sock.connect((peer.host, peer.port))
            sock.sendall((json.dumps({"item_id": item_id}) + "\n").encode("utf-8"))
            buf = b""
            while b"\n" not in buf:
                ch = sock.recv(1024)
                if not ch: break
                buf += ch
            if b"\n" not in buf:
                continue
            line, rest = buf.split(b"\n", 1)
            hdr = json.loads(line.decode("utf-8"))
            if not hdr.get("ok"):
                continue
            size = int(hdr["size"])
            body = bytearray(rest)
            while len(body) < size:
                ch = sock.recv(min(8192, size - len(body)))
                if not ch: break
                body.extend(ch)
            data = bytes(body)
            if len(data) == size and hashlib.sha256(data).hexdigest() == expected_sha256:
                return data, peer.peer_id
        except OSError:
            continue
        finally:
            try: sock.close()
            except OSError: pass
    return None, ""
