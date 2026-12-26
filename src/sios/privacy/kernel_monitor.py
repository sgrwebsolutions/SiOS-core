"""Honest Linux kernel-level network privacy monitor via /proc/net/* (ADR 0075).

Reads the Linux kernel's own socket tables (/proc/net/tcp, tcp6, udp, udp6) and
best-effort PID/comm socket inode attribution (/proc/<pid>/fd) so users can verify
directly from kernel state — not just SiOS's self-reported ledger — whether any
non-loopback outbound connections or unexpected listeners exist.
"""

from __future__ import annotations

import ipaddress
import os
import struct
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

_TCP_STATES: dict[str, str] = {
    "01": "ESTABLISHED",
    "02": "SYN_SENT",
    "03": "SYN_RECV",
    "04": "FIN_WAIT1",
    "05": "FIN_WAIT2",
    "06": "TIME_WAIT",
    "07": "CLOSE",
    "08": "CLOSE_WAIT",
    "09": "LAST_ACK",
    "0A": "LISTEN",
    "0B": "CLOSING",
}

_ACTIVE_OUTBOUND_TCP_STATES = frozenset({"ESTABLISHED", "SYN_SENT", "SYN_RECV"})


def _decode_proc_addr(hex_addr: str, ipv6: bool) -> tuple[str, int]:
    """Decode a /proc/net/{tcp,tcp6,udp,udp6} HEXIP:HEXPORT entry."""
    ip_hex, port_hex = hex_addr.split(":", 1)
    port = int(port_hex, 16)
    if not ipv6:
        raw_int = int(ip_hex, 16)
        packed = struct.pack("<I", raw_int)
        return str(ipaddress.IPv4Address(packed)), port
    # Linux /proc/net/*6 stores 4 little-endian 32-bit words
    words = [int(ip_hex[i : i + 8], 16) for i in range(0, 32, 8)]
    packed = struct.pack("<4I", *words)
    addr = ipaddress.IPv6Address(packed)
    if addr.ipv4_mapped is not None:
        return str(addr.ipv4_mapped), port
    return str(addr), port


def _is_loopback_ip(ip_str: str) -> bool:
    try:
        return ipaddress.ip_address(ip_str).is_loopback
    except ValueError:
        return False


def _is_unspecified_ip(ip_str: str) -> bool:
    try:
        return ipaddress.ip_address(ip_str).is_unspecified
    except ValueError:
        return False


def _build_inode_pid_map(proc_root: Path) -> dict[str, tuple[int, str]]:
    """Best-effort map of socket inode -> (pid, process_name) from /proc/<pid>/fd."""
    mapping: dict[str, tuple[int, str]] = {}
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return mapping
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        fd_dir = entry / "fd"
        try:
            fds = list(fd_dir.iterdir())
        except OSError:
            continue
        comm = ""
        for fd in fds:
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            if target.startswith("socket:[") and target.endswith("]"):
                inode = target[8:-1]
                if not comm:
                    try:
                        comm = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
                    except OSError:
                        comm = "unknown"
                mapping[inode] = (pid, comm)
    return mapping


@dataclass(frozen=True)
class KernelSocketEntry:
    """Single parsed socket row from /proc/net/*."""

    proto: str
    local_ip: str
    local_port: int
    remote_ip: str
    remote_port: int
    state: str
    inode: str
    pid: int | None = None
    process: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class KernelNetworkSnapshot:
    """Kernel-table network privacy audit snapshot."""

    proc_readable: bool
    tables_read: list[str] = field(default_factory=list)
    active_outbound_remote: list[dict[str, Any]] = field(default_factory=list)
    listening_sockets: list[dict[str, Any]] = field(default_factory=list)
    non_loopback_listeners: list[dict[str, Any]] = field(default_factory=list)
    loopback_listeners_count: int = 0
    has_non_loopback_outbound: bool = False
    local_mode_clean: bool = True
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_proc_net_table(
    text: str,
    *,
    proto: str,
    ipv6: bool,
    inode_map: dict[str, tuple[int, str]] | None = None,
) -> list[KernelSocketEntry]:
    """Parse one /proc/net/{tcp,tcp6,udp,udp6} table into KernelSocketEntry rows."""
    rows: list[KernelSocketEntry] = []
    imap = inode_map or {}
    lines = text.splitlines()
    for line in lines[1:]:
        parts = line.split()
        if len(parts) < 10:
            continue
        try:
            local_ip, local_port = _decode_proc_addr(parts[1], ipv6=ipv6)
            remote_ip, remote_port = _decode_proc_addr(parts[2], ipv6=ipv6)
        except (ValueError, struct.error):
            continue
        st_hex = parts[3].upper()
        if proto.startswith("tcp"):
            state = _TCP_STATES.get(st_hex, f"STATE_{st_hex}")
        else:
            state = "ESTABLISHED" if st_hex == "01" else "UNCONNECTED"
        inode = parts[9]
        pid_info = imap.get(inode)
        rows.append(
            KernelSocketEntry(
                proto=proto,
                local_ip=local_ip,
                local_port=local_port,
                remote_ip=remote_ip,
                remote_port=remote_port,
                state=state,
                inode=inode,
                pid=pid_info[0] if pid_info else None,
                process=pid_info[1] if pid_info else "",
            )
        )
    return rows


