"""Optional copy-only old-OS import & live resource comfort autopilot in Breath Evolved (ADR 0093)."""

from __future__ import annotations

import ast
import http.client
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from sios.core.chat_router import route_chat_message
from sios.ui.approval_dialog import StaticApprovalVerifier
from sios.ui.web_shell import BreathShellServer
from tests.test_breath_live_panels import _find_chrome, _open_cdp_session

VIEWPORTS = (("desktop", 1280, 800), ("tablet", 900, 700), ("mobile", 390, 844))
ROOT = Path(__file__).resolve().parents[1]


def _request(host: str, port: int, method: str, path: str, body: dict[str, Any] | None = None,
             extra: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection(host, port, timeout=60)
    try:
        from tests.helpers import fetch_session_token
        headers = {"Host": f"{host}:{port}", "Origin": f"http://{host}:{port}", "X-SiOS-Token": fetch_session_token(host, port)}
        if extra:
            headers.update(extra)
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


def _token(host: str, port: int, action: str, target: str) -> str:
    st, ch = _request(host, port, "POST", "/api/confirm/challenge", {"action": action, "target": target, "summary": "Confirm"})
    assert st == 200 and ch.get("ok"), (st, ch)
    st2, ap = _request(host, port, "POST", "/api/confirm/approve", {"challenge_id": ch["challenge_id"]},
                       {"X-SiOS-Confirm": "1"})
    assert st2 == 200 and ap.get("ok"), ap
    return str(ap["approval_token"])


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            st = os.lstat(p)
            out[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns)
    return out


class _ServerCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.base = self.tmp / "sios_home"
        self.base.mkdir()
        self.src = self.tmp / "old_os_home"
        (self.src / "Documents").mkdir(parents=True)
        (self.src / "Pictures").mkdir()
        (self.src / "Documents" / "notes.txt").write_text("hello Alex", encoding="utf-8")
        (self.src / "Documents" / "ProjectAlpha.md").write_text("# plan", encoding="utf-8")
        (self.src / "Pictures" / "photo.jpg").write_bytes(b"\xff\xd8fake")
        (self.src / ".ssh").mkdir()
        (self.src / ".ssh" / "known").write_text("x", encoding="utf-8")
        (self.src / "Documents" / ".env").write_text("TOKEN=abc", encoding="utf-8")
        (self.src / "Documents" / "id_ed25519").write_text("PRIVATE", encoding="utf-8")
        (self.src / "Documents" / "server.pem").write_text("PEM", encoding="utf-8")
        (self.src / "Documents" / "credentials.json").write_text("{}", encoding="utf-8")
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "leak.txt").write_text("outside", encoding="utf-8")
        (self.src / "Documents" / "escape_link").symlink_to(outside / "leak.txt")
        (self.src / "Documents" / "escape_dir").symlink_to(outside)
        self.srv = BreathShellServer(base_dir=self.base, approval_verifier=StaticApprovalVerifier(approved=True))
        self.host, self.port = self.srv.start()

    def tearDown(self) -> None:
        self.srv.stop()
        self._td.cleanup()


