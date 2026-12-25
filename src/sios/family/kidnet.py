"""Per-UID kid DNS enforcement with nftables (ADR 0062)."""

from __future__ import annotations

import subprocess
import sys
from typing import Iterable

DOH_DOT_IPS = (
    "1.1.1.1",
    "1.0.0.1",
    "8.8.8.8",
    "8.8.4.4",
    "9.9.9.9",
    "149.112.112.112",
)


def _nft(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sudo", "-n", "nft", *args], capture_output=True, text=True, check=False)


def clear_kid_filter() -> None:
    _nft(["delete", "table", "ip", "sios_kid"])
    _nft(["delete", "table", "ip6", "sios_kid"])
    _nft(["delete", "table", "inet", "sios_kid"])


def apply_kid_filter(uids: Iterable[int], *, dns_port: int = 5354, doh_ips: Iterable[str] = DOH_DOT_IPS) -> dict:
    clear_kid_filter()
    uid_list = [int(u) for u in uids]
    if not uid_list:
        return {"ok": False, "message": "no kid uids"}
    _nft(["add", "table", "ip", "sios_kid"])
    _nft(["add", "chain", "ip", "sios_kid", "output", "{", "type", "nat", "hook", "output", "priority", "-100", ";", "}"])
    _nft(["add", "table", "ip6", "sios_kid"])
    _nft(["add", "chain", "ip6", "sios_kid", "output", "{", "type", "nat", "hook", "output", "priority", "-100", ";", "}"])
    _nft(["add", "table", "inet", "sios_kid"])
    _nft(["add", "chain", "inet", "sios_kid", "output", "{", "type", "filter", "hook", "output", "priority", "0", ";", "}"])
    errors = []
    for uid in uid_list:
        for proto in ("udp", "tcp"):
            proc = _nft([
                "add", "rule", "ip", "sios_kid", "output",
                "meta", "skuid", str(uid), proto, "dport", "53", "redirect", "to", f":{dns_port}",
            ])
            if proc.returncode != 0:
                errors.append(proc.stderr.strip())
        for proto in ("udp", "tcp"):
            proc = _nft([
                "add", "rule", "ip6", "sios_kid", "output",
                "meta", "skuid", str(uid), proto, "dport", "53", "redirect", "to", f":{dns_port}",
            ])
            if proc.returncode != 0:
                errors.append(proc.stderr.strip())
        for proto, port in (("tcp", "853"), ("udp", "853")):
            proc = _nft([
                "add", "rule", "inet", "sios_kid", "output",
                "meta", "skuid", str(uid), proto, "dport", port, "drop",
            ])
            if proc.returncode != 0:
                errors.append(proc.stderr.strip())
        for ip in doh_ips:
            proc = _nft([
                "add", "rule", "inet", "sios_kid", "output",
                "meta", "skuid", str(uid), "ip", "daddr", ip, "tcp", "dport", "443", "drop",
            ])
            if proc.returncode != 0:
                errors.append(proc.stderr.strip())
    rules = _nft(["list", "ruleset"]).stdout
    return {"ok": not errors, "uids": uid_list, "errors": errors, "rules": rules}

def ensure_filter_process(port: int = 5354) -> dict:
    import socket

    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.bind(("127.0.0.1", port))
        free = True
    except OSError:
        free = False
    finally:
        probe.close()
    if not free:
        return {"ok": True, "started": False, "port": port}
    proc = subprocess.Popen(
        [sys.executable, "-m", "sios.family.dnsfilter", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return {"ok": True, "started": True, "pid": proc.pid, "port": port}
