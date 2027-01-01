"""First-class Talk/Hybrid/Manual mode, Wi-Fi picker, Graphical Installer & QEMU proof (ADR 0099)."""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from sios.core.chat_router import route_chat_message
from sios.core.workspace_mode import (
    DEFAULT_INTERFACE_MODE,
    VALID_INTERFACE_MODES,
    get_interface_mode,
    normalize_interface_mode,
    set_interface_mode,
)
from sios.ui.app import gtk_live_setup_actions
from sios.ui.live_setup_api import (
    INSTALL_CONFIRM_ACTION,
    connect_wifi_network,
    get_install_status,
    plan_install,
    run_live_install,
    scan_wifi_networks,
)
from sios.security.web_confirm import WebConfirmationStore
from sios.ui.web_shell import BreathShellServer
from tests.test_breath_live_panels import _find_chrome, _open_cdp_session
from tests.test_helper_recipes import _request

ROOT = Path(__file__).resolve().parents[1]
VIEWPORTS = (("desktop", 1280, 800), ("mobile", 390, 844))

_FETCH_LOG = """
(() => {
  window.__ccFetchLog = [];
  const orig = window.fetch;
  window.fetch = function (input) {
    try { window.__ccFetchLog.push(typeof input === "string" ? input : (input && input.url) || String(input)); } catch (_e) {}
    return orig.apply(this, arguments);
  };
})();
"""

_OVERFLOW = "overflow: document.documentElement.scrollWidth - window.innerWidth"


def _wait_js(cond: str, extra: str, timeout_ms: int = 20000) -> str:
    return f"""
new Promise((resolve) => {{
  const start = Date.now();
  const tick = () => {{
    let ok = false;
    try {{ ok = Boolean({cond}); }} catch (_e) {{ ok = false; }}
    if (ok || Date.now() - start > {timeout_ms}) {{
      setTimeout(() => resolve({extra}), 250);
      return;
    }}
    setTimeout(tick, 80);
  }};
  tick();
}})
"""


