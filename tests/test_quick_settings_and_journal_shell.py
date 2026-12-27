"""Action Journal Undo & Quick Settings in Breath Evolved (ADR 0095)."""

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


class _ServerCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._td.name)
        self.base = self.tmp / "sios_home"
        self.base.mkdir()
        self._prev_home = os.environ.get("SIOS_HOME")
        self.srv = BreathShellServer(base_dir=self.base, approval_verifier=StaticApprovalVerifier(approved=True))
        self.host, self.port = self.srv.start()

    def tearDown(self) -> None:
        self.srv.stop()
        self._td.cleanup()

    def req(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        return _request(self.host, self.port, method, path, body)

    def undo(self, target: str) -> tuple[int, dict[str, Any]]:
        tok = _token(self.host, self.port, "journal_undo", target)
        return self.req("POST", "/api/journal/undo", {"entry_id": target, "confirmed": True, "approval_token": tok})

    def trash_file(self, name: str = "ProjectAlpha.txt") -> tuple[Path, str]:
        """Delete a file the way SiOS does: move it to trash and journal a restore_trash undo."""
        from sios import journal
        from sios.ui.quick_journal_api import _scoped_sios_home

        victim = self.tmp / name
        victim.write_text("ProjectAlpha notes\n", encoding="utf-8")
        with _scoped_sios_home(self.base):
            eid = journal.new_id()
            trashed = journal.move_to_trash(victim, eid)
            journal.record("delete", f"Deleted {name}", {"type": "restore_trash",
                           "items": [{"trash": str(trashed), "original": str(victim)}]}, entry_id=eid)
        return victim, eid


class TestJournalHTTP(_ServerCase):
    def test_live_is_read_only_and_scoped_to_base_dir(self) -> None:
        st, d = self.req("GET", "/api/journal/live")
        self.assertEqual(st, 200, d)
        self.assertTrue(d["read_only"])
        self.assertEqual(d["entries"], [])
        self.assertEqual(d["total"], 0)
        self.req("POST", "/api/quick-settings/update", {"volume": 40})
        st, d = self.req("GET", "/api/journal/live")
        self.assertEqual(st, 200, d)
        self.assertEqual(d["total"], 1)
        e = d["entries"][0]
        for key in ("id", "at", "action", "description", "undoable", "undone"):
            self.assertIn(key, e)
        self.assertEqual(e["action"], "quick_setting_volume")
        self.assertTrue(e["undoable"])
        self.assertFalse(e["undone"])
        self.assertTrue((self.base / "journal.jsonl").is_file())
        self.assertEqual(os.environ.get("SIOS_HOME"), self._prev_home)

    def test_undo_quick_setting_is_fail_closed_and_single_use(self) -> None:
        self.req("POST", "/api/quick-settings/update", {"volume": 20})
        st, j = self.req("GET", "/api/journal/live")
        eid = j["entries"][0]["id"]
        for body in ({"entry_id": eid}, {"entry_id": eid, "confirmed": True},
                     {"entry_id": eid, "confirmed": True, "approval_token": "bogus"}):
            st, d = self.req("POST", "/api/journal/undo", body)
            self.assertEqual(st, 403, (body, d))
        wrong_action = _token(self.host, self.port, "personal_reset", eid)
        st, d = self.req("POST", "/api/journal/undo", {"entry_id": eid, "confirmed": True, "approval_token": wrong_action})
        self.assertEqual(st, 403, d)
        wrong_target = _token(self.host, self.port, "journal_undo", "last")
        st, d = self.req("POST", "/api/journal/undo", {"entry_id": eid, "confirmed": True, "approval_token": wrong_target})
        self.assertEqual(st, 403, d)
        tok_nc = _token(self.host, self.port, "journal_undo", eid)
        st, d = self.req("POST", "/api/journal/undo", {"entry_id": eid, "approval_token": tok_nc})
        self.assertEqual(st, 403, d)
        st, q = self.req("GET", "/api/quick-settings/live")
        self.assertEqual(q["settings"]["volume_pct"], 20)

        st, d = self.undo(eid)
        self.assertEqual(st, 200, d)
        self.assertTrue(d["undone"], d)
        st, q = self.req("GET", "/api/quick-settings/live")
        self.assertEqual(q["settings"]["volume_pct"], 70)
        entry = next(x for x in d["entries"] if x["id"] == eid)
        self.assertTrue(entry["undone"])
        self.assertFalse(entry["undoable"])

        replay = _token(self.host, self.port, "journal_undo", "last")
        st, d = self.req("POST", "/api/journal/undo", {"entry_id": "last", "confirmed": True, "approval_token": replay})
        self.assertEqual(st, 200, d)
        st, d = self.req("POST", "/api/journal/undo", {"entry_id": "last", "confirmed": True, "approval_token": replay})
        self.assertEqual(st, 403, d)

    def test_undo_restores_trashed_file_by_id_and_last(self) -> None:
        victim, eid = self.trash_file()
        self.assertFalse(victim.exists())
        st, d = self.req("GET", "/api/journal/live")
        self.assertEqual(d["entries"][0]["id"], eid)
        self.assertTrue(d["entries"][0]["undoable"])
        st, d = self.undo(eid)
        self.assertEqual(st, 200, d)
        self.assertTrue(d["undone"], d)
        self.assertTrue(victim.is_file())
        self.assertEqual(victim.read_text(encoding="utf-8"), "ProjectAlpha notes\n")

        victim2, _eid2 = self.trash_file("ProjectBeta.txt")
        self.assertFalse(victim2.exists())
        st, d = self.undo("last")
        self.assertEqual(st, 200, d)
        self.assertTrue(d["undone"], d)
        self.assertTrue(victim2.is_file())
        st, d = self.req("POST", "/api/journal/undo", {"entry_id": "../x", "confirmed": True})
        self.assertEqual(st, 400, d)


class TestQuickSettingsHTTP(_ServerCase):
    def test_live_and_scan(self) -> None:
        st, d = self.req("GET", "/api/quick-settings/live")
        self.assertEqual(st, 200, d)
        self.assertTrue(d["read_only"])
        self.assertIn("volume_pct", d["settings"])
        self.assertIsInstance(d["nmcli_available"], bool)
        self.assertEqual(d["networks"], [])
        st, d = self.req("GET", "/api/quick-settings/live?scan=1")
        self.assertEqual(st, 200, d)
        self.assertTrue(d["scanned"])
        self.assertIsInstance(d["networks"], list)
        if not d["nmcli_available"]:
            self.assertEqual(d["networks"], [])
            self.assertEqual(d["wifi_scan_note"], "No Wi-Fi hardware / nmcli unavailable")

    def test_updates_persist_and_are_journaled(self) -> None:
        cases = [
            ({"key": "volume", "value": 45}, "volume_pct", 45),
            ({"muted": True}, "muted", True),
            ({"brightness": 0}, "brightness_pct", 0),
            ({"wifi": False}, "wifi_enabled", False),
            ({"bluetooth": True}, "bluetooth_enabled", True),
            ({"display_scale": 0.75}, "display_scale", 0.75),
            ({"keyboard_layout": "uk"}, "keyboard_layout", "uk"),
            ({"default_browser": "chromium"}, "default_browser", "chromium"),
        ]
        for body, field, want in cases:
            st, d = self.req("POST", "/api/quick-settings/update", body)
            self.assertEqual(st, 200, (body, d))
            self.assertEqual(d["settings"][field], want, (body, d))
            self.assertTrue(d["journal_id"], (body, d))
        st, d = self.req("GET", "/api/quick-settings/live")
        s = d["settings"]
        self.assertEqual((s["volume_pct"], s["muted"], s["brightness_pct"], s["wifi_enabled"]), (45, True, 0, False))
        self.assertEqual((s["bluetooth_enabled"], s["display_scale"], s["keyboard_layout"]), (True, 0.75, "uk"))
        self.assertEqual(s["default_browser"], "chromium")
        cfg = json.loads((self.base / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["quick_settings"]["volume_pct"], 45)
        st, j = self.req("GET", "/api/journal/live")
        self.assertEqual(j["total"], len(cases))
        self.assertTrue(all(e["undoable"] for e in j["entries"]))

    def test_invalid_updates_rejected(self) -> None:
        bad = [
            {"volume": 101}, {"volume": -1}, {"volume": "50"}, {"volume": True}, {"volume": 12.5},
            {"brightness": 200}, {"muted": "yes"}, {"wifi": 1}, {"bluetooth": None},
            {"display_scale": 0.5}, {"display_scale": 3}, {"display_scale": "1.5"},
            {"keyboard_layout": "xx"}, {"keyboard_layout": 5}, {"default_browser": "netscape"},
            {"unknown": 1}, {}, {"volume": 10, "brightness": 10}, {"key": "volume"}, {"key": "nope", "value": 1},
        ]
        for body in bad:
            st, d = self.req("POST", "/api/quick-settings/update", body)
            self.assertEqual(st, 400, (body, d))
        st, j = self.req("GET", "/api/journal/live")
        self.assertEqual(j["total"], 0)


class TestChatRouterJournalQuickSettings(_ServerCase):
    def test_journal_queries_are_read_only(self) -> None:
        self.req("POST", "/api/quick-settings/update", {"volume": 33})
        before = (self.base / "journal.jsonl").read_bytes()
        for q in ("undo last action", "what did you just change", "show action journal"):
            res = route_chat_message(q, base_dir=self.base)
            self.assertTrue(res.handled, q)
            self.assertEqual(res.intent, "action_journal_status", q)
            self.assertEqual(res.suggested_tab, "rewind", q)
            self.assertIn("Volume 33%", res.reply, q)
            self.assertFalse(res.data["mutated"])
        self.assertEqual((self.base / "journal.jsonl").read_bytes(), before)
        st, d = self.req("GET", "/api/quick-settings/live")
        self.assertEqual(d["settings"]["volume_pct"], 33)

    def test_quick_settings_queries_are_read_only(self) -> None:
        self.req("POST", "/api/quick-settings/update", {"brightness": 55})
        before = (self.base / "config.json").read_bytes()
        for q in ("quick settings", "wifi networks", "volume and brightness", "use the pc manually"):
            res = route_chat_message(q, base_dir=self.base)
            self.assertTrue(res.handled, q)
            self.assertEqual(res.intent, "quick_settings_status", q)
            self.assertEqual(res.suggested_tab, "games", q)
            self.assertIn("brightness 55%", res.reply, q)
            self.assertIn("Manual Mode", res.reply, q)
            self.assertIn("Nothing was changed", res.reply, q)
        self.assertEqual((self.base / "config.json").read_bytes(), before)

    def test_python_310_ast_compatible(self) -> None:
        for rel in ("src/sios/ui/quick_journal_api.py", "src/sios/core/chat_router.py", "src/sios/ui/web_shell.py",
                    "tests/test_quick_settings_and_journal_shell.py"):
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


class TestJournalQuickSettingsChrome(unittest.TestCase):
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
                for idx, (label, width, height) in enumerate(VIEWPORTS):
                    volume = 30 + idx * 10
                    cdp.console_errors.clear()
                    cdp.page_errors.clear()
                    cdp.call("Emulation.setDeviceMetricsOverride",
                             {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": width < 600})
                    cdp.call("Page.navigate", {"url": srv.launch_url()})
                    ready = cdp.eval_js(_wait_js('document.readyState === "complete" && window.__siosControlCenter', "true"))
                    self.assertTrue(ready, f"{label}: shell did not load")
                    time.sleep(0.5)
                    initial = cdp.eval_js(
                        '(() => ({hidden: Boolean(document.getElementById("control-center-drawer").hidden),'
                        ' fetches: (window.__ccFetchLog || []).slice(), ' + _OVERFLOW + '}))()'
                    )
                    self.assertTrue(initial["hidden"], f"{label}: drawer must be closed on load")
                    eager = [u for u in initial["fetches"] if "/api/journal/" in u or "/api/quick-settings/" in u
                             or "/api/watchdog" in u or "/api/games/" in u or "/api/rewind/" in u]
                    self.assertEqual(eager, [], f"{label}: eager Control Center fetches {eager}")
                    self.assertLessEqual(initial["overflow"], 1, f"{label}: overflow on load")

                    cdp.eval_js("window.__siosControlCenter.openTab('games-devices')")
                    games = cdp.eval_js(_wait_js(
                        'document.getElementById("cc-qs-volume-value").textContent.indexOf("%") >= 0',
                        '(() => ({card: Boolean(document.getElementById("cc-quick-settings-card")),'
                        ' title: (document.querySelector("#cc-quick-settings-card h3") || {}).textContent || "",'
                        ' volume: Boolean(document.getElementById("cc-qs-volume")),'
                        ' muted: Boolean(document.getElementById("cc-qs-muted")),'
                        ' brightness: Boolean(document.getElementById("cc-qs-brightness")),'
                        ' wifi: Boolean(document.getElementById("cc-qs-wifi")),'
                        ' bluetooth: Boolean(document.getElementById("cc-qs-bluetooth")),'
                        ' scale: Boolean(document.getElementById("cc-qs-scale")),'
                        ' layout: Boolean(document.getElementById("cc-qs-layout")),'
                        ' scan: (document.getElementById("cc-qs-scan-btn") || {}).textContent || "",'
                        ' fetches: (window.__ccFetchLog || []).slice(), ' + _OVERFLOW + '}))()'
                    ))
                    self.assertTrue(games["card"], f"{label}: quick settings card missing")
                    self.assertIn("Quick Settings & Wi-Fi", games["title"])
                    for key in ("volume", "muted", "brightness", "wifi", "bluetooth", "scale", "layout"):
                        self.assertTrue(games[key], f"{label}: missing {key}")
                    self.assertIn("Scan Wi-Fi", games["scan"])
                    self.assertTrue(any("/api/quick-settings/live" in u for u in games["fetches"]), f"{label}: {games}")
                    self.assertFalse(any("/api/journal/" in u for u in games["fetches"]), f"{label}: {games}")
                    self.assertLessEqual(games["overflow"], 1, f"{label}: overflow on games {games}")

                    cdp.eval_js(
                        "(() => { const s = document.getElementById('cc-qs-volume'); s.value = '" + str(volume) + "';"
                        " s.dispatchEvent(new Event('input', {bubbles: true}));"
                        " s.dispatchEvent(new Event('change', {bubbles: true})); return true; })()"
                    )
                    saved = cdp.eval_js(_wait_js(
                        "document.getElementById('cc-qs-status').textContent.includes('Saved volume')",
                        '(() => ({status: document.getElementById("cc-qs-status").textContent,'
                        ' value: document.getElementById("cc-qs-volume-value").textContent, ' + _OVERFLOW + '}))()'
                    ))
                    self.assertIn("Saved volume", saved["status"], f"{label}: {saved}")
                    self.assertEqual(saved["value"].split("%")[0], str(volume), f"{label}: {saved}")
                    st, q = _request(host, port, "GET", "/api/quick-settings/live")
                    self.assertEqual(q["settings"]["volume_pct"], volume)
                    self.assertLessEqual(saved["overflow"], 1, f"{label}: overflow after volume")

                    cdp.eval_js("document.getElementById('cc-qs-scan-btn').click()")
                    scan = cdp.eval_js(_wait_js(
                        "!document.getElementById('cc-qs-wifi-note').textContent.includes('Scanning')"
                        " && !document.getElementById('cc-qs-wifi-note').textContent.includes('appear here')",
                        '(() => ({note: document.getElementById("cc-qs-wifi-note").textContent}))()'
                    ))
                    self.assertTrue(scan["note"].strip(), f"{label}: empty scan note")

                    cdp.eval_js("window.__siosControlCenter.openTab('rewind')")
                    rw = cdp.eval_js(_wait_js(
                        'document.querySelectorAll("#cc-journal-list [data-journal-id]").length >= 1',
                        '(() => ({card: Boolean(document.getElementById("cc-journal-card")),'
                        ' title: (document.querySelector("#cc-journal-card .cc-section-title") || {}).textContent || "",'
                        ' entries: document.querySelectorAll("#cc-journal-list [data-journal-id]").length,'
                        ' undo: document.querySelectorAll("#cc-journal-list [data-journal-undo]").length,'
                        ' last: (document.getElementById("cc-journal-undo-last-btn") || {}).textContent || "",'
                        ' text: document.getElementById("cc-journal-list").textContent,'
                        ' fetches: (window.__ccFetchLog || []).slice(), ' + _OVERFLOW + '}))()'
                    ))
                    self.assertTrue(rw["card"], f"{label}: journal card missing")
                    self.assertIn("Action Journal & Undo", rw["title"])
                    self.assertGreaterEqual(rw["entries"], 1, f"{label}: {rw}")
                    self.assertGreaterEqual(rw["undo"], 1, f"{label}: {rw}")
                    self.assertIn("Undo Last Action", rw["last"])
                    self.assertIn(f"Volume {volume}%", rw["text"], f"{label}: {rw}")
                    self.assertTrue(any("/api/journal/live" in u for u in rw["fetches"]), f"{label}: {rw}")
                    self.assertLessEqual(rw["overflow"], 1, f"{label}: overflow on rewind {rw}")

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
