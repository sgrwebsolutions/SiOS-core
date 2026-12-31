"""Unit tests for Upgrade 124 (ADR 0197): real offline detection, bwrap XAUTHORITY, natural Wine-missing reply."""

from __future__ import annotations

import json
import os
import struct
import tempfile
import time
import unittest
from pathlib import Path

from sios.offline.config import OfflineSettings, save_offline_settings
from sios.offline.connectivity import (
    ConnectivityProbes,
    _default_has_default_route,
    _default_mother_host_getter,
    check_connectivity,
    clear_connectivity_cache,
    is_offline,
    with_connectivity_probes,
)
from sios.opener.resolve import Opener


def _pe_bytes() -> bytes:
    dos = bytearray(0x80)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, 0x80)
    return bytes(dos) + b"PE\x00\x00" + struct.pack("<H", 0x8664) + b"\x00" * 64


class TestRealOfflineDetection(unittest.TestCase):
    def setUp(self) -> None:
        self._env_backup = dict(os.environ)
        os.environ.pop("SIOS_OFFLINE", None)
        clear_connectivity_cache()

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._env_backup)
        clear_connectivity_cache()

    def test_env_overrides(self) -> None:
        online_probes = ConnectivityProbes(
            nmcli_state=lambda _t: "connected",
            has_default_route=lambda: True,
            mode_getter=lambda: "local",
        )
        os.environ["SIOS_OFFLINE"] = "1"
        self.assertTrue(is_offline(probes=online_probes, force_refresh=True))

        offline_probes = ConnectivityProbes(
            nmcli_state=lambda _t: "disconnected",
            has_default_route=lambda: False,
            mode_getter=lambda: "local",
        )
        os.environ["SIOS_OFFLINE"] = "0"
        self.assertFalse(is_offline(probes=offline_probes, force_refresh=True))

    def test_offline_setting_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            os.environ["SIOS_HOME"] = str(base)
            save_offline_settings(OfflineSettings(offline_mode=True), base / "offline")
            probes = ConnectivityProbes(
                nmcli_state=lambda _t: "connected",
                has_default_route=lambda: True,
                mode_getter=lambda: "local",
            )
            st = check_connectivity(probes=probes, force_refresh=True)
            self.assertFalse(st.online)
            self.assertEqual(st.source, "offline_setting")

    def test_nmcli_states_without_outbound_probes(self) -> None:
        probed: list[str] = []
        for state, expected in [
            ("connected", True),
            ("connected (global)", True),
            ("disconnected", False),
            ("asleep", False),
            ("connected (local only)", False),
            ("connected (site only)", False),
        ]:
            clear_connectivity_cache()
            probes = ConnectivityProbes(
                nmcli_state=lambda _t, s=state: s,
                has_default_route=lambda: True,
                tcp_probe=lambda h, p, _t: (probed.append(f"{h}:{p}") or True),
                mode_getter=lambda: "connected",
            )
            st = check_connectivity(probes=probes, force_refresh=True)
            self.assertEqual(st.online, expected, f"state={state}")
            self.assertEqual(st.source, "nmcli")
            self.assertFalse(st.probed_network)
        self.assertEqual(probed, [])

    def test_proc_net_route_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "route"
            p.write_text(
                "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
                "eth0\t00000000\t01001EAC\t0003\t0\t0\t0\t00000000\n",
                encoding="utf-8",
            )
            self.assertTrue(_default_has_default_route(route_path=p, sys_net_root=Path(td) / "none"))

            p.write_text(
                "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
                "eth0\t00001EAC\t00000000\t0001\t0\t0\t0\t00FFFFFF\n",
                encoding="utf-8",
            )
            self.assertFalse(_default_has_default_route(route_path=p, sys_net_root=Path(td) / "none"))

    def test_local_mode_never_probes_network(self) -> None:
        probed: list[str] = []
        probes = ConnectivityProbes(
            nmcli_state=lambda _t: None,
            has_default_route=lambda: True,
            tcp_probe=lambda h, p, _t: (probed.append(f"{h}:{p}") or False),
            mode_getter=lambda: "local",
        )
        st = check_connectivity(probes=probes, force_refresh=True)
        self.assertTrue(st.online)
        self.assertFalse(st.probed_network)
        self.assertEqual(probed, [])

    def test_connected_mode_probes_mother_host(self) -> None:
        seen: list[tuple[str, int, float]] = []
        probes = ConnectivityProbes(
            nmcli_state=lambda _t: None,
            has_default_route=lambda: True,
            tcp_probe=lambda h, p, t: (seen.append((h, p, t)) or False),
            mode_getter=lambda: "connected",
            mother_host_getter=lambda: "github.com",
        )
        st = check_connectivity(probes=probes, force_refresh=True, timeout_s=0.2)
        self.assertFalse(st.online)
        self.assertTrue(st.probed_network)
        self.assertEqual(st.source, "mother_probe")
        self.assertEqual(seen[0][0], "github.com")
        self.assertEqual(seen[0][1], 443)
        self.assertLessEqual(seen[0][2], 0.25)

    def test_mother_host_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            os.environ["SIOS_HOME"] = td
            from sios.config import update_config

            update_config(mother_remote="https://code.example.org/org/repo.git")
            self.assertEqual(_default_mother_host_getter(), "code.example.org")
            update_config(mother_remote="git@git.example.net:org/repo.git")
            self.assertEqual(_default_mother_host_getter(), "git.example.net")

    def test_cache_and_latency_bound(self) -> None:
        now = [50.0]
        calls = [0]

        def nm(_t: float) -> str:
            calls[0] += 1
            return "connected"

        probes = ConnectivityProbes(nmcli_state=nm, clock=lambda: now[0], mode_getter=lambda: "local")
        t0 = time.monotonic()
        s1 = check_connectivity(probes=probes, cache_ttl_s=5.0)
        s2 = check_connectivity(probes=probes, cache_ttl_s=5.0)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertTrue(s1.online and s2.online)
        self.assertEqual(calls[0], 1)
        self.assertLess(elapsed_ms, 300.0)


