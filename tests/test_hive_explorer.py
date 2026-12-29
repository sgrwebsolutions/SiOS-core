"""Ants Hive chain explorer, privacy proof and test temp-dir hygiene (ADR 0098)."""

from __future__ import annotations

import ast
import atexit
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from sios.core.chat_router import route_chat_message
from sios.ui.web_shell import BreathShellServer
from tests import helpers
from tests.test_breath_live_panels import _find_chrome, _open_cdp_session
from tests.test_helper_recipes import _request

VIEWPORTS = (("desktop", 1280, 800), ("tablet", 900, 700), ("mobile", 390, 844))
ROOT = Path(__file__).resolve().parents[1]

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


def _snapshot_tree(base: Path) -> dict[str, bytes]:
    return {str(p.relative_to(base)): p.read_bytes() for p in sorted(base.rglob("*")) if p.is_file()}


def _seed_chain(base: Path, blocks: int = 2) -> Path:
    from sios.ants.sync import AntsSyncNode

    node = AntsSyncNode(base / "ants" / "sync")
    for _ in range(blocks):
        node.append_signed_block()
    return base / "ants" / "sync" / "chain.json"


def _seed_credits(base: Path) -> None:
    power = base / "power"
    power.mkdir(parents=True, exist_ok=True)
    (power / "credits.json").write_text(json.dumps({
        "balance": 112.5, "earned_total": 20.0, "spent_total": 7.5, "free_baseline": 100.0,
        "peers": {"peer-alpha": {"peer_id": "peer-alpha", "score": 3.0, "banned": False}},
        "history": [{"ts": 1, "type": "lend", "peer_id": "peer-alpha", "job_kind": "demo", "credits": 20.0}],
    }), encoding="utf-8")
    peers = base / "ants" / "sync"
    peers.mkdir(parents=True, exist_ok=True)
    (peers / "sync_peers.json").write_text(json.dumps({
        "peer-alpha": {"peer_id": "peer-alpha", "score": 1.0, "quarantined": False},
        "peer-beta": {"peer_id": "peer-beta", "score": 0.2, "quarantined": True},
    }), encoding="utf-8")


