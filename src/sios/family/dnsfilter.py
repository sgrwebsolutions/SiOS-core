"""Local safe-browsing DNS filter for kid profiles (ADR 0062).

A tiny UDP DNS proxy forwards allowed queries and answers blocked names with
NXDOMAIN. It does not log browsing history.
"""

from __future__ import annotations

import socket
import struct
import threading
from typing import Iterable

DEFAULT_BLOCKLIST = (
    "malware.test",
    "adult.example",
    "gambling.example",
)


def _read_name(data: bytes, offset: int) -> tuple[str, int]:
    labels = []
    jumped = False
    end = offset
    hops = 0
    while True:
        hops += 1
        if hops > 128 or offset >= len(data):
            break
        length = data[offset]
        if length == 0:
            offset += 1
            if not jumped:
                end = offset
            break
        if length & 0xC0 == 0xC0:
            if offset + 1 >= len(data):
                break
            pointer = ((length & 0x3F) << 8) | data[offset + 1]
            if not jumped:
                end = offset + 2
            offset = pointer
            jumped = True
            continue
        offset += 1
        labels.append(data[offset : offset + length].decode("ascii", errors="replace"))
        offset += length
    return ".".join(labels).lower(), end


def query_name(packet: bytes) -> str:
    if len(packet) < 12:
        return ""
    name, _ = _read_name(packet, 12)
    return name


def nxdomain(packet: bytes) -> bytes:
    if len(packet) < 12:
        return packet
    flags = 0x8183  # response, recursion, NXDOMAIN
    header = packet[:2] + struct.pack("!H", flags) + packet[4:6] + b"\x00\x00\x00\x00\x00\x00"
    return header + packet[12:]


class SafeDnsFilter:
    def __init__(
        self,
        *,
        listen: tuple[str, int] = ("127.0.0.1", 0),
        upstream: tuple[str, int] = ("1.1.1.1", 53),
        blocklist: Iterable[str] = DEFAULT_BLOCKLIST,
    ) -> None:
        self.blocklist = {d.lower().strip(".") for d in blocklist}
        self.upstream = upstream
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(listen)
        self.sock.settimeout(0.3)
        self.blocked_count = 0
        self.allowed_count = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int]:
        return self.sock.getsockname()

    def blocked(self, name: str) -> bool:
        name = name.lower().strip(".")
        return any(name == item or name.endswith("." + item) for item in self.blocklist)

    def start(self) -> tuple[str, int]:
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self.address

    def stop(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                packet, client = self.sock.recvfrom(4096)
            except (TimeoutError, socket.timeout, OSError):
                continue
            name = query_name(packet)
            if self.blocked(name):
                self.blocked_count += 1
                self.sock.sendto(nxdomain(packet), client)
                continue
            self.allowed_count += 1
            try:
                up = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                up.settimeout(2.0)
                up.sendto(packet, self.upstream)
                reply, _ = up.recvfrom(4096)
                up.close()
                self.sock.sendto(reply, client)
            except OSError:
                self.sock.sendto(nxdomain(packet), client)

def main() -> None:
    import sys
    import time

    port = int(sys.argv[1]) if len(sys.argv) > 1 else 5354
    filt = SafeDnsFilter(listen=("127.0.0.1", port))
    filt.start()
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