class TestBwrapXauthorityAndNaturalWording(unittest.TestCase):
    def test_bwrap_binds_xauthority_when_file_exists(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            xauth = Path(td) / "Xauthority"
            xauth.write_bytes(b"cookie")
            folder = Path(td) / "downloads"
            managed = Path(td) / "managed"
            folder.mkdir()
            managed.mkdir()
            old = os.environ.get("XAUTHORITY")
            os.environ["XAUTHORITY"] = str(xauth)
            try:
                args = Opener._bwrap(folder, managed)
            finally:
                if old is None:
                    os.environ.pop("XAUTHORITY", None)
                else:
                    os.environ["XAUTHORITY"] = old
            joined = " ".join(args)
            self.assertIn(f"--ro-bind {xauth} {xauth}", joined)

    def test_wine_missing_permission_off_natural_wording(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)
            base = tmp / "sios_home"
            (base / "opener").mkdir(parents=True)
            (dl / "setup.exe").write_bytes(_pe_bytes())
            (base / "opener" / "sim.json").write_text(
                json.dumps({"installed": [], "available": ["wine"], "wine": False, "display": True, "bwrap": True, "fail": []}),
                encoding="utf-8",
            )
            env_backup = dict(os.environ)
            try:
                os.environ["HOME"] = str(home)
                os.environ["SIOS_HOME"] = str(base)
                os.environ["SIOS_LLM"] = "mock"
                os.environ["SIOS_COMFORT"] = "off"
                os.environ["SIOS_PACKAGES"] = "simulate"
                os.environ["SIOS_OPENER_SIMULATE"] = "1"
                os.environ.pop("SIOS_OFFLINE", None)
                from sios.security.priv_helper import set_app_install_permission
                from sios.ui.native_chat import handle_native_chat

                set_app_install_permission(False, base)
                probes = ConnectivityProbes(nmcli_state=lambda _t: "connected", mode_getter=lambda: "local")
                with with_connectivity_probes(probes):
                    rep = str(handle_native_chat("open setup.exe").get("reply") or "")
                self.assertIn("Wine", rep)
                self.assertIn("Control Center", rep)
                self.assertNotIn("Should I leave it until then", rep)
                self.assertNotIn("You can say yes later", rep)
            finally:
                os.environ.clear()
                os.environ.update(env_backup)


if __name__ == "__main__":
    unittest.main()