class _ServerCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._td.name)
        self.base = self.tmp / "sios_home"
        self.base.mkdir()
        self.srv = BreathShellServer(base_dir=self.base)
        self.host, self.port = self.srv.start()

    def tearDown(self) -> None:
        self.srv.stop()
        self._td.cleanup()

    def req(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        return _request(self.host, self.port, method, path, body)


class TestHiveChainLive(_ServerCase):
    def test_live_on_fresh_home_is_empty_and_creates_nothing(self) -> None:
        before = _snapshot_tree(self.base)
        st, d = self.req("GET", "/api/ants/chain/live")
        self.assertEqual(st, 200, d)
        chain = d["chain"]
        self.assertFalse(chain["initialized"])
        self.assertEqual(chain["height"], 0)
        self.assertEqual(chain["block_count"], 0)
        self.assertTrue(chain["chain_valid"])
        self.assertEqual(chain["recent_blocks"], [])
        self.assertEqual(len(chain["genesis_hash"]), 64)
        self.assertEqual(d["credits"]["balance"], 100.0)
        self.assertEqual(d["reputation"]["honey"], 0)
        self.assertEqual(d["reputation"]["peer_count"], 0)
        self.assertEqual(d["privacy_guarantee"], "100% local verification — zero personal data on-chain")
        self.assertTrue(d["read_only"])
        self.assertFalse(d["network_used"])
        self.assertEqual(_snapshot_tree(self.base), before, "live view must not create files")

    def test_live_on_populated_chain_and_credits(self) -> None:
        _seed_chain(self.base, 3)
        _seed_credits(self.base)
        before = _snapshot_tree(self.base)
        st, d = self.req("GET", "/api/ants/chain/live")
        self.assertEqual(st, 200, d)
        chain = d["chain"]
        self.assertTrue(chain["initialized"])
        self.assertEqual(chain["height"], 3)
        self.assertEqual(chain["block_count"], 4)
        self.assertTrue(chain["chain_valid"], chain["issues"])
        self.assertEqual(len(chain["tip_hash"]), 64)
        recent = chain["recent_blocks"]
        self.assertEqual([b["height"] for b in recent], [3, 2, 1, 0])
        self.assertEqual(recent[-1]["kind"], "genesis")
        self.assertEqual(recent[0]["prev_hash"], recent[1]["hash"])
        for b in recent:
            for key in ("height", "index", "hash", "prev_hash", "timestamp", "tx_count", "entries_count", "kind", "summary"):
                self.assertIn(key, b)
            self.assertLessEqual(len(b["hash"]), 16)
        self.assertEqual(d["credits"]["balance"], 112.5)
        self.assertEqual(d["credits"]["earned_total"], 20.0)
        self.assertEqual(d["credits"]["spent_total"], 7.5)
        self.assertEqual(d["credits"]["known_peers"], 1)
        self.assertEqual(d["reputation"]["peer_count"], 2)
        self.assertEqual(d["reputation"]["quarantined_peers"], 1)
        self.assertEqual(_snapshot_tree(self.base), before, "live view must not modify files")

    def test_recent_blocks_capped_at_ten(self) -> None:
        _seed_chain(self.base, 14)
        _st, d = self.req("GET", "/api/ants/chain/live")
        self.assertEqual(len(d["chain"]["recent_blocks"]), 10)
        self.assertEqual(d["chain"]["recent_blocks"][0]["height"], 14)


class TestHiveChainVerify(_ServerCase):
    def test_verify_fresh_and_valid_chain(self) -> None:
        st, d = self.req("POST", "/api/ants/chain/verify", {})
        self.assertEqual(st, 200, d)
        self.assertTrue(d["ok"], d)
        self.assertEqual(d["blocks_checked"], 0)
        _seed_chain(self.base, 2)
        before = _snapshot_tree(self.base)
        st, d = self.req("POST", "/api/ants/chain/verify", {})
        self.assertEqual(st, 200, d)
        self.assertTrue(d["ok"], d)
        self.assertTrue(d["chain_valid"])
        self.assertTrue(d["privacy_clean"])
        self.assertEqual(d["blocks_checked"], 3)
        self.assertEqual(d["issues"], [])
        self.assertTrue(d["verified_at"])
        self.assertEqual(_snapshot_tree(self.base), before, "verify must not modify files")

    def test_verify_flags_tampered_hash_and_prev_hash(self) -> None:
        path = _seed_chain(self.base, 2)
        original = path.read_text(encoding="utf-8")
        for field, needle in (("block_hash", "block_hash tampered"), ("prev_hash", "prev_hash mismatch")):
            chain = json.loads(original)
            chain[1][field] = "f" * 64
            path.write_text(json.dumps(chain), encoding="utf-8")
            st, d = self.req("POST", "/api/ants/chain/verify", {})
            self.assertEqual(st, 200, d)
            self.assertFalse(d["ok"], d)
            self.assertFalse(d["chain_valid"], d)
            self.assertTrue(any(needle in i for i in d["issues"]), d)
            _st, live = self.req("GET", "/api/ants/chain/live")
            self.assertFalse(live["chain"]["chain_valid"])
        path.write_text(original, encoding="utf-8")
        _st, d = self.req("POST", "/api/ants/chain/verify", {})
        self.assertTrue(d["ok"], d)

    def test_verify_flags_personal_data_in_block(self) -> None:
        path = _seed_chain(self.base, 1)
        chain = json.loads(path.read_text(encoding="utf-8"))
        chain[1]["note"] = "contact alex@example.com"
        path.write_text(json.dumps(chain), encoding="utf-8")
        _st, d = self.req("POST", "/api/ants/chain/verify", {})
        self.assertFalse(d["privacy_clean"], d)
        self.assertFalse(d["ok"])

    def test_corrupt_chain_file_is_reported_not_healed(self) -> None:
        path = _seed_chain(self.base, 1)
        path.write_text("{not json", encoding="utf-8")
        bak = path.with_name("chain.json.bak")
        if bak.exists():
            bak.unlink()
        _st, d = self.req("POST", "/api/ants/chain/verify", {})
        self.assertFalse(d["chain_valid"], d)
        self.assertEqual(path.read_text(encoding="utf-8"), "{not json")


class TestHiveChainChat(unittest.TestCase):
    def test_read_only_intents_and_manual_mode_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            _seed_chain(base, 2)
            _seed_credits(base)
            before = _snapshot_tree(base)
            for q in ("ants blockchain", "hive chain", "verify hive chain", "borrow power credits",
                      "my honey points", "ants ledger"):
                r = route_chat_message(q, base_dir=base)
                self.assertTrue(r.handled, q)
                self.assertEqual(r.intent, "hive_chain_status", q)
                self.assertEqual(r.suggested_tab, "ants", q)
                self.assertTrue(r.data["read_only"])
                self.assertFalse(r.data["mutated"])
                self.assertIn("height 2", r.reply)
                self.assertIn("Borrow Power credits: 112.5", r.reply)
                self.assertIn("Nothing was sent to peers or changed.", r.reply)
            r = route_chat_message("verify hive chain", base_dir=base)
            self.assertIn("Local verification: chain valid yes", r.reply)
            self.assertTrue(r.data["verification"]["ok"])
            self.assertEqual(_snapshot_tree(base), before)
            self.assertFalse(route_chat_message("I wanna use the pc manually", base_dir=base).handled)

            srv = BreathShellServer(base_dir=base)
            host, port = srv.start()
            try:
                _st, d = _request(host, port, "POST", "/api/chat", {"text": "I wanna use the pc manually"})
                self.assertEqual(d["action"], "switch_manual", d)
                _st, d = _request(host, port, "POST", "/api/chat", {"text": "hive chain"})
                self.assertEqual(d.get("suggested_tab"), "ants", d)
                self.assertEqual(d.get("handled_by"), "chat_router", d)
            finally:
                srv.stop()
        html = (ROOT / "src/sios/ui/web/index.html").read_text(encoding="utf-8")
        self.assertIn('"ants": ["ants", "Ants & Power"]', html)


class TestTempDirHygiene(unittest.TestCase):
    def test_helpers_track_created_roots_for_atexit_cleanup(self) -> None:
        prev_home = os.environ.get("SIOS_HOME")
        prev_root = os.environ.get("SIOS_ROOT")
        try:
            home = helpers.isolate_home()
            proj = helpers.copy_project()
        finally:
            if prev_home is None:
                os.environ.pop("SIOS_HOME", None)
            else:
                os.environ["SIOS_HOME"] = prev_home
            if prev_root is None:
                os.environ.pop("SIOS_ROOT", None)
            else:
                os.environ["SIOS_ROOT"] = prev_root
        self.assertIn(home, helpers._TEMP_ROOTS)
        self.assertIn(proj.parent, helpers._TEMP_ROOTS)
        self.assertTrue(helpers._CLEANUP_REGISTERED)
        self.assertTrue(home.is_dir() and proj.is_dir(), "dirs stay available while the process runs")
        # Simulate interpreter exit for just these two roots.
        for root in (home, proj.parent):
            helpers._TEMP_ROOTS.remove(root)
            helpers.shutil.rmtree(root, ignore_errors=True)
            self.assertFalse(root.exists())

    def test_roots_removed_when_process_exits(self) -> None:
        code = (
            "import sys; sys.path.insert(0, %r); sys.path.insert(0, %r)\n"
            "from tests import helpers\n"
            "print(helpers.isolate_home())\n"
            "print(helpers.copy_project().parent)\n"
        ) % (str(ROOT), str(ROOT / "src"))
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=True)
        paths = [Path(line.strip()) for line in out.stdout.splitlines() if line.strip()]
        self.assertEqual(len(paths), 2, out.stdout)
        for p in paths:
            self.assertFalse(p.exists(), f"{p} survived process exit")