def collect_kernel_network_snapshot(
    *,
    proc_root: Path | None = None,
    attribute_pids: bool = True,
) -> KernelNetworkSnapshot:
    """Read Linux kernel /proc/net/{tcp,tcp6,udp,udp6} tables and classify connections."""
    root = Path(proc_root) if proc_root is not None else Path("/proc")
    net_dir = root / "net"
    tables_spec = (
        ("tcp", False),
        ("tcp6", True),
        ("udp", False),
        ("udp6", True),
    )

    inode_map = _build_inode_pid_map(root) if attribute_pids else {}
    tables_read: list[str] = []
    all_entries: list[KernelSocketEntry] = []

    for name, is_v6 in tables_spec:
        tbl_path = net_dir / name
        if not tbl_path.is_file():
            continue
        try:
            content = tbl_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        tables_read.append(name)
        all_entries.extend(parse_proc_net_table(content, proto=name, ipv6=is_v6, inode_map=inode_map))

    if not tables_read:
        return KernelNetworkSnapshot(
            proc_readable=False,
            tables_read=[],
            local_mode_clean=False,
            summary="Kernel socket tables (/proc/net/*) could not be read on this host.",
        )

    outbound_remote: list[dict[str, Any]] = []
    listeners: list[dict[str, Any]] = []
    non_loopback_listeners: list[dict[str, Any]] = []
    loopback_listeners = 0

    for row in all_entries:
        is_tcp = row.proto.startswith("tcp")
        is_listener = (is_tcp and row.state == "LISTEN") or (
            (not is_tcp) and row.state == "UNCONNECTED" and row.local_port > 0 and _is_unspecified_ip(row.remote_ip)
        )
        if is_listener:
            d = row.to_dict()
            listeners.append(d)
            if _is_loopback_ip(row.local_ip):
                loopback_listeners += 1
            else:
                non_loopback_listeners.append(d)
            continue

        # Check active outbound remote endpoints (non-loopback, non-unspecified)
        is_active = (is_tcp and row.state in _ACTIVE_OUTBOUND_TCP_STATES) or (
            (not is_tcp) and row.remote_port > 0 and not _is_unspecified_ip(row.remote_ip)
        )
        if is_active and not _is_loopback_ip(row.remote_ip) and not _is_unspecified_ip(row.remote_ip):
            outbound_remote.append(row.to_dict())

    has_remote = len(outbound_remote) > 0
    local_clean = not has_remote
    if local_clean:
        summary = (
            f"Kernel socket audit ({', '.join(tables_read)}): 0 active non-loopback outbound "
            f"connections; {len(listeners)} listener(s) ({loopback_listeners} loopback, "
            f"{len(non_loopback_listeners)} non-loopback)."
        )
    else:
        endpoints = ", ".join(
            sorted({f"{e['remote_ip']}:{e['remote_port']}" for e in outbound_remote})[:6]
        )
        summary = (
            f"Kernel socket audit ({', '.join(tables_read)}): {len(outbound_remote)} active "
            f"non-loopback outbound connection(s) detected ({endpoints}); "
            f"{len(listeners)} listener(s)."
        )

    return KernelNetworkSnapshot(
        proc_readable=True,
        tables_read=tables_read,
        active_outbound_remote=outbound_remote,
        listening_sockets=listeners,
        non_loopback_listeners=non_loopback_listeners,
        loopback_listeners_count=loopback_listeners,
        has_non_loopback_outbound=has_remote,
        local_mode_clean=local_clean,
        summary=summary,
    )


def kernel_network_receipt_section(proc_root: Path | None = None) -> dict[str, Any]:
    """Return the kernel network monitor section for the Weekly Privacy Receipt."""
    snap = collect_kernel_network_snapshot(proc_root=proc_root)
    return snap.to_dict()
