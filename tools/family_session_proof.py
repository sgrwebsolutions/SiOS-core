#!/usr/bin/env python3
"""Proofs for real UID sessions and per-UID kid DNS filtering."""

from __future__ import annotations

import json
import os
import pwd
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sios.family.dnsfilter import SafeDnsFilter
from sios.family.kidnet import apply_kid_filter, clear_kid_filter
from sios.family.profiles import FamilyStore
from sios.family.session import SessionManager


def dns_query(user: str, server: str, name: str = "example.com") -> str:
    code = r'''
import socket, struct, sys
name=sys.argv[1]; server=sys.argv[2]
header=struct.pack("!HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0)
q=b"".join(bytes([len(p)])+p.encode() for p in name.split("."))+b"\x00"
pkt=header+q+struct.pack("!HH", 1, 1)
s=socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(3)
try:
    s.sendto(pkt, (server, 53))
    data,_=s.recvfrom(4096)
    print("rcode", data[3] & 0x0f, "ancount", struct.unpack("!H", data[6:8])[0])
except Exception as e:
    print(type(e).__name__, e)
'''
    proc = subprocess.run(["sudo", "-n", "-u", user, "python3", "-c", code, name, server], capture_output=True, text=True)
    return (proc.stdout + proc.stderr).strip()


def doh(user: str) -> dict:
    proc = subprocess.run(
        ["sudo", "-n", "-u", user, "curl", "-sS", "-m", "5", "-o", "/dev/null", "-w", "%{http_code}", "https://1.1.1.1/dns-query?name=example.com&type=A"],
        capture_output=True,
        text=True,
    )
    return {"exit": proc.returncode, "http": proc.stdout, "err": proc.stderr.strip()[:180]}


def dot(user: str) -> str:
    code = "import socket\ns=socket.socket(); s.settimeout(3)\ntry:\n    s.connect(('1.1.1.1', 853)); print('connected')\nexcept Exception as e:\n    print(type(e).__name__, e)\n"
    proc = subprocess.run(["sudo", "-n", "-u", user, "python3", "-c", code], capture_output=True, text=True)
    return (proc.stdout + proc.stderr).strip()


def main() -> int:
    base = Path("/tmp/sios-session-proof")
    base.mkdir(exist_ok=True)
    os.environ["SIOS_HOME"] = str(base)
    store = FamilyStore(base, create_unix_users=True)
    for name, role, pin in (("OwnerSeat", "owner", "4821"), ("LeoSeat", "kid", "5930")):
        if store.get(name) is None:
            store.add_profile(name, pin, role=role)
    manager = SessionManager(base)
    owner = manager.activate("OwnerSeat", store)
    leo = manager.activate("LeoSeat", store)
    shell = manager.call("sios-leoseat", {"op": "shell"})
    files = manager.call("sios-leoseat", {"op": "write_file", "name": "leo.txt", "text": "hi"})
    model = manager.call("sios-leoseat", {"op": "personal_model", "text": "usual"})
    app = manager.call("sios-leoseat", {"op": "app"})
    expected = pwd.getpwnam("sios-leoseat").pw_uid
    session_ok = (
        leo.get("session_uid") == expected
        and shell.get("stdout", "").splitlines()[0] == str(expected)
        and files.get("owner_uid") == expected
        and model.get("owner_uid") == expected
        and app.get("app_uid") == expected
        and bool((leo.get("previous_locked") or {}).get("locked"))
        and (leo.get("previous_locked") or {}).get("proc_state") == "T"
    )

    kid_uid = pwd.getpwnam("sios-leoseat").pw_uid
    filt = SafeDnsFilter(listen=("127.0.0.1", 5354), blocklist=("example.com",))
    filt.start()
    applied = apply_kid_filter([kid_uid], dns_port=5354)
    dns = {
        "kid_1_1_1_1": dns_query("sios-leoseat", "1.1.1.1"),
        "kid_8_8_8_8": dns_query("sios-leoseat", "8.8.8.8"),
        "owner_1_1_1_1": dns_query("sios-ownerseat", "1.1.1.1"),
        "kid_doh": doh("sios-leoseat"),
        "owner_doh": doh("sios-ownerseat"),
        "kid_dot": dot("sios-leoseat"),
        "owner_dot": dot("sios-ownerseat"),
        "filter_applied": applied["ok"],
        "blocked_count": filt.blocked_count,
    }
    clear_kid_filter()
    filt.stop()
    dns_ok = (
        dns["kid_1_1_1_1"].startswith("rcode 3")
        and dns["kid_8_8_8_8"].startswith("rcode 3")
        and dns["owner_1_1_1_1"].startswith("rcode 0")
        and dns["kid_doh"]["exit"] != 0
        and dns["owner_doh"]["exit"] == 0
        and "connected" not in dns["kid_dot"]
        and dns["owner_dot"] == "connected"
    )
    report = {"session": {"owner": owner, "leo": leo, "shell": shell, "files": files, "personal_model": model, "app": app, "ok": session_ok}, "dns": dns, "dns_ok": dns_ok}
    print(json.dumps(report, indent=2))
    manager.stop_all()
    return 0 if session_ok and dns_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