class TestImportHTTP(_ServerCase):
    def test_live_is_honest_and_optional(self) -> None:
        st, d = _request(self.host, self.port, "GET", "/api/import/live")
        self.assertEqual(st, 200)
        self.assertTrue(d["optional"])
        self.assertFalse(d["mandatory"])
        self.assertFalse(d["auto_runs"])
        self.assertTrue(d["copy_only"])
        self.assertEqual(d["categories"], ["documents", "pictures", "music", "downloads", "bookmarks"])
        self.assertIsInstance(d["detected"], list)
        self.assertEqual(d["receipts"], [])
        if not d["mounted_sources"]:
            self.assertIn("always optional", d["empty_message"])

    def test_preview_hard_denies_secrets_and_escaping_symlinks(self) -> None:
        before = _snapshot_tree(self.src)
        st, d = _request(self.host, self.port, "POST", "/api/import/preview",
                         {"source_root": str(self.src), "categories": ["documents", "pictures", "bookmarks"]})
        self.assertEqual(st, 200, d)
        self.assertTrue(d["dry_run"])
        self.assertEqual(d["file_count"], 3)
        skipped = {s["path"]: s["reason"] for s in d["skipped_sensitive"]}
        for p in (".ssh", "Documents/.env", "Documents/id_ed25519", "Documents/server.pem", "Documents/credentials.json"):
            self.assertIn(p, skipped)
        self.assertIn("Documents/escape_link", skipped)
        self.assertIn("escaping", skipped["Documents/escape_link"])
        self.assertIn("Documents/escape_dir", skipped)
        self.assertNotIn("Documents/.env", d["sample_paths"])
        self.assertEqual(d["confirm_action"], "import_run")
        self.assertEqual(_snapshot_tree(self.src), before)
        self.assertFalse((self.base / "imports").exists())

    def test_preview_rejects_bad_sources(self) -> None:
        for bad in (str(self.tmp / "missing"), str(self.src) + "/../old_os_home", "relative/path", "",
                    str(self.src / "Documents" / "notes.txt"), str(self.src / ".ssh")):
            st, d = _request(self.host, self.port, "POST", "/api/import/preview", {"source_root": bad})
            self.assertEqual(st, 400, (bad, d))
        st, _ = _request(self.host, self.port, "POST", "/api/import/preview",
                         {"source_root": str(self.src), "categories": ["passwords"]})
        self.assertEqual(st, 400)

    def test_run_is_fail_closed_without_valid_token(self) -> None:
        body = {"source_root": str(self.src), "categories": ["documents"]}
        st, d = _request(self.host, self.port, "POST", "/api/import/run", body)
        self.assertEqual(st, 403, d)
        st, d = _request(self.host, self.port, "POST", "/api/import/run", dict(body, confirmed=True))
        self.assertEqual(st, 403, d)
        st, d = _request(self.host, self.port, "POST", "/api/import/run",
                         dict(body, confirmed=True, approval_token="bogus-token"))
        self.assertEqual(st, 403, d)
        # Token bound to different categories must not authorize.
        tok = _token(self.host, self.port, "import_run", f"{self.src.resolve()}|pictures")
        st, d = _request(self.host, self.port, "POST", "/api/import/run",
                         dict(body, confirmed=True, approval_token=tok))
        self.assertEqual(st, 403, d)
        # Token for another action must not authorize.
        tok2 = _token(self.host, self.port, "backup_run", f"{self.src.resolve()}|documents")
        st, d = _request(self.host, self.port, "POST", "/api/import/run",
                         dict(body, confirmed=True, approval_token=tok2))
        self.assertEqual(st, 403, d)
        self.assertFalse((self.base / "imports").exists())

    def test_run_with_token_copies_only_and_skips_denied(self) -> None:
        before = _snapshot_tree(self.src)
        cats = ["documents", "pictures", "bookmarks"]
        st, prev = _request(self.host, self.port, "POST", "/api/import/preview",
                            {"source_root": str(self.src), "categories": cats})
        self.assertEqual(st, 200)
        tok = _token(self.host, self.port, "import_run", prev["confirm_target"])
        st, d = _request(self.host, self.port, "POST", "/api/import/run",
                         {"source_root": str(self.src), "categories": cats, "confirmed": True, "approval_token": tok})
        self.assertEqual(st, 200, d)
        self.assertEqual(d["copied_count"], 3)
        dest = Path(d["destination"])
        self.assertTrue(dest.is_dir())
        self.assertTrue(str(dest).startswith(str(self.base.resolve())) or str(dest).startswith(str(self.base)))
        names = {p.name for p in dest.rglob("*") if p.is_file()}
        self.assertEqual(names, {"notes.txt", "ProjectAlpha.md", "photo.jpg"})
        for p in dest.rglob("*"):
            self.assertFalse(p.is_symlink())
        self.assertEqual(_snapshot_tree(self.src), before, "source_root must be left untouched")
        # Single-use token cannot be replayed.
        st, d2 = _request(self.host, self.port, "POST", "/api/import/run",
                          {"source_root": str(self.src), "categories": cats, "confirmed": True, "approval_token": tok})
        self.assertEqual(st, 403, d2)
        st, live = _request(self.host, self.port, "GET", "/api/import/live")
        self.assertEqual(live["receipt_count"], 1)
        self.assertNotIn("created_files", live["receipts"][0])


