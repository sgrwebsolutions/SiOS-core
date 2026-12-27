"""Comprehensive tests for Upgrade 38: Connected Device Helper & Offline Human Phrasebook (ADR 0112)."""

from __future__ import annotations

import ast
import http.client
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from sios.core.chat_router import route_chat_message
from sios.core.device_helper import (
    answer_device_question,
    get_connected_devices_summary,
)
from sios.core.phrasebook import (
    CATEGORIES,
    get_phrasebook,
    search_phrases,
)
from sios.core.workspace_mode import set_interface_mode
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


REPO_ROOT = Path(__file__).resolve().parents[1]


def _wait_js(cond: str, ret: str, timeout_ms: int = 8000) -> str:
    return (
        f"new Promise((resolve, reject) => {{"
        f"  const t0 = Date.now();"
        f"  (function tick() {{"
        f"    try {{"
        f"      if ({cond}) return resolve({ret});"
        f"    }} catch (e) {{}}"
        f"    if (Date.now() - t0 > {timeout_ms}) return reject(new Error('timeout waiting for condition'));"
        f"    setTimeout(tick, 40);"
        f"  }})();"
        f"}})"
    )


def _http_json(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
) -> tuple[int, dict]:
    conn = http.client.HTTPConnection(host, port, timeout=10)
    headers = {"Host": f"{host}:{port}"}
    if token:
        headers["X-SiOS-Token"] = token
    conn.request(method, path, headers=headers)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8", errors="replace")
    conn.close()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = {"raw": raw}
    return resp.status, data