class TestWorkspaceMode(unittest.TestCase):
    def test_default_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            base = Path(td)
            initial = get_interface_mode(base)
            self.assertEqual(initial["mode"], DEFAULT_INTERFACE_MODE)
            self.assertEqual(len(initial["available_modes"]), len(VALID_INTERFACE_MODES))

            for mode in ("hybrid", "manual", "talk"):
                res = set_interface_mode(mode, base, source="test")
                self.assertTrue(res["ok"])
                self.assertEqual(res["mode"], mode)
                reloaded = get_interface_mode(base)
                self.assertEqual(reloaded["mode"], mode)

            self.assertEqual(normalize_interface_mode("breath"), "talk")
            self.assertEqual(normalize_interface_mode("classic"), "manual")
            self.assertEqual(normalize_interface_mode("both"), "hybrid")
            with self.assertRaises(ValueError):
                normalize_interface_mode("invalid-mode")

    def test_cli_interface_command_preserves_sios_mode(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            env = {**os.environ, "SIOS_HOME": td, "PYTHONPATH": str(ROOT / "src")}
            p1 = subprocess.run(
                [sys.executable, "-m", "sios", "interface", "hybrid", "--json"],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            d1 = json.loads(p1.stdout)
            self.assertEqual(d1["mode"], "hybrid")

            p2 = subprocess.run(
                [sys.executable, "-m", "sios", "interface", "--json"],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            self.assertEqual(json.loads(p2.stdout)["mode"], "hybrid")

            # Verify sios mode (local/connected) is still intact
            p3 = subprocess.run(
                [sys.executable, "-m", "sios", "mode"],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(p3.returncode, 0, p3.stderr)
            self.assertIn("local", p3.stdout.lower())


class TestChatRouterInterfaceMode(unittest.TestCase):
    def test_natural_phrases_and_status_query(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            base = Path(td)
            r_hyb = route_chat_message("switch to hybrid mode", base_dir=base)
            self.assertTrue(r_hyb.handled)
            self.assertEqual(r_hyb.intent, "interface_mode_switch")
            self.assertEqual(r_hyb.data["mode"], "hybrid")
            self.assertEqual(get_interface_mode(base)["mode"], "hybrid")

            r_q = route_chat_message("what interface mode am I in", base_dir=base)
            self.assertTrue(r_q.handled)
            self.assertEqual(r_q.intent, "interface_mode_status")
            self.assertIn("Hybrid", r_q.reply)

            r_man = route_chat_message("I want to use the pc manually", base_dir=base)
            self.assertTrue(r_man.handled)
            self.assertEqual(r_man.data["mode"], "manual")
            self.assertEqual(r_man.data["action"], "switch_manual")

            r_talk = route_chat_message("back to talk mode", base_dir=base)
            self.assertTrue(r_talk.handled)
            self.assertEqual(r_talk.data["mode"], "talk")
            self.assertEqual(r_talk.data["action"], "switch_breath")

            # Ensure manual mode helper still routes to helper, not interface switch
            r_help = route_chat_message("manual mode helper status", base_dir=base)
            self.assertTrue(r_help.handled)
            self.assertNotEqual(r_help.intent, "interface_mode_switch")


class TestLiveSetupAPI(unittest.TestCase):
    def test_wifi_scan_and_connect_safety(self) -> None:
        st, sim = scan_wifi_networks(nmcli_path="")
        self.assertEqual(st, 200)
        self.assertTrue(sim["simulated"])
        self.assertFalse(sim["nmcli_available"])

        fake_proc = types.SimpleNamespace(
            returncode=0,
            stdout="HomeNet:82:WPA2:yes\nCoffeeShop:55:Open:no\n",
            stderr="",
        )
        st2, real_scan = scan_wifi_networks(nmcli_path="/usr/bin/nmcli", runner=lambda *a, **k: fake_proc)
        self.assertEqual(st2, 200)
        self.assertFalse(real_scan["simulated"])
        self.assertEqual(len(real_scan["networks"]), 2)
        self.assertEqual(real_scan["networks"][0]["ssid"], "HomeNet")

        # Reject option-injection SSID and control chars
        st_bad, _ = connect_wifi_network({"ssid": "--evil", "password": "abc"})
        self.assertEqual(st_bad, 400)
        st_bad2, _ = connect_wifi_network({"ssid": "Good\nSSID", "password": "abc"})
        self.assertEqual(st_bad2, 400)

        # Offline fallback when nmcli absent
        st_sim, res_sim = connect_wifi_network({"ssid": "HomeNet", "password": "secret"}, nmcli_path="")
        self.assertEqual(st_sim, 200)
        self.assertTrue(res_sim["simulated"])
        self.assertNotIn("secret", json.dumps(res_sim))

        # Mocked nmcli connect verifies list args & no password echo
        captured: list[list[str]] = []
        def fake_connect(cmd, **kwargs):
            captured.append(list(cmd))
            return types.SimpleNamespace(returncode=0, stdout="connected", stderr="")

        st_ok, res_ok = connect_wifi_network(
            {"ssid": "HomeNet", "password": "my-wifi-pass"},
            nmcli_path="/usr/bin/nmcli",
            runner=fake_connect,
        )
        self.assertEqual(st_ok, 200)
        self.assertTrue(res_ok["connected"])
        self.assertEqual(captured[0], ["/usr/bin/nmcli", "dev", "wifi", "connect", "HomeNet", "password", "my-wifi-pass"])
        self.assertNotIn("my-wifi-pass", json.dumps(res_ok))

    def test_install_status_plan_and_live_iso_gate(self) -> None:
        st, info = get_install_status(live_iso=False)
        self.assertEqual(st, 200)
        self.assertFalse(info["live_iso"])
        self.assertFalse(info["can_install_real"])
        self.assertEqual([c["id"] for c in info["choices"]], ["alongside", "replace"])

        st_p1, p1 = plan_install({"choice": "alongside", "target_disk": "/dev/vda"})
        self.assertEqual(st_p1, 200)
        self.assertTrue(p1["dry_run"])
        self.assertGreaterEqual(len(p1["steps"]), 2)

        st_p2, p2 = plan_install({"choice": "replace", "target_disk": "/dev/sda"})
        self.assertEqual(st_p2, 200)
        self.assertTrue(p2["requires_replace_confirm"])

        st_bad, _ = plan_install({"choice": "replace", "target_disk": "/dev/sda; rm -rf /"})
        self.assertEqual(st_bad, 400)

        # Installed system MUST refuse real install with 403
        store = WebConfirmationStore()
        st_refuse, refuse = run_live_install(
            {"choice": "replace", "target_disk": "/dev/vda", "confirmed": True, "confirm_replace": True, "password": "pw"},
            confirmation_store=store,
            live_iso=False,
        )
        self.assertEqual(st_refuse, 403)
        self.assertEqual(refuse["error"], "live_iso_required")

        # Live ISO without confirmation token MUST refuse with 403
        st_notok, _ = run_live_install(
            {"choice": "replace", "target_disk": "/dev/vda", "confirmed": True, "confirm_replace": True, "password": "pw"},
            confirmation_store=store,
            live_iso=True,
        )
        self.assertEqual(st_notok, 403)

        # Live ISO with valid two-step token + password succeeds via helper_runner and never leaks password
        ch = store.issue_challenge(action=INSTALL_CONFIRM_ACTION, target="replace:/dev/vda", summary="Install")
        approval_tok = store.approve_challenge(ch.challenge_id)
        self.assertTrue(bool(approval_tok))
        seen_calls: list[tuple[str, tuple[str, ...]]] = []

        def fake_helper(op: str, *args: str, password: str = ""):
            seen_calls.append((op, args))
            return types.SimpleNamespace(returncode=0, stdout="installed", stderr="")

        st_run, run_res = run_live_install(
            {
                "choice": "replace",
                "target_disk": "/dev/vda",
                "confirmed": True,
                "confirm_replace": True,
                "password": "TopSecretLivePassword",
            },
            approval_token=approval_tok,
            confirmation_store=store,
            live_iso=True,
            helper_runner=fake_helper,
        )
        self.assertEqual(st_run, 200)
        self.assertTrue(run_res["ok"])
        self.assertEqual(seen_calls[0][0], "install-disk")
        self.assertIn("--real", seen_calls[0][1])
        self.assertIn("--confirm-replace", seen_calls[0][1])
        self.assertNotIn("TopSecretLivePassword", json.dumps(run_res))


class TestHTTPInterfaceAndLiveSetup(unittest.TestCase):
    def test_endpoints_require_session_token_and_work(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            srv = BreathShellServer(base_dir=base)
            host, port = srv.start()
            try:
                # Without token -> 403
                st_no, _ = _request(host, port, "GET", "/api/interface/mode", extra={"X-SiOS-Token": ""})
                self.assertEqual(st_no, 403)
                st_no2, _ = _request(host, port, "GET", "/api/setup/install/status", extra={"X-SiOS-Token": ""})
                self.assertEqual(st_no2, 403)

                st, d = _request(host, port, "GET", "/api/interface/mode")
                self.assertEqual(st, 200)
                self.assertEqual(d["mode"], "talk")

                st2, d2 = _request(host, port, "POST", "/api/interface/mode", {"mode": "hybrid"})
                self.assertEqual(st2, 200)
                self.assertEqual(d2["mode"], "hybrid")

                st_bad, _ = _request(host, port, "POST", "/api/interface/mode", {"mode": "nope"})
                self.assertEqual(st_bad, 400)

                st_w, dw = _request(host, port, "GET", "/api/setup/wifi/scan")
                self.assertEqual(st_w, 200)
                self.assertTrue(dw["ok"])

                st_is, dis = _request(host, port, "GET", "/api/setup/install/status")
                self.assertEqual(st_is, 200)
                self.assertIn("choices", dis)

                st_pl, dpl = _request(
                    host, port, "POST", "/api/setup/install/plan",
                    {"choice": "alongside", "target_disk": "/dev/sda"},
                )
                self.assertEqual(st_pl, 200)
                self.assertTrue(dpl["dry_run"])

                # Installed system refuses /api/setup/install/run with 403
                from sios.ui import live_setup_api as _lsa
                with (
                    mock.patch.object(_lsa, "LIVE_ISO_MARKER", Path(td) / "no-live-marker"),
                    mock.patch.object(_lsa, "LIVE_MEDIUM_DIR", Path(td) / "no-live-medium"),
                ):
                    st_ref, dref = _request(
                        host, port, "POST", "/api/setup/install/run",
                        {"choice": "replace", "target_disk": "/dev/vda", "confirmed": True},
                    )
                    self.assertEqual(st_ref, 403)
                    self.assertEqual(dref["error"], "live_iso_required")
            finally:
                srv.stop()


class TestGTKQEMUAndHygiene(unittest.TestCase):
    def test_gtk_hook_and_qemu_artifacts_and_hygiene(self) -> None:
        live_info = gtk_live_setup_actions(live_iso=True)
        self.assertTrue(live_info["show_install_button"])
        inst_info = gtk_live_setup_actions(live_iso=False)
        self.assertFalse(inst_info["show_install_button"])

        qemu_py = ROOT / "tools/e2e/qemu_iso_proof.py"
        qemu_sh = ROOT / "scripts/test_iso_qemu.sh"
        adr = ROOT / "docs/adr/0099-hybrid-mode-wifi-and-graphical-installer.md"
        self.assertTrue(qemu_py.is_file())
        self.assertTrue(qemu_sh.is_file())
        self.assertTrue(os.access(qemu_sh, os.X_OK))
        self.assertTrue(adr.is_file())

        p = subprocess.run([sys.executable, str(qemu_py), "--help"], capture_output=True, text=True, check=False)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("--iso", p.stdout)

        for rel in (
            "src/sios/core/workspace_mode.py",
            "src/sios/ui/live_setup_api.py",
            "tools/e2e/qemu_iso_proof.py",
        ):
            src = (ROOT / rel).read_text(encoding="utf-8")
            tree = ast.parse(src, filename=rel, feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertLessEqual(node.end_lineno - node.lineno + 1, 250, f"{rel}:{node.name}")

        js = (ROOT / "src/sios/ui/web/control_center.js").read_text(encoding="utf-8")
        self.assertNotIn("innerHTML", js)
        html = (ROOT / "src/sios/ui/web/index.html").read_text(encoding="utf-8")
        self.assertEqual(html.count('class="cc-tab'), 13)


class TestInterfaceModeOverviewRace(unittest.TestCase):
    def test_stale_overview_does_not_override_chosen_mode(self) -> None:
        node = shutil.which("node") or shutil.which("nodejs")
        if not node:
            self.skipTest("Node.js is required to run the page script")
        html = (ROOT / "src/sios/ui/web/index.html").read_text(encoding="utf-8")
        block = html[html.index("  let currentInterfaceMode = "):html.index("  const renderHybridClarifyChoices = ")]
        script = """
const assert = require("assert");
const els = new Map();
const $ = (id) => {
  if (!els.has(id)) els.set(id, {classList:{toggle(){},contains(){return false}}, textContent:"", setAttribute(){}});
  return els.get(id);
};
const document = {body:{dataset:{}}, querySelectorAll(){return [];}};
const window = {};
const currentLang = "en";
let antsEnabled = false;
const pending = [];
const saved = [];
const fetch = (url, opts) => {
  if (url === "/api/mode/switch") {
    saved.push(JSON.parse(opts.body).mode);
    return Promise.resolve({json: async () => ({label:"mode"})});
  }
  return new Promise(resolve => pending.push(resolve));
};
const overview = (mode) => ({json: async () => ({
  copy:{prompt:"", send:"", breath_btn:"", verify_privacy:""},
  brain:{}, self_improve:{}, ants:{}, privacy_receipt:{}, interface_mode:{mode}
})});
""" + block + """
(async () => {
  let p = loadOverview();
  pending.shift()(overview("manual"));
  await p;
  assert.strictEqual(document.body.dataset.interfaceMode, "manual");
  p = loadOverview();
  await setInterfaceMode("hybrid");
  await setInterfaceMode("talk");
  pending.shift()(overview("manual"));
  await p;
  assert.strictEqual(document.body.dataset.interfaceMode, "talk");
  assert.deepStrictEqual(saved, ["hybrid", "talk"]);
  p = loadOverview();
  pending.shift()(overview("hybrid"));
  await p;
  assert.strictEqual(document.body.dataset.interfaceMode, "hybrid");
})().catch(e => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)


class TestHybridModeAndLiveSetupChrome(unittest.TestCase):
    def test_modes_and_live_setup_in_headless_chrome(self) -> None:
        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            srv = BreathShellServer(base_dir=base)
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, Path(td) / "chrome_profile")
            try:
                cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": _FETCH_LOG})
                for label, width, height in VIEWPORTS:
                    cdp.console_errors.clear()
                    cdp.page_errors.clear()
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": width < 600},
                    )
                    cdp.call("Page.navigate", {"url": srv.launch_url()})
                    ready = cdp.eval_js(_wait_js('document.readyState === "complete" && window.__siosControlCenter', "true"))
                    self.assertTrue(ready, f"{label}: shell did not load")
                    time.sleep(0.4)

                    initial = cdp.eval_js(
                        '(() => ({fetches: (window.__ccFetchLog || []).slice(), '
                        'mode: document.body.dataset.interfaceMode || "", ' + _OVERFLOW + '}))()'
                    )
                    # Zero eager Control Center or /api/setup/ fetches on initial load
                    eager_setup = [u for u in initial["fetches"] if "/api/setup/" in u or "/api/quick-settings/" in u]
                    self.assertEqual(eager_setup, [], f"{label}: eager setup fetches {eager_setup}")
                    self.assertLessEqual(initial["overflow"], 1, f"{label}: overflow on load")

                    # Switch to Hybrid mode via topbar pill
                    cdp.eval_js("document.querySelector('[data-interface-mode=\"hybrid\"]').click()")
                    hyb = cdp.eval_js(_wait_js(
                        'document.body.dataset.interfaceMode === "hybrid"',
                        '(() => ({mode: document.body.dataset.interfaceMode, '
                        'manual: document.getElementById("manual-desktop").classList.contains("active"), '
                        'floating: document.getElementById("hybrid-floating-bar").classList.contains("visible"), '
                        + _OVERFLOW + '}))()'
                    ))
                    self.assertEqual(hyb["mode"], "hybrid", f"{label}: {hyb}")
                    self.assertTrue(hyb["manual"], f"{label}: desktop should be visible in hybrid")
                    self.assertTrue(hyb["floating"], f"{label}: floating bar should be visible in hybrid")
                    self.assertLessEqual(hyb["overflow"], 1, f"{label}: overflow in hybrid")

                    # Switch to Manual mode -> floating bar hides
                    cdp.eval_js("document.querySelector('[data-interface-mode=\"manual\"]').click()")
                    man = cdp.eval_js(_wait_js(
                        'document.body.dataset.interfaceMode === "manual"',
                        '(() => ({mode: document.body.dataset.interfaceMode, '
                        'manual: document.getElementById("manual-desktop").classList.contains("active"), '
                        'floating: document.getElementById("hybrid-floating-bar").classList.contains("visible")}))()'
                    ))
                    self.assertEqual(man["mode"], "manual")
                    self.assertTrue(man["manual"])
                    self.assertFalse(man["floating"])

                    # Switch back to Talk mode
                    cdp.eval_js("document.querySelector('[data-interface-mode=\"talk\"]').click()")
                    talk = cdp.eval_js(_wait_js(
                        'document.body.dataset.interfaceMode === "talk"',
                        '(() => ({mode: document.body.dataset.interfaceMode, '
                        'breathHidden: document.getElementById("breath-stage").classList.contains("hidden")}))()'
                    ))
                    self.assertEqual(talk["mode"], "talk")
                    self.assertFalse(talk["breathHidden"])

                    # Open Games & Devices tab -> Wi-Fi picker & Install SiOS card load lazily
                    cdp.eval_js("window.__siosControlCenter.openTab('games-devices')")
                    inst = cdp.eval_js(_wait_js(
                        '(document.getElementById("cc-install-live-badge") || {}).textContent !== "Checking..."',
                        '(() => ({badge: document.getElementById("cc-install-live-badge").textContent, '
                        'hasWifi: Boolean(document.getElementById("cc-setup-wifi-connect-btn")), '
                        'hasPlanBtn: Boolean(document.getElementById("cc-install-plan-btn")), '
                        'fetches: (window.__ccFetchLog || []).slice()}))()'
                    ))
                    self.assertTrue(inst["hasWifi"] and inst["hasPlanBtn"], f"{label}: {inst}")
                    self.assertTrue(any("/api/setup/install/status" in u for u in inst["fetches"]), f"{label}: {inst}")

                    # Click Preview Install Plan
                    cdp.eval_js('document.getElementById("cc-install-plan-btn").click()')
                    plan = cdp.eval_js(_wait_js(
                        '(document.getElementById("cc-install-plan-box") || {}).textContent.length > 10',
                        '(() => ({text: document.getElementById("cc-install-plan-box").textContent, '
                        'status: document.getElementById("cc-install-status").textContent}))()'
                    ))
                    self.assertIn("Dry-run plan ready", plan["status"], f"{label}: {plan}")
                    self.assertGreater(len(plan["text"]), 10, f"{label}: {plan}")

                    self.assertEqual(cdp.console_errors, [], f"{label}: console errors {cdp.console_errors}")
                    self.assertEqual(cdp.page_errors, [], f"{label}: page errors {cdp.page_errors}")
            finally:
                cdp.close()
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                srv.stop()


if __name__ == "__main__":
    unittest.main()
