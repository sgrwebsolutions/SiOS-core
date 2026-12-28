"""Tests for Upgrade 62: Real-Hardware & Dual-Boot Pre-Flight Readiness Engine (ADR 0138)."""

from __future__ import annotations

import ast
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from sios.core.chat_router import route_chat_message
from sios.core.command_palette import search_palette
from sios.core.hardware_preflight import run_hardware_preflight
from sios.core.human_orchestrator import run_orchestrated_request
from sios.core.nlu_intent import classify_semantic_intent
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer

_GIB = 1024 * 1024 * 1024


def _http_json(
    host: str,
    port: int,
    path: str,
    *,
    token: str | None = None,
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    if token:
        headers["X-SiOS-Token"] = token
    req = Request(f"http://{host}:{port}{path}", headers=headers, method="GET")
    try:
        with urlopen(req, timeout=10) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except ValueError:
            body = {"raw": raw}
        return int(exc.code), body


def _wait_js(expr: str, timeout_ms: int = 8000) -> str:
    return (
        "(async () => { const t0 = Date.now();"
        f" while (!({expr})) {{ if (Date.now() - t0 > {timeout_ms}) throw new Error('timeout'); await new Promise(r => setTimeout(r, 40)); }}"
        " return true; })()"
    )


class TestHardwarePreflight(unittest.TestCase):
    def test_live_host_preflight_structure_and_speed(self) -> None:
        t0 = time.perf_counter()
        res = run_hardware_preflight()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(res["ok"])
        self.assertIn(res["verdict"], {"ready", "ready_with_notes", "not_supported"})
        self.assertIn(res["recommended_install_mode"], {"linux_app", "alongside", "replace", "unsupported"})
        self.assertEqual(len(res["checks"]), 7)
        check_ids = [c["id"] for c in res["checks"]]
        self.assertEqual(
            check_ids,
            [
                "architecture",
                "firmware_secure_boot",
                "dual_boot_safety",
                "battery_power",
                "storage_space",
                "peripherals_drivers",
                "performance_tier",
            ],
        )
        self.assertTrue(res["plain_summary"])
        self.assertLess(elapsed_ms, 500.0)

    def test_apple_silicon_arm64_not_supported(self) -> None:
        res = run_hardware_preflight(
            probes={
                "arch": "arm64",
                "system": "Darwin",
                "efi_exists": True,
                "secure_boot": False,
                "lsblk_devices": [],
                "power_supplies": [],
                "free_bytes": 120 * _GIB,
                "total_disk_bytes": 512 * _GIB,
                "net_interfaces": [{"name": "wlan0", "wireless": True}],
                "pci_vendors": [],
                "drm_cards": ["card0"],
                "audio_cards": ["0 [Audio]: Apple"],
                "bluetooth_adapters": ["hci0"],
                "cpu_cores": 8,
                "ram_mb": 16384,
            }
        )
        self.assertEqual(res["verdict"], "not_supported")
        self.assertEqual(res["recommended_install_mode"], "unsupported")
        self.assertIn("Apple Silicon", res["plain_summary"])

    def test_windows_bitlocker_secure_boot_dual_boot_notes(self) -> None:
        res = run_hardware_preflight(
            probes={
                "arch": "x86_64",
                "system": "Linux",
                "efi_exists": True,
                "secure_boot": True,
                "lsblk_devices": [
                    {
                        "name": "nvme0n1",
                        "type": "disk",
                        "children": [
                            {"name": "nvme0n1p1", "fstype": "vfat", "parttypename": "EFI System"},
                            {"name": "nvme0n1p2", "fstype": "BitLocker", "parttypename": "Microsoft basic data"},
                        ],
                    }
                ],
                "power_supplies": [{"name": "AC", "type": "Mains", "online": 1}],
                "free_bytes": 64 * _GIB,
                "total_disk_bytes": 512 * _GIB,
                "net_interfaces": [{"name": "wlan0", "wireless": True}],
                "pci_vendors": ["0x8086"],
                "drm_cards": ["card0"],
                "audio_cards": ["0 [PCH]: HDA-Intel"],
                "bluetooth_adapters": ["hci0"],
                "cpu_cores": 4,
                "ram_mb": 8192,
            }
        )
        self.assertEqual(res["verdict"], "ready_with_notes")
        self.assertEqual(res["recommended_install_mode"], "alongside")
        joined_notes = " ".join(res["notes"])
        self.assertIn("Secure Boot", joined_notes)
        self.assertIn("BitLocker", joined_notes)
        self.assertTrue(res["hardware"]["has_windows"])
        self.assertTrue(res["hardware"]["has_bitlocker"])

    def test_low_battery_and_tight_disk_and_nvidia_broadcom_and_weak_pc(self) -> None:
        res = run_hardware_preflight(
            probes={
                "arch": "x86_64",
                "system": "Linux",
                "efi_exists": True,
                "secure_boot": False,
                "lsblk_devices": [],
                "power_supplies": [
                    {"name": "AC", "type": "Mains", "online": 0},
                    {"name": "BAT0", "type": "Battery", "capacity": 18, "status": "Discharging"},
                ],
                "free_bytes": 6 * _GIB,
                "total_disk_bytes": 64 * _GIB,
                "net_interfaces": [{"name": "wlp2s0", "wireless": True}],
                "pci_vendors": ["0x10de", "0x14e4", "0x8086"],
                "drm_cards": ["card0"],
                "audio_cards": ["0 [PCH]: HDA-Intel"],
                "bluetooth_adapters": ["hci0"],
                "cpu_cores": 2,
                "ram_mb": 2048,
            }
        )
        self.assertEqual(res["verdict"], "ready_with_notes")
        self.assertEqual(res["recommended_install_mode"], "linux_app")
        self.assertEqual(res["hardware"]["tier"], "weak")
        by_id = {c["id"]: c for c in res["checks"]}
        self.assertEqual(by_id["battery_power"]["status"], "note")
        self.assertIn("18%", by_id["battery_power"]["summary"])
        self.assertIn("charger", by_id["battery_power"]["summary"].lower())
        self.assertEqual(by_id["storage_space"]["status"], "note")
        self.assertIn("Linux App Mode", by_id["storage_space"]["summary"])
        self.assertEqual(by_id["peripherals_drivers"]["status"], "note")
        self.assertIn("NVIDIA", by_id["peripherals_drivers"]["summary"])
        self.assertIn("Broadcom", by_id["peripherals_drivers"]["summary"])
        # Zero hardware shaming on 2-core / 2 GB weak PC
        perf_msg = by_id["performance_tier"]["summary"]
        self.assertEqual(by_id["performance_tier"]["status"], "ok")
        self.assertIn("Weak mode", perf_msg)
        self.assertIn("smoothly", perf_msg.lower())
        for bad_word in ("old", "obsolete", "too weak", "insufficient", "bad pc"):
            self.assertNotIn(bad_word, perf_msg.lower())

    def test_api_hardware_preflight_requires_auth(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            try:
                status_unauth, _ = _http_json(host, port, "/api/hardware/preflight")
                self.assertIn(status_unauth, (401, 403))

                status_ok, body_ok = _http_json(
                    host, port, "/api/hardware/preflight", token=srv.session_token
                )
                self.assertEqual(status_ok, 200)
                self.assertTrue(body_ok.get("ok"))
                self.assertEqual(len(body_ok.get("checks") or []), 7)
            finally:
                srv.stop()

    def test_cli_preflight_json_and_lazy_import_speed(self) -> None:
        repo_src = str(Path(__file__).resolve().parents[1] / "src")
        env = dict(os.environ, PYTHONPATH=repo_src)
        proc = subprocess.run(
            [sys.executable, "-m", "sios.cli", "preflight", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data.get("ok"))
        self.assertEqual(len(data.get("checks") or []), 7)

        timings_ms: list[float] = []
        for _ in range(5):
            p = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import time; t0=time.perf_counter(); import sios.cli; print((time.perf_counter()-t0)*1000)",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                env=env,
                check=True,
            )
            timings_ms.append(float(p.stdout.strip()))
        med = statistics.median(timings_ms)
        self.assertLessEqual(med, 45.0, f"import sios.cli median too slow: {med:.1f}ms ({timings_ms})")

    def test_nlu_chat_router_orchestrator_and_palette(self) -> None:
        for phrase in (
            "will SiOS work on my laptop",
            "can I dual boot with Windows",
            "check my hardware before installing",
            "is my PC ready for SiOS",
        ):
            cap_id, score = classify_semantic_intent(phrase)
            self.assertEqual(cap_id, "hardware_preflight", f"Phrase {phrase!r} got {cap_id} ({score})")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            res = route_chat_message("will SiOS work on my laptop", base_dir=base)
            self.assertEqual(res.intent, "hardware_preflight")
            self.assertTrue(res.reply)

            orch = run_orchestrated_request(
                "can I dual boot with Windows", execute_readonly=True, sios_home=base
            )
            self.assertTrue(orch.get("ok"))
            self.assertEqual(orch["steps"][0]["capability"], "hardware_preflight")

            pal = search_palette("dual-boot readiness", sios_home=base)
            titles = [str(it.get("title") or "") for it in (pal.get("items") or [])]
            self.assertTrue(
                any("Check laptop & dual-boot readiness" in t for t in titles[:3]),
                f"Expected preflight item in top 3 palette hits, got {titles[:5]}",
            )

    def test_code_hygiene_ast_and_protected_manifest(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        mod_path = repo / "src" / "sios" / "core" / "hardware_preflight.py"
        src = mod_path.read_text(encoding="utf-8")
        tree = ast.parse(src, feature_version=(3, 10))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                span = (node.end_lineno or node.lineno) - node.lineno + 1
                self.assertLessEqual(span, 250, f"{node.name} is {span} lines")
        self.assertNotIn("shell=True", src)
        self.assertNotIn('"sudo"', src)
        self.assertNotIn("'sudo'", src)
        self.assertNotIn("eval(", src)
        self.assertNotIn("exec(", src)

        status = verify_protected_core(root=repo)
        self.assertTrue(status.get("healthy"), f"Manifest unhealthy: {status}")

    def test_headless_chrome_lazy_hardware_preflight_card(self) -> None:
        from tests.test_breath_live_panels import _stop_chrome
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, root / "chrome_profile")
            try:
                cdp.call(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {
                        "source": _FETCH_LOG
                        + ";window.__pageErrs=[];window.addEventListener('error',e=>window.__pageErrs.push(String(e.message||e)));window.addEventListener('unhandledrejection',e=>window.__pageErrs.push(String(e.reason||e)));"
                    },
                )
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
                )
                cdp.call("Page.navigate", {"url": srv.launch_url()})
                cdp.eval_js(
                    _wait_js(
                        'document.readyState === "complete" && Boolean(window.__siosControlCenter) && Boolean(document.getElementById("cc-hardware-preflight-card"))'
                    )
                )

                init_state = cdp.eval_js(
                    """(() => ({
                      tabCount: document.querySelectorAll(".cc-tab").length,
                      cardPresent: Boolean(document.getElementById("cc-hardware-preflight-card")),
                      btnText: (document.getElementById("cc-hardware-preflight-btn")?.textContent || "").trim(),
                      eagerPreflight: (window.__ccFetchLog || []).filter(u => u.includes("/api/hardware/preflight")),
                      errs: window.__pageErrs || [],
                    }))()"""
                )
                self.assertEqual(init_state["tabCount"], 12)
                self.assertTrue(init_state["cardPresent"])
                self.assertEqual(init_state["btnText"], "Run hardware check")
                self.assertEqual(init_state["eagerPreflight"], [])
                self.assertEqual(init_state["errs"], [])

                # Open Control Center and click "Run hardware check"
                cdp.eval_js("window.__siosControlCenter.open(); document.getElementById('cc-hardware-preflight-btn').click();")
                cdp.eval_js(
                    _wait_js(
                        'document.querySelectorAll("#cc-hardware-preflight-list .cc-list-card").length === 7'
                    )
                )
                after = cdp.eval_js(
                    """(() => ({
                      verdict: (document.getElementById("cc-hardware-preflight-verdict")?.textContent || "").trim(),
                      cardCount: document.querySelectorAll("#cc-hardware-preflight-list .cc-list-card").length,
                      fetched: (window.__ccFetchLog || []).filter(u => u.includes("/api/hardware/preflight")).length,
                      errs: window.__pageErrs || [],
                    }))()"""
                )
                self.assertIn(after["verdict"], {"Ready", "Ready with notes", "Not supported"})
                self.assertEqual(after["cardCount"], 7)
                self.assertGreaterEqual(after["fetched"], 1)
                self.assertEqual(after["errs"], [])
            finally:
                _stop_chrome(proc)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