class DeviceHelperAndPhrasebookTests(unittest.TestCase):
    def test_device_helper_real_host_honest_and_zero_sudo(self) -> None:
        res = get_connected_devices_summary()
        self.assertTrue(res["ok"])
        self.assertTrue(res["read_only"])
        self.assertIsInstance(res["usb_drives"], list)
        self.assertIsInstance(res["displays"], list)
        self.assertIsInstance(res["cameras"], list)
        self.assertIsInstance(res["bluetooth"], list)
        self.assertIsInstance(res["audio"], dict)
        self.assertIsInstance(res["summary"], str)
        self.assertTrue(len(res["summary"]) >= 20)
        self.assertTrue(len(res["next_steps"]) >= 1)

        src = (REPO_ROOT / "src/sios/core/device_helper.py").read_text(encoding="utf-8")
        self.assertNotIn("sudo", src.lower().replace("zero sudo", ""))

    def test_device_helper_synthetic_fixtures_usb_display_camera_bt_audio(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sys_block = root / "sys_block"
            sys_drm = root / "sys_drm"
            dev_dir = root / "dev"
            sys_video = root / "sys_video"
            sys_bt = root / "sys_bt"
            for d in (sys_block, sys_drm, dev_dir, sys_video, sys_bt):
                d.mkdir(parents=True)

            # Fixed internal NVMe (removable=0) -> must be ignored
            nvme = sys_block / "nvme0n1"
            nvme.mkdir()
            (nvme / "removable").write_text("0\n", encoding="utf-8")
            (nvme / "size").write_text("1000000000\n", encoding="utf-8")

            # Removable USB drive (removable=1, 32 GiB = 67108864 sectors)
            usb = sys_block / "sdb"
            (usb / "device").mkdir(parents=True)
            (usb / "removable").write_text("1\n", encoding="utf-8")
            (usb / "size").write_text(str(67108864) + "\n", encoding="utf-8")
            (usb / "device" / "vendor").write_text("SanDisk\n", encoding="utf-8")
            (usb / "device" / "model").write_text("Ultra USB\n", encoding="utf-8")

            # Loop device (virtual) -> ignored even if removable=1
            loop = sys_block / "loop0"
            loop.mkdir()
            (loop / "removable").write_text("1\n", encoding="utf-8")

            proc_mounts = root / "mounts"
            proc_mounts.write_text(
                "/dev/nvme0n1p2 / ext4 rw 0 0\n"
                "/dev/sdb1 /media/alex/ProjectAlpha\\040USB vfat rw 0 0\n",
                encoding="utf-8",
            )

            # Displays: one connected, one disconnected
            hdmi = sys_drm / "card0-HDMI-A-1"
            hdmi.mkdir()
            (hdmi / "status").write_text("connected\n", encoding="utf-8")
            (hdmi / "modes").write_text("1920x1080\n1280x720\n", encoding="utf-8")
            dp = sys_drm / "card0-DP-1"
            dp.mkdir()
            (dp / "status").write_text("disconnected\n", encoding="utf-8")

            # Camera
            (dev_dir / "video0").write_text("", encoding="utf-8")
            (sys_video / "video0").mkdir()
            (sys_video / "video0" / "name").write_text("HD Webcam C920\n", encoding="utf-8")

            # Bluetooth
            (sys_bt / "hci0").mkdir()

            # Audio runner mock (wpctl)
            def fake_audio(cmd: list[str]) -> tuple[int, str]:
                if cmd[:2] == ["wpctl", "status"]:
                    return 0, (
                        "Audio\n"
                        " ├─ Sinks:\n"
                        " │  * 42. Built-in Speakers [vol: 0.70]\n"
                        " ├─ Sources:\n"
                        " │  * 43. USB Microphone [vol: 0.85]\n"
                        "Video\n"
                    )
                return 1, ""

            inv = get_connected_devices_summary(
                sys_block_dir=sys_block,
                proc_mounts_path=proc_mounts,
                sys_drm_dir=sys_drm,
                dev_dir=dev_dir,
                sys_video_dir=sys_video,
                sys_bluetooth_dir=sys_bt,
                audio_runner=fake_audio,
            )
            self.assertEqual(inv["counts"]["usb_drives"], 1)
            self.assertEqual(inv["usb_drives"][0]["label"], "SanDisk Ultra USB")
            self.assertEqual(inv["usb_drives"][0]["human_size"], "32.0 GB")
            self.assertTrue(inv["usb_drives"][0]["mounted"])
            self.assertEqual(inv["usb_drives"][0]["mount_path"], "/media/alex/ProjectAlpha USB")
            self.assertIn("Open with Old-OS Importer", inv["usb_drives"][0]["next_steps"])
            self.assertIn("Scan before opening", inv["usb_drives"][0]["next_steps"])

            self.assertEqual(inv["counts"]["displays"], 1)
            self.assertIn("1 display connected (1920x1080)", inv["display_summary"])
            self.assertEqual(inv["counts"]["cameras"], 1)
            self.assertEqual(inv["cameras"][0]["label"], "HD Webcam C920")
            self.assertEqual(inv["counts"]["bluetooth_adapters"], 1)
            self.assertTrue(inv["audio"]["available"])
            self.assertEqual(inv["audio"]["outputs"], ["Built-in Speakers"])
            self.assertEqual(inv["audio"]["inputs"], ["USB Microphone"])

            # Natural questions
            q_usb = answer_device_question(
                "show my usb drives",
                sys_block_dir=sys_block,
                proc_mounts_path=proc_mounts,
                sys_drm_dir=sys_drm,
                dev_dir=dev_dir,
                sys_video_dir=sys_video,
                sys_bluetooth_dir=sys_bt,
                audio_runner=fake_audio,
            )
            self.assertEqual(q_usb["focus"], "usb_drives")
            self.assertIn("SanDisk Ultra USB", q_usb["answer"])

            q_cam = answer_device_question(
                "is my webcam detected",
                sys_block_dir=sys_block,
                proc_mounts_path=proc_mounts,
                sys_drm_dir=sys_drm,
                dev_dir=dev_dir,
                sys_video_dir=sys_video,
                sys_bluetooth_dir=sys_bt,
                audio_runner=fake_audio,
            )
            self.assertEqual(q_cam["focus"], "cameras")
            self.assertIn("HD Webcam C920", q_cam["answer"])

            q_mon = answer_device_question(
                "check my monitors",
                sys_block_dir=sys_block,
                proc_mounts_path=proc_mounts,
                sys_drm_dir=sys_drm,
                dev_dir=dev_dir,
                sys_video_dir=sys_video,
                sys_bluetooth_dir=sys_bt,
                audio_runner=fake_audio,
            )
            self.assertEqual(q_mon["focus"], "displays")
            self.assertIn("1920x1080", q_mon["answer"])

            # Headless empty host honesty
            empty = root / "empty"
            empty.mkdir()
            headless = get_connected_devices_summary(
                sys_block_dir=empty,
                proc_mounts_path=root / "missing_mounts",
                sys_drm_dir=empty,
                dev_dir=empty,
                sys_video_dir=empty,
                sys_bluetooth_dir=empty,
                audio_runner=lambda _c: (1, ""),
            )
            self.assertIn("No physical display detected on this headless host", headless["display_summary"])
            self.assertEqual(headless["counts"]["usb_drives"], 0)
            self.assertFalse(headless["audio"]["available"])

    def test_phrasebook_categories_modes_fuzzy_search_and_speed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            set_interface_mode("talk", base_dir=base)
            pb_talk = get_phrasebook(base_dir=base)
            self.assertTrue(pb_talk["ok"])
            self.assertTrue(pb_talk["offline"])
            self.assertEqual(pb_talk["mode"], "talk")
            self.assertEqual(pb_talk["total_categories"], 7)
            self.assertEqual(len(CATEGORIES), 7)
            self.assertTrue(len(pb_talk["starter_phrases"]) >= 5)

            for m in ("talk", "hybrid", "manual"):
                pb = get_phrasebook(mode=m, base_dir=base)
                self.assertEqual(pb["mode"], m)
                self.assertTrue(all(p["recommended_for_mode"] for p in pb["starter_phrases"]))

            for query, expected_id in (
                ("usb", "show_usb_drives"),
                ("undo", "rewind_anything_hub"),
                ("pomodoro", "mini_tool_pomodoro"),
                ("tidy", "tidy_downloads"),
                ("pomodro", "mini_tool_pomodoro"),  # 1-edit typo fuzzy match
            ):
                res = search_phrases(query, limit=12, mode="hybrid", base_dir=base)
                self.assertTrue(res["ok"])
                self.assertLess(res["elapsed_ms"], 50.0)
                ids = [item["id"] for item in res["matches"]]
                self.assertIn(expected_id, ids, f"Expected {expected_id} for query {query!r}, got {ids}")

    def test_http_auth_and_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            try:
                # Unauthenticated -> 403
                st1, _ = _http_json(host, port, "GET", "/api/devices/summary")
                self.assertEqual(st1, 403)
                st2, _ = _http_json(host, port, "GET", "/api/phrasebook")
                self.assertEqual(st2, 403)

                # Authenticated -> 200
                st3, dev = _http_json(host, port, "GET", "/api/devices/summary", token=srv.session_token)
                self.assertEqual(st3, 200)
                self.assertTrue(dev["ok"])
                self.assertIn("summary", dev)

                st4, pb = _http_json(host, port, "GET", "/api/phrasebook", token=srv.session_token)
                self.assertEqual(st4, 200)
                self.assertEqual(pb["total_categories"], 7)

                st5, pb_q = _http_json(
                    host,
                    port,
                    "GET",
                    "/api/phrasebook?q=pomodoro&mode=talk&limit=5",
                    token=srv.session_token,
                )
                self.assertEqual(st5, 200)
                self.assertEqual(pb_q["mode"], "talk")
                self.assertTrue(any(m["id"] == "mini_tool_pomodoro" for m in pb_q["matches"]))
            finally:
                srv.stop()

    def test_cli_commands_and_import_speed(self) -> None:
        env = {"PYTHONPATH": str(REPO_ROOT / "src")}
        t0 = time.perf_counter()
        proc_imp = subprocess.run(
            [sys.executable, "-c", "import sios.cli"],
            cwd=str(REPO_ROOT),
            env={**subprocess.os.environ, **env},
            capture_output=True,
            text=True,
            check=False,
        )
        imp_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(proc_imp.returncode, 0, proc_imp.stderr)
        # Verify internal import time (excluding Python interpreter startup) <= 80 ms
        proc_inner = subprocess.run(
            [
                sys.executable,
                "-c",
                "import time; t0=time.perf_counter(); import sios.cli; print((time.perf_counter()-t0)*1000)",
            ],
            cwd=str(REPO_ROOT),
            env={**subprocess.os.environ, **env},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_inner.returncode, 0, proc_inner.stderr)
        cli_import_ms = float(proc_inner.stdout.strip())
        self.assertLessEqual(cli_import_ms, 80.0, f"CLI import {cli_import_ms:.2f}ms > 80ms (wall {imp_ms:.1f}ms)")

        p_dev = subprocess.run(
            [sys.executable, "-m", "sios.cli", "devices", "--json"],
            cwd=str(REPO_ROOT),
            env={**subprocess.os.environ, **env},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_dev.returncode, 0, p_dev.stderr)
        dev_json = json.loads(p_dev.stdout)
        self.assertTrue(dev_json["ok"])

        p_phr = subprocess.run(
            [sys.executable, "-m", "sios.cli", "phrases", "undo", "--mode", "manual", "--json"],
            cwd=str(REPO_ROOT),
            env={**subprocess.os.environ, **env},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_phr.returncode, 0, p_phr.stderr)
        phr_json = json.loads(p_phr.stdout)
        self.assertTrue(phr_json["ok"])
        self.assertEqual(phr_json["mode"], "manual")
        self.assertTrue(any(m["id"] == "rewind_anything_hub" for m in phr_json["matches"]))

    def test_chat_router_intents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for phrase in (
                "what's plugged into my pc",
                "show my usb drives",
                "is my webcam detected",
                "check my monitors",
            ):
                r = route_chat_message(phrase, base_dir=base)
                self.assertTrue(r.handled, phrase)
                self.assertEqual(r.intent, "connected_devices_helper")
                self.assertEqual(r.suggested_tab, "games-devices")
                self.assertFalse(r.data["mutated"])

            for phrase in ("what can i ask sios", "show phrasebook"):
                r = route_chat_message(phrase, base_dir=base)
                self.assertTrue(r.handled, phrase)
                self.assertEqual(r.intent, "human_phrasebook")
                self.assertEqual(r.suggested_tab, "games-devices")
                self.assertFalse(r.data["mutated"])

    def test_headless_chrome_lazy_card_phrase_click_and_xss_safety(self) -> None:
        from tests.test_hybrid_mode_and_live_setup import (
            _FETCH_LOG,
            _find_chrome,
            _open_cdp_session,
        )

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
                cdp.call("Page.navigate", {"url": f"http://{host}:{port}/"})
                ready = cdp.eval_js(
                    _wait_js('document.readyState === "complete" && window.__siosControlCenter', "true")
                )
                self.assertTrue(ready)
                time.sleep(0.35)

                # 12 tabs unchanged, 0 eager fetches of /api/devices/summary or /api/phrasebook
                init = cdp.eval_js(
                    '(() => ({tabs: document.querySelectorAll(".cc-tab").length, fetches: (window.__ccFetchLog || []).slice()}))()'
                )
                self.assertEqual(init["tabs"], 12)
                eager_bad = [
                    u for u in init["fetches"] if "/api/devices/summary" in u or "/api/phrasebook" in u
                ]
                self.assertEqual(eager_bad, [], f"Unexpected eager fetches: {eager_bad}")

                # Open Games & Devices tab -> lazy fetches trigger
                cdp.eval_js('window.__siosControlCenter.openTab("games-devices")')
                loaded = cdp.eval_js(
                    _wait_js(
                        'document.querySelectorAll("#cc-phrase-chips .cc-phrase-chip").length >= 3 && '
                        'document.querySelectorAll("#cc-dev-list .cc-item-row").length >= 3',
                        "({chips: document.querySelectorAll('#cc-phrase-chips .cc-phrase-chip').length, "
                        "cats: document.querySelectorAll('#cc-phrase-categories .cc-item-row').length, "
                        "summary: (document.getElementById('cc-dev-summary')||{}).textContent||''})",
                    )
                )
                self.assertGreaterEqual(loaded["chips"], 3)
                self.assertEqual(loaded["cats"], 7)
                self.assertTrue(len(loaded["summary"]) >= 15)

                # Clicking a phrase chip fills #chat-input
                clicked = cdp.eval_js(
                    '(() => {'
                    '  const chip = document.querySelector("#cc-phrase-chips .cc-phrase-chip");'
                    '  const expected = chip.dataset.phrase;'
                    '  chip.click();'
                    '  return {expected, actual: (document.getElementById("chat-input")||{}).value || ""};'
                    '})()'
                )
                self.assertEqual(clicked["actual"], clicked["expected"])

                # Search with XSS payload -> rendered safely via textContent, 0 page errors
                cdp.eval_js(
                    '(() => {'
                    '  const inp = document.getElementById("cc-phrase-search-input");'
                    '  inp.value = "<img src=x onerror=window.__xss=1>";'
                    '  document.getElementById("cc-phrase-search-btn").click();'
                    '})()'
                )
                time.sleep(0.35)
                xss_check = cdp.eval_js(
                    '(() => ({xss: Boolean(window.__xss), errs: (window.__pageErrs || []).slice()}))()'
                )
                self.assertFalse(xss_check["xss"])
                self.assertEqual(xss_check["errs"], [])
            finally:
                try:
                    cdp.close()
                except Exception:
                    pass
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    pass
                srv.stop()

    def test_ast_python310_compat_function_length_and_manifest_integrity(self) -> None:
        targets = (
            REPO_ROOT / "src/sios/core/device_helper.py",
            REPO_ROOT / "src/sios/core/phrasebook.py",
            REPO_ROOT / "src/sios/ui/device_phrasebook_api.py",
        )
        for path in targets:
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(path), feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    length = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(
                        length,
                        250,
                        f"{path.name}:{node.name} is {length} lines (> 250)",
                    )

        # Verify zero innerHTML in new control_center.js block
        cc_src = (REPO_ROOT / "src/sios/ui/web/control_center.js").read_text(encoding="utf-8")
        marker = "Connected Devices & Offline Human Phrasebook"
        idx = cc_src.find(marker)
        self.assertGreater(idx, 0)
        self.assertNotIn("innerHTML", cc_src[idx:])

        # Verify protected_manifest.json is healthy with 0 mismatches
        res = verify_protected_core(root=REPO_ROOT)
        self.assertTrue(res["healthy"], f"Manifest unhealthy: {res}")
        self.assertEqual(res["mismatches"], [])
        self.assertEqual(res["missing_files"], [])


if __name__ == "__main__":
    unittest.main()
