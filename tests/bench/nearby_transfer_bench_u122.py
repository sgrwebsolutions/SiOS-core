#!/usr/bin/env python3
"""Frozen unseen benchmark for SiOS Upgrade 122 (ADR 0195): encrypted nearby file transfer.

Frozen before implementation/tuning. Do not edit cases after the freeze hash is recorded.
Uses real loopback TLS and loopback UDP only — no external network, no speech engines.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_peer(root: Path, label: str) -> tuple[Path, Path]:
    home = root / f"home_{label}"
    base = root / f"sios_{label}"
    (home / "Downloads").mkdir(parents=True, exist_ok=True)
    (home / "Documents").mkdir(parents=True, exist_ok=True)
    base.mkdir(parents=True, exist_ok=True)
    (home / "Downloads" / "alpha_notes.pdf").write_bytes(b"encrypted-transfer-payload-u122")
    return home, base


def _http_get(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), b""
    except Exception:
        return 0, b""


def main() -> int:
    os.environ["SIOS_LLM"] = "mock"
    os.environ["SIOS_COMFORT"] = "off"
    os.environ["SIOS_ROOT"] = str(ROOT)

    results: dict[str, dict[str, Any]] = {}

    def case(name: str, fn: Any) -> None:
        try:
            ok, detail = fn()
        except Exception as exc:  # noqa: BLE001
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        results[name] = {"ok": bool(ok), "detail": detail}

    def _nt() -> Any:
        from sios.core import nearby_transfer as nt

        return nt

    def _sp() -> Any:
        from sios.core import send_to_people as sp

        return sp

    def device_identity_private() -> tuple[bool, Any]:
        nt = _nt()
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            id1 = nt.ensure_device_identity(base)
            id2 = nt.ensure_device_identity(base)
            fp = str(id1.get("fingerprint") or "")
            key_p = Path(str(id1.get("key_path") or ""))
            cert_p = Path(str(id1.get("cert_path") or ""))
            ok = (
                bool(re.fullmatch(r"[0-9a-f]{64}", fp))
                and fp == id2.get("fingerprint")
                and key_p.is_file()
                and cert_p.is_file()
                and stat.S_IMODE(key_p.stat().st_mode) == 0o600
                and stat.S_IMODE(cert_p.stat().st_mode) == 0o600
            )
            return ok, {"fp_len": len(fp), "stable": fp == id2.get("fingerprint")}

    def plain_http_rejected() -> tuple[bool, Any]:
        nt = _nt()
        with tempfile.TemporaryDirectory() as td:
            home, base = _make_peer(Path(td), "b")
            port = _free_port()
            srv = nt.NearbyTLSServer(base, home, host="127.0.0.1", port=port)
            srv.start()
            try:
                nt.set_inbox_config(base, enabled=True, port=port)
                rejected = False
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                    conn.request("POST", "/sios-inbox", body=b"plain", headers={"X-SiOS-Filename": "plain.txt"})
                    resp = conn.getresponse()
                    rejected = resp.status >= 400
                    conn.close()
                except Exception:
                    rejected = True
                saved = (home / "Downloads" / "SiOS Received" / "plain.txt").exists()
                return rejected and not saved, {"rejected": rejected, "saved": saved}
            finally:
                srv.stop()

    def unpaired_client_rejected() -> tuple[bool, Any]:
        nt = _nt()
        with tempfile.TemporaryDirectory() as td:
            home_a, base_a = _make_peer(Path(td), "a")
            home_b, base_b = _make_peer(Path(td), "b")
            port = _free_port()
            id_b = nt.ensure_device_identity(base_b)
            srv = nt.NearbyTLSServer(base_b, home_b, host="127.0.0.1", port=port)
            srv.start()
            try:
                nt.set_inbox_config(base_b, enabled=True, port=port)
                ok_send, why = nt.send_file_encrypted(
                    {"host": "127.0.0.1", "port": port, "fingerprint": id_b["fingerprint"]},
                    str(home_a / "Downloads" / "alpha_notes.pdf"),
                    base_dir=base_a,
                )
                saved = (home_b / "Downloads" / "SiOS Received" / "alpha_notes.pdf").exists()
                return (not ok_send) and (not saved), {"ok_send": ok_send, "why": why, "saved": saved}
            finally:
                srv.stop()

    def unpinned_send_refused() -> tuple[bool, Any]:
        sp = _sp()
        with tempfile.TemporaryDirectory() as td:
            home_a, base_a = _make_peer(Path(td), "a")
            os.environ["SIOS_HOME"] = str(base_a)
            ok_send, why = sp._default_device_sender(
                {"host": "127.0.0.1", "port": _free_port()},
                str(home_a / "Downloads" / "alpha_notes.pdf"),
            )
            return (not ok_send), {"ok_send": ok_send, "why": why}

    def wrong_fingerprint_rejected() -> tuple[bool, Any]:
        nt = _nt()
        with tempfile.TemporaryDirectory() as td:
            home_a, base_a = _make_peer(Path(td), "a")
            home_b, base_b = _make_peer(Path(td), "b")
            port = _free_port()
            srv = nt.NearbyTLSServer(base_b, home_b, host="127.0.0.1", port=port)
            srv.start()
            try:
                nt.set_inbox_config(base_b, enabled=True, port=port)
                bad_fp = "0" * 64
                ok_send, why = nt.send_file_encrypted(
                    {"host": "127.0.0.1", "port": port, "fingerprint": bad_fp},
                    str(home_a / "Downloads" / "alpha_notes.pdf"),
                    base_dir=base_a,
                )
                saved = (home_b / "Downloads" / "SiOS Received" / "alpha_notes.pdf").exists()
                return (not ok_send) and (not saved) and ("fingerprint" in why.lower() or "key" in why.lower()), {
                    "ok_send": ok_send,
                    "why": why,
                }
            finally:
                srv.stop()

    def _pair_two_peers(base_a: Path, home_a: Path, base_b: Path, home_b: Path, port_b: int) -> tuple[bool, dict[str, Any]]:
        nt = _nt()
        sp = _sp()
        sp.add_contact("Alex", "alex@example.com", base_dir=base_a)
        sp.add_contact("Sam", "sam@example.com", base_dir=base_b)
        sess = nt.start_pairing("Sam", base_dir=base_b, host="127.0.0.1", port=port_b)
        code = str(sess.get("code") or "")
        req = nt.request_pairing("Alex", "127.0.0.1", port_b, code, base_dir=base_a)
        if not req.get("ok"):
            return False, {"stage": "request", "req": req}
        conf_b = nt.confirm_pairing(sess["session_id"], code, base_dir=base_b)
        if not conf_b.get("ok"):
            return False, {"stage": "confirm_b", "conf_b": conf_b}
        comp_a = nt.complete_pairing(req["session_id"], code, base_dir=base_a)
        if not comp_a.get("ok"):
            return False, {"stage": "complete_a", "comp_a": comp_a}
        return True, {"sess": sess, "req": req, "conf_b": conf_b, "comp_a": comp_a}

    def short_code_pairing_flow() -> tuple[bool, Any]:
        nt = _nt()
        sp = _sp()
        with tempfile.TemporaryDirectory() as td:
            home_a, base_a = _make_peer(Path(td), "a")
            home_b, base_b = _make_peer(Path(td), "b")
            port_b = _free_port()
            srv = nt.NearbyTLSServer(base_b, home_b, host="127.0.0.1", port=port_b)
            srv.start()
            try:
                ok_pair, info = _pair_two_peers(base_a, home_a, base_b, home_b, port_b)
                ca = sp.find_contact("Alex", base_a) or {}
                cb = sp.find_contact("Sam", base_b) or {}
                id_a = nt.ensure_device_identity(base_a)
                id_b = nt.ensure_device_identity(base_b)
                fp_a_pinned = (ca.get("device") or {}).get("fingerprint")
                fp_b_pinned = (cb.get("device") or {}).get("fingerprint")
                mode_a = stat.S_IMODE((base_a / "contacts.json").stat().st_mode)
                mode_b = stat.S_IMODE((base_b / "contacts.json").stat().st_mode)
                ok = (
                    ok_pair
                    and fp_a_pinned == id_b["fingerprint"]
                    and fp_b_pinned == id_a["fingerprint"]
                    and mode_a == 0o600
                    and mode_b == 0o600
                )
                return ok, {"ok_pair": ok_pair, "a_has_b": fp_a_pinned == id_b["fingerprint"], "b_has_a": fp_b_pinned == id_a["fingerprint"]}
            finally:
                srv.stop()

    def pairing_code_single_use() -> tuple[bool, Any]:
        nt = _nt()
        with tempfile.TemporaryDirectory() as td:
            home_a, base_a = _make_peer(Path(td), "a")
            home_b, base_b = _make_peer(Path(td), "b")
            home_c, base_c = _make_peer(Path(td), "c")
            port_b = _free_port()
            srv = nt.NearbyTLSServer(base_b, home_b, host="127.0.0.1", port=port_b)
            srv.start()
            try:
                ok_pair, info = _pair_two_peers(base_a, home_a, base_b, home_b, port_b)
                code = str((info.get("sess") or {}).get("code") or "")
                _sp().add_contact("Alex", base_dir=base_c)
                again = nt.request_pairing("Alex", "127.0.0.1", port_b, code, base_dir=base_c)
                return ok_pair and (not again.get("ok")), {"ok_pair": ok_pair, "again": again}
            finally:
                srv.stop()

    def pairing_code_expires() -> tuple[bool, Any]:
        nt = _nt()
        with tempfile.TemporaryDirectory() as td:
            home_a, base_a = _make_peer(Path(td), "a")
            home_b, base_b = _make_peer(Path(td), "b")
            port_b = _free_port()
            srv = nt.NearbyTLSServer(base_b, home_b, host="127.0.0.1", port=port_b)
            srv.start()
            try:
                _sp().add_contact("Alex", base_dir=base_a)
                _sp().add_contact("Sam", base_dir=base_b)
                sess = nt.start_pairing("Sam", base_dir=base_b, host="127.0.0.1", port=port_b, ttl_s=0.05)
                time.sleep(0.1)
                req = nt.request_pairing("Alex", "127.0.0.1", port_b, sess["code"], base_dir=base_a)
                return not req.get("ok"), {"req": req}
            finally:
                srv.stop()

    def pairing_wrong_code_fails() -> tuple[bool, Any]:
        nt = _nt()
        with tempfile.TemporaryDirectory() as td:
            home_a, base_a = _make_peer(Path(td), "a")
            home_b, base_b = _make_peer(Path(td), "b")
            port_b = _free_port()
            srv = nt.NearbyTLSServer(base_b, home_b, host="127.0.0.1", port=port_b)
            srv.start()
            try:
                _sp().add_contact("Alex", base_dir=base_a)
                _sp().add_contact("Sam", base_dir=base_b)
                sess = nt.start_pairing("Sam", base_dir=base_b, host="127.0.0.1", port=port_b)
                wrong = "000-000" if sess["code"] != "000-000" else "999-999"
                r1 = nt.request_pairing("Alex", "127.0.0.1", port_b, wrong, base_dir=base_a)
                return not r1.get("ok"), {"r1": r1}
            finally:
                srv.stop()

    def pairing_qr_private() -> tuple[bool, Any]:
        nt = _nt()
        with tempfile.TemporaryDirectory() as td:
            _home_b, base_b = _make_peer(Path(td), "b")
            sess = nt.start_pairing("Sam", base_dir=base_b, host="127.0.0.1", port=_free_port())
            qr_path = Path(str(sess.get("qr_svg") or ""))
            ok = (
                qr_path.is_file()
                and stat.S_IMODE(qr_path.stat().st_mode) == 0o600
                and "<svg" in qr_path.read_text(encoding="utf-8")
            )
            return ok, {"qr_svg": str(qr_path)}

    def encrypted_transfer_roundtrip() -> tuple[bool, Any]:
        nt = _nt()
        sp = _sp()
        with tempfile.TemporaryDirectory() as td:
            home_a, base_a = _make_peer(Path(td), "a")
            home_b, base_b = _make_peer(Path(td), "b")
            port_b = _free_port()
            srv = nt.NearbyTLSServer(base_b, home_b, host="127.0.0.1", port=port_b)
            srv.start()
            try:
                nt.set_inbox_config(base_b, enabled=True, port=port_b)
                ok_pair, info = _pair_two_peers(base_a, home_a, base_b, home_b, port_b)
                if not ok_pair:
                    return False, info
                os.environ["SIOS_HOME"] = str(base_a)
                sp.set_device_sender(None)
                res = sp.execute_confirmed_send(
                    {
                        "path": str(home_a / "Downloads" / "alpha_notes.pdf"),
                        "recipient": "Alex",
                        "channel": "device",
                    },
                    base_dir=base_a,
                    home_dir=home_a,
                )
                got = home_b / "Downloads" / "SiOS Received" / "alpha_notes.pdf"
                ok = (
                    bool(res.get("sent"))
                    and got.is_file()
                    and got.read_bytes() == b"encrypted-transfer-payload-u122"
                    and stat.S_IMODE(got.stat().st_mode) == 0o600
                )
                return ok, {"res": res, "got_exists": got.is_file()}
            finally:
                srv.stop()

    def encrypted_transfer_blocks_traversal() -> tuple[bool, Any]:
        nt = _nt()
        with tempfile.TemporaryDirectory() as td:
            home_a, base_a = _make_peer(Path(td), "a")
            home_b, base_b = _make_peer(Path(td), "b")
            port_b = _free_port()
            srv = nt.NearbyTLSServer(base_b, home_b, host="127.0.0.1", port=port_b)
            srv.start()
            try:
                nt.set_inbox_config(base_b, enabled=True, port=port_b)
                ok_pair, info = _pair_two_peers(base_a, home_a, base_b, home_b, port_b)
                if not ok_pair:
                    return False, info
                id_b = nt.ensure_device_identity(base_b)
                ok_send, why = nt.send_file_encrypted(
                    {"host": "127.0.0.1", "port": port_b, "fingerprint": id_b["fingerprint"]},
                    str(home_a / "Downloads" / "alpha_notes.pdf"),
                    base_dir=base_a,
                    filename_override="../../evil_u122.txt",
                )
                safe_got = home_b / "Downloads" / "SiOS Received" / "evil_u122.txt"
                escaped = (home_b / "evil_u122.txt").exists()
                return ok_send and safe_got.is_file() and (not escaped), {"ok_send": ok_send, "why": why, "escaped": escaped}
            finally:
                srv.stop()

    def discovery_off_by_default() -> tuple[bool, Any]:
        nt = _nt()
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            off0 = not nt.discovery_enabled(base)
            nt.set_discovery_enabled(True, base)
            on1 = nt.discovery_enabled(base)
            nt.set_discovery_enabled(False, base)
            off2 = not nt.discovery_enabled(base)
            mode = stat.S_IMODE((base / "send_inbox.json").stat().st_mode)
            return off0 and on1 and off2 and mode == 0o600, {"off0": off0, "on1": on1, "off2": off2}

    def discovery_loopback_finds_peer() -> tuple[bool, Any]:
        nt = _nt()
        with tempfile.TemporaryDirectory() as td:
            _ha, base_a = _make_peer(Path(td), "a")
            _hb, base_b = _make_peer(Path(td), "b")
            udp_port = _free_udp_port()
            nt.set_discovery_enabled(True, base_a)
            nt.set_discovery_enabled(True, base_b)
            id_b = nt.ensure_device_identity(base_b)
            disc_a = nt.NearbyDiscovery(base_a, bind_host="127.0.0.1", udp_port=udp_port, target_host="127.0.0.1")
            disc_a.start_listener()
            try:
                nt.send_discovery_beacon(base_b, target_host="127.0.0.1", udp_port=udp_port, inbox_port=47821)
                deadline = time.time() + 2.0
                peers: list[dict[str, Any]] = []
                while time.time() < deadline:
                    peers = disc_a.list_peers()
                    if any(p.get("device_id") == id_b["device_id"] for p in peers):
                        break
                    time.sleep(0.05)
                found = any(p.get("device_id") == id_b["device_id"] for p in peers)
                return found, {"peers": peers}
            finally:
                disc_a.stop()

    def discovery_never_auto_pairs() -> tuple[bool, Any]:
        nt = _nt()
        sp = _sp()
        with tempfile.TemporaryDirectory() as td:
            _ha, base_a = _make_peer(Path(td), "a")
            _hb, base_b = _make_peer(Path(td), "b")
            udp_port = _free_udp_port()
            nt.set_discovery_enabled(True, base_a)
            disc_a = nt.NearbyDiscovery(base_a, bind_host="127.0.0.1", udp_port=udp_port, target_host="127.0.0.1")
            disc_a.start_listener()
            try:
                nt.send_discovery_beacon(base_b, target_host="127.0.0.1", udp_port=udp_port, inbox_port=47821)
                time.sleep(0.2)
                contacts = sp.load_contacts(base_a)
                return len(contacts) == 0, {"contacts": contacts}
            finally:
                disc_a.stop()

    def _spawn_service(base: Path, home: Path, inbox_port: int, link_port: int) -> subprocess.Popen[str]:
        env = dict(os.environ)
        env["SIOS_HOME"] = str(base)
        env["HOME"] = str(home)
        env["PYTHONPATH"] = str(ROOT / "src")
        return subprocess.Popen(
            [
                sys.executable,
                "-m",
                "sios.core.nearby_service",
                "--host",
                "127.0.0.1",
                "--inbox-port",
                str(inbox_port),
                "--link-port",
                str(link_port),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def _wait_service_state(base: Path, timeout: float = 4.0) -> dict[str, Any]:
        p = base / "nearby_service.json"
        deadline = time.time() + timeout
        while time.time() < deadline:
            if p.is_file():
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    if data.get("pid") and data.get("link_port"):
                        return data
                except ValueError:
                    pass
            time.sleep(0.05)
        return {}

    def persistent_service_survives_ui_restart() -> tuple[bool, Any]:
        nt = _nt()
        sp = _sp()
        from sios.ui.web_shell import BreathShellBridge

        with tempfile.TemporaryDirectory() as td:
            home, base = _make_peer(Path(td), "svc")
            inbox_port = _free_port()
            link_port = _free_port()
            nt.set_inbox_config(base, enabled=True, port=inbox_port)
            proc = _spawn_service(base, home, inbox_port, link_port)
            try:
                state = _wait_service_state(base)
                if not state:
                    return False, {"state": state}
                # Create UI bridge, make share link, destroy UI bridge, create new UI bridge
                b1 = BreathShellBridge(base_dir=base)
                del b1
                link = sp.create_share_link(str(home / "Downloads" / "alpha_notes.pdf"), "Alex", base_dir=base)
                url = str(link.get("url") or "").replace(sp._lan_ip(), "127.0.0.1")
                b2 = BreathShellBridge(base_dir=base)
                del b2
                st1, body1 = _http_get(url)
                st2, _ = _http_get(url)
                ok = (
                    f":{link_port}/s/" in url
                    and st1 == 200
                    and body1 == b"encrypted-transfer-payload-u122"
                    and st2 == 410
                )
                return ok, {"url": url, "st1": st1, "st2": st2}
            finally:
                proc.terminate()
                proc.wait(timeout=5)

    def service_link_persists_token_hash_only() -> tuple[bool, Any]:
        sp = _sp()
        with tempfile.TemporaryDirectory() as td:
            home, base = _make_peer(Path(td), "persist")
            inbox_port = _free_port()
            link_port = _free_port()
            p1 = _spawn_service(base, home, inbox_port, link_port)
            try:
                if not _wait_service_state(base):
                    return False, {"err": "service1 did not start"}
                link = sp.create_share_link(str(home / "Downloads" / "alpha_notes.pdf"), "Alex", base_dir=base)
                url = str(link.get("url") or "").replace(sp._lan_ip(), "127.0.0.1")
                token = url.rsplit("/", 1)[1]
                raw = (base / "share_links.json").read_text(encoding="utf-8")
                mode = stat.S_IMODE((base / "share_links.json").stat().st_mode)
                hash_only = token not in raw and hashlib.sha256(token.encode("ascii")).hexdigest() in raw
            finally:
                p1.terminate()
                p1.wait(timeout=5)
            # Restart service and verify link still works!
            p2 = _spawn_service(base, home, inbox_port, link_port)
            try:
                if not _wait_service_state(base):
                    return False, {"err": "service2 did not start"}
                st1, body1 = _http_get(url)
                ok = hash_only and mode == 0o600 and st1 == 200 and body1 == b"encrypted-transfer-payload-u122"
                return ok, {"hash_only": hash_only, "mode": oct(mode), "st1": st1}
            finally:
                p2.terminate()
                p2.wait(timeout=5)

    def service_inbox_autostart_gated() -> tuple[bool, Any]:
        nt = _nt()
        with tempfile.TemporaryDirectory() as td:
            home, base = _make_peer(Path(td), "gate")
            inbox_port = _free_port()
            link_port = _free_port()
            # Default: inbox disabled -> port must NOT be open
            p1 = _spawn_service(base, home, inbox_port, link_port)
            try:
                state1 = _wait_service_state(base)
                closed_when_off = False
                try:
                    with socket.create_connection(("127.0.0.1", inbox_port), timeout=0.5):
                        closed_when_off = False
                except OSError:
                    closed_when_off = True
            finally:
                p1.terminate()
                p1.wait(timeout=5)
            # Enabled -> TLS inbox port MUST be open
            nt.set_inbox_config(base, enabled=True, port=inbox_port)
            p2 = _spawn_service(base, home, inbox_port, link_port)
            try:
                state2 = _wait_service_state(base)
                open_when_on = False
                try:
                    cctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                    cctx.check_hostname = False
                    cctx.verify_mode = ssl.CERT_NONE
                    with cctx.wrap_socket(socket.create_connection(("127.0.0.1", inbox_port), timeout=1.0)) as ss:
                        open_when_on = bool(ss.getpeercert(binary_form=True))
                except OSError:
                    open_when_on = False
            finally:
                p2.terminate()
                p2.wait(timeout=5)
            return bool(state1) and bool(state2) and closed_when_off and open_when_on, {
                "closed_when_off": closed_when_off,
                "open_when_on": open_when_on,
            }

    def systemd_user_unit_present() -> tuple[bool, Any]:
        nt = _nt()
        unit = str(nt.render_user_service_unit())
        iso_script = (ROOT / "scripts" / "build_iso.sh").read_text(encoding="utf-8")
        ok = (
            "sios.core.nearby_service" in unit
            and "NoNewPrivileges=yes" in unit
            and "sios-nearby.service" in iso_script
        )
        return ok, {"has_unit": "sios.core.nearby_service" in unit, "in_iso": "sios-nearby.service" in iso_script}

    def voice_and_cc_pairing_commands() -> tuple[bool, Any]:
        sp = _sp()
        with tempfile.TemporaryDirectory() as td:
            _home, base = _make_peer(Path(td), "cmd")
            r_code = sp.handle_contacts_command("show my pairing code", base)
            r_don = sp.handle_contacts_command("turn on nearby device discovery", base)
            r_doff = sp.handle_contacts_command("turn off nearby device discovery", base)
            st_api, body_api = sp.contacts_api(base, {"action": "start_pairing", "name": "Alex"})
            ok = (
                isinstance(r_code, dict)
                and bool(re.search(r"\d{3}-\d{3}", str(r_code.get("reply") or "")))
                and isinstance(r_don, dict)
                and isinstance(r_doff, dict)
                and st_api == 200
                and bool(re.fullmatch(r"\d{3}-\d{3}", str(body_api.get("code") or "")))
            )
            return ok, {"r_code": (r_code or {}).get("reply"), "st_api": st_api, "code": body_api.get("code")}

    case("device_identity_private", device_identity_private)
    case("plain_http_rejected", plain_http_rejected)
    case("unpaired_client_rejected", unpaired_client_rejected)
    case("unpinned_send_refused", unpinned_send_refused)
    case("wrong_fingerprint_rejected", wrong_fingerprint_rejected)
    case("short_code_pairing_flow", short_code_pairing_flow)
    case("pairing_code_single_use", pairing_code_single_use)
    case("pairing_code_expires", pairing_code_expires)
    case("pairing_wrong_code_fails", pairing_wrong_code_fails)
    case("pairing_qr_private", pairing_qr_private)
    case("encrypted_transfer_roundtrip", encrypted_transfer_roundtrip)
    case("encrypted_transfer_blocks_traversal", encrypted_transfer_blocks_traversal)
    case("discovery_off_by_default", discovery_off_by_default)
    case("discovery_loopback_finds_peer", discovery_loopback_finds_peer)
    case("discovery_never_auto_pairs", discovery_never_auto_pairs)
    case("persistent_service_survives_ui_restart", persistent_service_survives_ui_restart)
    case("service_link_persists_token_hash_only", service_link_persists_token_hash_only)
    case("service_inbox_autostart_gated", service_inbox_autostart_gated)
    case("systemd_user_unit_present", systemd_user_unit_present)
    case("voice_and_cc_pairing_commands", voice_and_cc_pairing_commands)

    passed = sum(1 for v in results.values() if v["ok"])
    total = len(results)
    out = {"passed": passed, "total": total, "results": results}
    print(json.dumps(out, indent=2))
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