class TestComfortHTTP(_ServerCase):
    def test_live_reports_sensors_budget_and_hardware(self) -> None:
        t0 = time.monotonic()
        st, d = _request(self.host, self.port, "GET", "/api/comfort/live")
        self.assertLess(time.monotonic() - t0, 10.0)
        self.assertEqual(st, 200)
        sn = d["sensors"]
        for key in ("cpu_percent", "cpu_load_1m", "ram_total_mb", "ram_used_mb", "ram_pressure", "disk",
                    "temperature_c", "battery_percent"):
            self.assertIn(key, sn)
        self.assertEqual(d["preset"], "balanced")
        self.assertEqual(d["presets"], ["eco", "balanced", "full"])
        self.assertIn("ai_cores", d["budget"])
        self.assertTrue(d["hardware_autopilot"]["read_only"])

    def test_budget_preset_validation_and_persistence(self) -> None:
        for preset, mode in (("eco", "quiet"), ("full", "turbo"), ("balanced", "balanced"), ("ECO", "quiet")):
            st, d = _request(self.host, self.port, "POST", "/api/comfort/budget", {"preset": preset})
            self.assertEqual(st, 200, d)
            self.assertEqual(d["preset"], preset.lower())
            self.assertEqual(d["budget"]["mode"], mode)
            saved = json.loads((self.base / "comfort_preset.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["preset"], preset.lower())
            st, live = _request(self.host, self.port, "GET", "/api/comfort/live")
            self.assertEqual(live["preset"], preset.lower())
        for bad in ("turbo", "", None, 3, ["eco"]):
            st, d = _request(self.host, self.port, "POST", "/api/comfort/budget", {"preset": bad})
            self.assertEqual(st, 400, (bad, d))
        saved = json.loads((self.base / "comfort_preset.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["preset"], "eco")
        leftovers = [p.name for p in self.base.iterdir() if p.name.startswith(".comfort_preset")]
        self.assertEqual(leftovers, [])


class TestChatRouterIntents(unittest.TestCase):
    def test_import_and_comfort_intents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            for q in ("import from Windows", "bring my old OS files over", "import old bookmarks"):
                r = route_chat_message(q, base_dir=td)
                self.assertTrue(r.handled, q)
                self.assertEqual(r.intent, "old_os_import_status", q)
                self.assertEqual(r.suggested_tab, "backup", q)
                self.assertIn("optional", r.reply)
                self.assertIn("copy-only", r.reply)
                self.assertFalse(r.data["mutated"])
            for q in ("how's my CPU and RAM", "resource comfort", "AI budget", "hardware autopilot"):
                r = route_chat_message(q, base_dir=td)
                self.assertTrue(r.handled, q)
                self.assertEqual(r.intent, "resource_comfort_status", q)
                self.assertEqual(r.suggested_tab, "health", q)
                self.assertIn("AI budget preset", r.reply)
            r = route_chat_message("system health", base_dir=td)
            self.assertEqual(r.intent, "system_health")
        html = (ROOT / "src" / "sios" / "ui" / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn('"backup": ["backup", "Backup & Phone"]', html)
        self.assertIn('"health": ["health", "Health & Activity"]', html)

    def test_python_310_ast_compatible(self) -> None:
        for rel in ("src/sios/ui/importer_comfort_api.py", "src/sios/importer/state.py",
                    "src/sios/core/chat_router.py", "src/sios/ui/web_shell.py"):
            ast.parse((ROOT / rel).read_text(encoding="utf-8"), feature_version=(3, 10))


_FETCH_LOG = """
(() => {
  if (window.__ccFetchLog) return;
  window.__ccFetchLog = [];
  const orig = window.fetch;
  window.fetch = function (input) {
    try { window.__ccFetchLog.push(typeof input === "string" ? input : (input && input.url) || String(input)); } catch (_e) {}
    return orig.apply(this, arguments);
  };
})();
"""


def _wait_js(cond: str, extra: str, timeout_ms: int = 15000) -> str:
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


_OVERFLOW = "overflow: document.documentElement.scrollWidth - window.innerWidth"


class TestImportComfortChrome(unittest.TestCase):
    def test_cards_across_viewports(self) -> None:
        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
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
                    ready = cdp.eval_js(_wait_js('document.readyState === "complete" && window.__siosControlCenter',
                                                 "true"))
                    self.assertTrue(ready, f"{label}: shell did not load")
                    time.sleep(0.5)
                    initial = cdp.eval_js(
                        '(() => ({hidden: Boolean(document.getElementById("control-center-drawer").hidden),'
                        ' fetches: (window.__ccFetchLog || []).slice(), ' + _OVERFLOW + '}))()'
                    )
                    self.assertTrue(initial["hidden"], f"{label}: drawer must be closed on load")
                    eager = [u for u in initial["fetches"] if "/api/import/" in u or "/api/comfort/" in u
                             or "/api/watchdog" in u or "/api/backup/" in u]
                    self.assertEqual(eager, [], f"{label}: eager Control Center fetches {eager}")
                    self.assertLessEqual(initial["overflow"], 1, f"{label}: overflow on load")

                    cdp.eval_js("window.__siosControlCenter.openTab('health')")
                    health = cdp.eval_js(_wait_js(
                        '(document.getElementById("cc-comfort-content").querySelector(".cc-metric"))',
                        '(() => ({card: Boolean(document.getElementById("cc-comfort-card")),'
                        ' title: (document.querySelector("#cc-comfort-card .cc-section-title") || {}).textContent || "",'
                        ' metrics: document.querySelectorAll("#cc-comfort-content .cc-metric").length,'
                        ' budget: document.getElementById("cc-comfort-budget").textContent,'
                        ' fetches: (window.__ccFetchLog || []).slice(), ' + _OVERFLOW + '}))()'
                    ))
                    self.assertTrue(health["card"], f"{label}: comfort card missing")
                    self.assertIn("Resource Comfort & Autopilot", health["title"])
                    self.assertGreaterEqual(health["metrics"], 4, f"{label}: {health}")
                    self.assertIn("AI compute budget", health["budget"])
                    self.assertTrue(any("/api/comfort/live" in u for u in health["fetches"]), f"{label}: {health}")
                    self.assertFalse(any("/api/import/live" in u for u in health["fetches"]), f"{label}: {health}")
                    self.assertLessEqual(health["overflow"], 1, f"{label}: overflow on health")

                    cdp.eval_js('document.querySelector(\'[data-comfort-preset="eco"]\').click()')
                    preset = cdp.eval_js(_wait_js(
                        'document.getElementById("cc-comfort-preset-badge").textContent === "eco"',
                        '(() => ({badge: document.getElementById("cc-comfort-preset-badge").textContent,'
                        ' pressed: document.querySelector(\'[data-comfort-preset="eco"]\').getAttribute("aria-pressed"),'
                        ' ' + _OVERFLOW + '}))()'
                    ))
                    self.assertEqual(preset["badge"], "eco", f"{label}: {preset}")
                    self.assertEqual(preset["pressed"], "true", f"{label}: {preset}")
                    self.assertEqual(json.loads((base / "comfort_preset.json").read_text())["preset"], "eco")
                    self.assertLessEqual(preset["overflow"], 1, f"{label}: overflow after preset")

                    cdp.eval_js("window.__siosControlCenter.openTab('backup')")
                    backup = cdp.eval_js(_wait_js(
                        '!document.getElementById("cc-import-sources").textContent.includes("Open to")',
                        '(() => ({card: Boolean(document.getElementById("cc-import-card")),'
                        ' title: (document.querySelector("#cc-import-card .cc-section-title") || {}).textContent || "",'
                        ' sources: document.getElementById("cc-import-sources").textContent,'
                        ' cats: document.querySelectorAll(".cc-import-cat").length,'
                        ' previewBtn: Boolean(document.getElementById("cc-import-preview-btn")),'
                        ' runBtn: (document.getElementById("cc-import-run-btn") || {}).textContent || "",'
                        ' fetches: (window.__ccFetchLog || []).slice(), ' + _OVERFLOW + '}))()'
                    ))
                    self.assertTrue(backup["card"], f"{label}: import card missing")
                    self.assertIn("Optional Old-OS Import", backup["title"])
                    self.assertTrue(backup["sources"].strip(), f"{label}: {backup}")
                    self.assertEqual(backup["cats"], 5, f"{label}: {backup}")
                    self.assertTrue(backup["previewBtn"])
                    self.assertIn("Copy Selected Files", backup["runBtn"])
                    self.assertTrue(any("/api/import/live" in u for u in backup["fetches"]), f"{label}: {backup}")
                    self.assertLessEqual(backup["overflow"], 1, f"{label}: overflow on backup {backup}")

                    self.assertEqual(cdp.console_errors, [], f"{label}: console errors")
                    self.assertEqual(cdp.page_errors, [], f"{label}: page errors")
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
