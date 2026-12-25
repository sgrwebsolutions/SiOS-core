"""Chunked binary delta updates (casync/zsync-style) & resumable rate-limited downloader."""

from __future__ import annotations

import hashlib
import json
import socket
import struct
import threading
import time
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


def compute_chunked_delta(old_bytes: bytes, new_bytes: bytes, chunk_size: int = 4096) -> bytes:
    """Build a compressed content-addressed chunk delta between old_bytes and new_bytes."""
    old_index: dict[str, int] = {}
    for off in range(0, len(old_bytes), chunk_size):
        blk = old_bytes[off:off + chunk_size]
        h = hashlib.sha256(blk).hexdigest()[:16]
        if h not in old_index:
            old_index[h] = off

    ops: list[list[Any]] = []
    literals = bytearray()
    for off in range(0, len(new_bytes), chunk_size):
        blk = new_bytes[off:off + chunk_size]
        h = hashlib.sha256(blk).hexdigest()[:16]
        if h in old_index and old_bytes[old_index[h]:old_index[h] + len(blk)] == blk:
            ops.append(["C", old_index[h], len(blk)])
        else:
            lit_off = len(literals)
            literals.extend(blk)
            ops.append(["L", lit_off, len(blk)])

    header = json.dumps({"v": 1, "new_sha256": hashlib.sha256(new_bytes).hexdigest(), "ops": ops}, separators=(",", ":")).encode("utf-8")
    raw = struct.pack(">I", len(header)) + header + bytes(literals)
    return zlib.compress(raw, level=6)


def apply_chunked_delta(old_bytes: bytes, delta_blob: bytes) -> bytes:
    """Reconstruct new_bytes from old_bytes + delta_blob and verify SHA-256 integrity."""
    raw = zlib.decompress(delta_blob)
    (hlen,) = struct.unpack(">I", raw[:4])
    meta = json.loads(raw[4:4 + hlen].decode("utf-8"))
    lits = raw[4 + hlen:]
    out = bytearray()
    for op, off, ln in meta["ops"]:
        if op == "C":
            out.extend(old_bytes[off:off + ln])
        elif op == "L":
            out.extend(lits[off:off + ln])
        else:
            raise ValueError(f"Unknown delta op: {op}")
    result = bytes(out)
    if hashlib.sha256(result).hexdigest() != meta["new_sha256"]:
        raise ValueError("Delta reconstruction SHA-256 mismatch")
    return result


@dataclass
class TransferResult:
    ok: bool
    bytes_downloaded: int
    resumed_from_byte: int
    total_bytes: int
    duration_s: float
    effective_kbps: float
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ResumableTransferServer:
    """Minimal range-resumable TCP mirror server for real metered/interrupted catch-up proofs."""

    def __init__(self, items: dict[str, bytes], *, host: str = "127.0.0.1", port: int = 0) -> None:
        self.items = dict(items)
        self.host = host
        self.port = port
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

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
        conn.settimeout(15.0)
        try:
            buf = b""
            while b"\n" not in buf and len(buf) < 4096:
                ch = conn.recv(1024)
                if not ch: return
                buf += ch
            req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
            item_id = str(req.get("item_id") or "")
            offset = max(0, int(req.get("offset", 0)))
            if item_id not in self.items:
                conn.sendall((json.dumps({"ok": False, "error": "not_found"}) + "\n").encode("utf-8"))
                return
            data = self.items[item_id]
            hdr = json.dumps({"ok": True, "total": len(data), "sha256": hashlib.sha256(data).hexdigest()}) + "\n"
            conn.sendall(hdr.encode("utf-8"))
            view = data[offset:]
            for i in range(0, len(view), 4096):
                conn.sendall(view[i:i + 4096])
        except OSError:
            pass
        finally:
            try: conn.close()
            except OSError: pass


def resumable_download(
    host: str,
    port: int,
    item_id: str,
    dest_path: Path,
    *,
    max_kbps: float = 0.0,
    budget_bytes: int | None = None,
    interrupt_after_bytes: int | None = None,
) -> TransferResult:
    """Download item_id with exact .part byte-range resume, optional kbps throttle, and budget guard."""
    part = dest_path.with_suffix(dest_path.suffix + ".part")
    resumed_from = part.stat().st_size if part.is_file() else 0
    t0 = time.monotonic()
    downloaded = 0
    sock = socket.create_connection((host, port), timeout=10.0)
    try:
        sock.sendall((json.dumps({"item_id": item_id, "offset": resumed_from}) + "\n").encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            ch = sock.recv(1024)
            if not ch: raise ConnectionError("Server closed before header")
            buf += ch
        line, extra = buf.split(b"\n", 1)
        hdr = json.loads(line.decode("utf-8"))
        if not hdr.get("ok"):
            return TransferResult(False, 0, resumed_from, 0, 0.0, 0.0, hdr.get("error", "err"))
        total = int(hdr["total"])
        remaining = max(0, total - resumed_from)
        if budget_bytes is not None and remaining > budget_bytes:
            return TransferResult(False, 0, resumed_from, total, 0.0, 0.0, "exceeds_data_budget")

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with part.open("ab") as fh:
            def _write_chunk(c: bytes) -> bool:
                nonlocal downloaded
                if interrupt_after_bytes is not None and downloaded + len(c) >= interrupt_after_bytes:
                    take = max(0, interrupt_after_bytes - downloaded)
                    if take:
                        fh.write(c[:take]); fh.flush()
                        downloaded += take
                    return False
                fh.write(c)
                downloaded += len(c)
                if max_kbps > 0:
                    target_s = (downloaded * 8.0) / (max_kbps * 1000.0)
                    elapsed = time.monotonic() - t0
                    if target_s > elapsed:
                        time.sleep(min(target_s - elapsed, 0.5))
                return True

            if extra:
                if not _write_chunk(extra):
                    dt = max(0.001, time.monotonic() - t0)
                    return TransferResult(False, downloaded, resumed_from, total, round(dt, 3), round((downloaded * 8.0) / (dt * 1000.0), 1), "interrupted")
            while resumed_from + downloaded < total:
                ch = sock.recv(4096)
                if not ch:
                    dt = max(0.001, time.monotonic() - t0)
                    return TransferResult(False, downloaded, resumed_from, total, round(dt, 3), round((downloaded * 8.0) / (dt * 1000.0), 1), "interrupted")
                if not _write_chunk(ch):
                    dt = max(0.001, time.monotonic() - t0)
                    return TransferResult(False, downloaded, resumed_from, total, round(dt, 3), round((downloaded * 8.0) / (dt * 1000.0), 1), "interrupted")

        got = part.read_bytes()
        if hashlib.sha256(got).hexdigest() != hdr["sha256"]:
            return TransferResult(False, downloaded, resumed_from, total, round(time.monotonic() - t0, 3), 0.0, "sha256_mismatch")
        part.replace(dest_path)
        dt = max(0.001, time.monotonic() - t0)
        return TransferResult(True, downloaded, resumed_from, total, round(dt, 3), round((downloaded * 8.0) / (dt * 1000.0), 1))
    finally:
        try: sock.close()
        except OSError: pass