class TestHiveChainHygiene(unittest.TestCase):
    def test_python310_lengths_and_privacy(self) -> None:
        files = ("src/sios/ui/hive_explorer_api.py", "src/sios/ui/web_shell.py", "src/sios/core/chat_router.py",
                 "tests/test_hive_explorer.py", "tests/helpers.py")
        for rel in files:
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"), feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertLessEqual(node.end_lineno - node.lineno + 1, 250, f"{rel}:{node.name}")
        js = (ROOT / "src/sios/ui/web/control_center.js").read_text(encoding="utf-8")
        self.assertNotIn("innerHTML", js)
        html = (ROOT / "src/sios/ui/web/index.html").read_text(encoding="utf-8")
        self.assertEqual(html.count('class="cc-tab'), 13)
        self.assertIn('id="cc-hive-chain-card"', html)
        self.assertIn("Verify Chain &amp; Privacy Proof", html)


class TestHiveChainChrome(unittest.TestCase):
    def test_hive_chain_card_across_viewports(self) -> None:
        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            _seed_chain(base, 2)
            _seed_credits(base)
            srv = BreathShellServer(base_dir=base)
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, Path(td) / "chrome_profile")
            checked = 0
            try:
                cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": _FETCH_LOG})
                for label, width, height in VIEWPORTS:
                    cdp.console_errors.clear()
                    cdp.page_errors.clear()
                    cdp.call("Emulation.setDeviceMetricsOverride",
                             {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": width < 600})
                    cdp.call("Page.navigate", {"url": srv.launch_url()})
                    ready = cdp.eval_js(_wait_js('document.readyState === "complete" && window.__siosControlCenter', "true"))
                    self.assertTrue(ready, f"{label}: shell did not load")
                    cdp.wait_for_layout_frame()
                    initial = cdp.eval_js(
                        '(() => ({hidden: Boolean(document.getElementById("control-center-drawer").hidden),'
                        ' fetches: (window.__ccFetchLog || []).slice(), ' + _OVERFLOW + '}))()'
                    )
                    self.assertTrue(initial["hidden"], f"{label}: drawer must be closed on load")
                    eager = [u for u in initial["fetches"] if any(k in u for k in (
                        "/api/ants/", "/api/power/", "/api/perf/", "/api/recovery/", "/api/watchdog",
                        "/api/helper/", "/api/recipes/", "/api/journal/", "/api/apps"))]
                    self.assertEqual(eager, [], f"{label}: eager Control Center fetches {eager}")
                    self.assertFalse(any("/api/ants/chain" in u for u in initial["fetches"]), f"{label}: {initial}")
                    self.assertLessEqual(initial["overflow"], 1, f"{label}: overflow on load")

                    cdp.eval_js("window.__siosControlCenter.openTab('ants')")
                    hv = cdp.eval_js(_wait_js(
                        '["Chain valid","Chain invalid","No local chain yet"].indexOf('
                        '(document.getElementById("cc-hive-chain-badge") || {}).textContent) >= 0',
                        '(() => ({card: Boolean(document.getElementById("cc-hive-chain-card")),'
                        ' badge: document.getElementById("cc-hive-chain-badge").textContent,'
                        ' height: document.getElementById("cc-hive-height-pill").textContent,'
                        ' tip: document.getElementById("cc-hive-tip-pill").textContent,'
                        ' honey: document.getElementById("cc-hive-honey-pill").textContent,'
                        ' credits: document.getElementById("cc-hive-credits-pill").textContent,'
                        ' blocks: document.querySelectorAll("#cc-hive-blocks-list li.cc-hive-block").length,'
                        ' guarantee: document.getElementById("cc-hive-privacy-guarantee").textContent,'
                        ' fetches: (window.__ccFetchLog || []).slice(), ' + _OVERFLOW + '}))()'
                    ))
                    self.assertTrue(hv["card"], f"{label}: card missing {hv}")
                    self.assertEqual(hv["badge"], "Chain valid", f"{label}: {hv}")
                    self.assertEqual(hv["height"], "Height: 2", f"{label}: {hv}")
                    self.assertTrue(hv["tip"].startswith("Tip: ") and len(hv["tip"]) <= 21, f"{label}: {hv}")
                    self.assertIn("Honey:", hv["honey"])
                    self.assertEqual(hv["credits"], "Borrow Power credits: 112.5", f"{label}: {hv}")
                    self.assertEqual(hv["blocks"], 3, f"{label}: {hv}")
                    self.assertIn("zero personal data on-chain", hv["guarantee"])
                    self.assertTrue(any("/api/ants/chain/live" in u for u in hv["fetches"]), f"{label}: {hv}")
                    self.assertLessEqual(hv["overflow"], 1, f"{label}: overflow in ants tab {hv}")

                    cdp.eval_js('document.getElementById("cc-hive-verify-btn").click()')
                    vf = cdp.eval_js(_wait_js(
                        'document.querySelector("#cc-hive-verify-result .cc-hive-verify")',
                        '(() => ({text: document.getElementById("cc-hive-verify-result").textContent,'
                        ' status: document.getElementById("cc-hive-verify-status").textContent,'
                        ' fetches: (window.__ccFetchLog || []).slice()}))()'
                    ))
                    self.assertIn("Chain & privacy proof: verified", vf["text"], f"{label}: {vf}")
                    self.assertIn("Blocks checked: 3", vf["text"], f"{label}: {vf}")
                    self.assertIn("Verified locally", vf["status"], f"{label}: {vf}")
                    self.assertTrue(any("/api/ants/chain/verify" in u for u in vf["fetches"]), f"{label}: {vf}")

                    self.assertEqual(cdp.console_errors, [], f"{label}: console errors {cdp.console_errors}")
                    self.assertEqual(cdp.page_errors, [], f"{label}: page errors {cdp.page_errors}")
                    checked += 1
            finally:
                cdp.close()
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except (OSError, TimeoutError):
                    proc.kill()
                srv.stop()
            self.assertEqual(checked, 3)


if __name__ == "__main__":
    unittest.main()
