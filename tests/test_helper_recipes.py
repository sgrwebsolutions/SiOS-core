"""Manual Mode Helper & Goal Recipes in Breath Evolved (ADR 0096)."""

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
CUSTOM_ID = "learned.projectalpha_notes"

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


_OVERFLOW = "overflow: document.documentElement.scrollWidth - window.innerWidth"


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


def _seed_custom(base: Path) -> None:
    from sios.goals.composer import save_learned_recipe
    from sios.goals.schema import CapabilityRecipe
    from sios.ui.helper_recipes_api import _scoped_sios_home

    rec = CapabilityRecipe(
        id=CUSTOM_ID,
        capability="custom.projectalpha",
        title="Tidy ProjectAlpha notes",
        working_text="Tidying ProjectAlpha notes",
        action="script_recipe",
        params={"script": "echo hi", "language": "bash"},
        tier="B",
        risk_level="confirm",
        sandbox_verified=True,
    )
    with _scoped_sios_home(base):
        save_learned_recipe(rec)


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


class TestManualHelperHTTP(_ServerCase):
    def test_live_defaults_and_privacy_flags(self) -> None:
        st, d = self.req("GET", "/api/helper/live")
        self.assertEqual(st, 200, d)
        self.assertTrue(d["read_only"])
        self.assertTrue(d["local_only"])
        self.assertFalse(d["uploads_screenshots"])
        self.assertIn("never upload", d["status_note"])
        self.assertEqual(d["settings"], {"enabled": True, "sensitivity": "balanced", "quiet_hours": False})
        self.assertEqual(d["nudges"], [])
        self.assertEqual(d["prompts"]["offer"], "Do you want some help?")
        self.assertEqual(os.environ.get("SIOS_HOME"), self._prev_home)

    def test_settings_persist_and_validate(self) -> None:
        st, d = self.req("POST", "/api/helper/settings", {"enabled": False, "sensitivity": "proactive", "quiet_hours": True})
        self.assertEqual(st, 200, d)
        self.assertEqual(d["settings"], {"enabled": False, "sensitivity": "proactive", "quiet_hours": True})
        saved = json.loads((self.base / "helper_settings.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["sensitivity"], "proactive")
        self.assertFalse(saved["enabled"])
        cfg = json.loads((self.base / "config.json").read_text(encoding="utf-8"))
        self.assertFalse(cfg["helper"]["enabled"])
        st, d = self.req("GET", "/api/helper/live")
        self.assertEqual(d["sensitivity"], "proactive")
        self.assertTrue(d["quiet_hours"])
        for bad in ({"sensitivity": "loud"}, {"enabled": "yes"}, {"quiet_hours": 1}, {"unknown": True}, {},
                    {"sensitivity": ["gentle"]}):
            st, d = self.req("POST", "/api/helper/settings", bad)
            self.assertEqual(st, 400, (bad, d))
        st, d = self.req("GET", "/api/helper/live")
        self.assertEqual(d["settings"], {"enabled": False, "sensitivity": "proactive", "quiet_hours": True})

    def test_nudges_listed_and_cleared(self) -> None:
        log = self.base / "helper_log.jsonl"
        log.write_text(
            json.dumps({"ts": 1798000000.0, "action": "offer", "event": {"kind": "error_dialog", "target": "setup.exe"}}) + "\n"
            + json.dumps({"ts": 1798000001.0, "action": "no_thanks", "task_key": "error_dialog:setup.exe"}) + "\n",
            encoding="utf-8",
        )
        st, d = self.req("GET", "/api/helper/live")
        self.assertEqual(d["nudge_count"], 1)
        self.assertEqual(d["dismissal_count"], 1)
        self.assertEqual(d["nudges"][1]["target"], "setup.exe")
        st, d = self.req("POST", "/api/helper/settings", {"clear_nudges": True})
        self.assertEqual(st, 200, d)
        self.assertTrue(d["cleared_nudges"])
        self.assertEqual(d["nudges"], [])
        self.assertEqual(log.read_text(encoding="utf-8"), "")

    def test_preview_is_dry_run_and_writes_nothing(self) -> None:
        before = sorted(str(p.relative_to(self.base)) for p in self.base.rglob("*") if p.is_file())
        st, d = self.req("POST", "/api/helper/preview", {
            "situation": "setup.exe failed to launch", "window_title": "Display Settings",
            "recent_errors": ["cannot open setup.exe"],
        })
        self.assertEqual(st, 200, d)
        self.assertTrue(d["dry_run"])
        self.assertFalse(d["executed"])
        self.assertEqual(d["offer_prompt"], "Do you want some help?")
        self.assertIn("is this what you wanted to do?", d["confirm_prompt"])
        self.assertIn("setup.exe", d["confirm_prompt"])
        self.assertTrue(d["proposed_steps"])
        self.assertGreater(d["confidence"], 0)
        self.assertEqual(sorted(str(p.relative_to(self.base)) for p in self.base.rglob("*") if p.is_file()), before)
        self.assertFalse((self.base / "helper_log.jsonl").exists())
        self.assertFalse((self.base / "helper_profile.json").exists())
        st, d = self.req("POST", "/api/helper/preview", {"window_title": "Sound - Dummy Output"})
        self.assertEqual(st, 200, d)
        self.assertIn("audio", d["intent_phrase"].lower())
        for bad in ({}, {"situation": ""}, {"situation": 5}, {"recent_errors": "x"}):
            st, d = self.req("POST", "/api/helper/preview", bad)
            self.assertEqual(st, 400, (bad, d))


class TestRecipesHTTP(_ServerCase):
    def test_live_lists_builtin_and_self_written(self) -> None:
        st, d = self.req("GET", "/api/recipes/live")
        self.assertEqual(st, 200, d)
        self.assertTrue(d["read_only"])
        self.assertGreater(d["summary"]["built_in"], 0)
        self.baseline_custom = d["summary"]["self_written"]
        self.assertFalse(any(r["id"] == CUSTOM_ID for r in d["recipes"]))
        self.assertGreater(d["summary"]["capabilities_count"], 0)
        for r in d["recipes"]:
            for key in ("id", "name", "description", "source", "sandboxed", "steps_count", "domain"):
                self.assertIn(key, r)
            self.assertIn(r["source"], ("built-in", "self-written"))
            if r["source"] == "built-in":
                self.assertEqual(sum(1 for x in d["recipes"] if x["source"] == "built-in"), d["summary"]["built_in"])
        _seed_custom(self.base)
        st, d = self.req("GET", "/api/recipes/live")
        self.assertEqual(d["summary"]["self_written"], self.baseline_custom + 1)
        custom = [r for r in d["recipes"] if r["id"] == CUSTOM_ID]
        self.assertEqual(len(custom), 1)
        self.assertEqual(custom[0]["source"], "self-written")
        self.assertTrue(custom[0]["sandboxed"])

    def test_goal_preview_is_offline_dry_run(self) -> None:
        before = sorted(str(p.relative_to(self.base)) for p in self.base.rglob("*") if p.is_file())
        st, d = self.req("POST", "/api/recipes/preview", {"goal": "connect my bluetooth headphones"})
        self.assertEqual(st, 200, d)
        self.assertTrue(d["dry_run"])
        self.assertFalse(d["executed"])
        self.assertTrue(d["offline"])
        self.assertTrue(d["steps"])
        self.assertTrue(d["required_capabilities"])
        self.assertIsNotNone(d["matched_recipe"])
        st, d = self.req("POST", "/api/recipes/preview", {"goal": "make coffee on mars"})
        self.assertEqual(st, 200, d)
        self.assertTrue(d["dry_run"])
        self.assertEqual(sorted(str(p.relative_to(self.base)) for p in self.base.rglob("*") if p.is_file()), before)
        for bad in ({}, {"goal": ""}, {"goal": 3}):
            st, d = self.req("POST", "/api/recipes/preview", bad)
            self.assertEqual(st, 400, (bad, d))

    def test_remove_denies_builtin_and_traversal(self) -> None:
        _seed_custom(self.base)
        _st, base_live = self.req("GET", "/api/recipes/live")
        expected = base_live["summary"]["self_written"]
        st, d = self.req("POST", "/api/recipes/remove", {"recipe_id": "audio.unmute"})
        self.assertEqual(st, 403, d)
        self.assertEqual(d["error"], "builtin_recipe_protected")
        for bad in ("../../etc/passwd", "..", "a/b", "a\\b", "/abs", "", "learned/../x", None, 7):
            st, d = self.req("POST", "/api/recipes/remove", {"recipe_id": bad})
            self.assertEqual(st, 400, (bad, d))
        st, d = self.req("POST", "/api/recipes/remove", {"recipe_id": "learned.does_not_exist"})
        self.assertEqual(st, 404, d)
        st, d = self.req("GET", "/api/recipes/live")
        self.assertEqual(d["summary"]["self_written"], expected)
        self.assertTrue(any(r["id"] == CUSTOM_ID for r in d["recipes"]))

    def test_remove_custom_two_step_fail_closed(self) -> None:
        _seed_custom(self.base)
        _st, base_live = self.req("GET", "/api/recipes/live")
        expected = base_live["summary"]["self_written"]
        st, d = self.req("POST", "/api/recipes/remove", {"recipe_id": CUSTOM_ID})
        self.assertEqual(st, 409, d)
        self.assertTrue(d["requires_confirm"])
        self.assertEqual(d["challenge"]["action"], "recipe.remove")
        self.assertEqual(d["challenge"]["target"], CUSTOM_ID)
        self.assertTrue(d["challenge"]["challenge_id"])
        for tok in ("bogus", _token(self.host, self.port, "journal_undo", CUSTOM_ID),
                    _token(self.host, self.port, "recipe.remove", "learned.other")):
            st, d = self.req("POST", "/api/recipes/remove", {"recipe_id": CUSTOM_ID, "confirm_token": tok})
            self.assertEqual(st, 403, d)
        st, d = self.req("GET", "/api/recipes/live")
        self.assertEqual(d["summary"]["self_written"], expected)
        self.assertTrue(any(r["id"] == CUSTOM_ID for r in d["recipes"]))

        tok = _token(self.host, self.port, "recipe.remove", CUSTOM_ID)
        st, d = self.req("POST", "/api/recipes/remove", {"recipe_id": CUSTOM_ID, "confirm_token": tok})
        self.assertEqual(st, 200, d)
        self.assertTrue(d["removed"])
        self.assertEqual(d["summary"]["self_written"], expected - 1)
        self.assertFalse(any(r["id"] == CUSTOM_ID for r in d["recipes"]))
        st, d = self.req("POST", "/api/recipes/remove", {"recipe_id": CUSTOM_ID, "confirm_token": tok})
        self.assertEqual(st, 404, d)
        journal = (self.base / "journal.jsonl").read_text(encoding="utf-8")
        self.assertIn("recipe_remove", journal)
        decisions = list(self.base.rglob("*decisions*"))
        self.assertTrue(decisions, "confirmation audit log missing")
        self.assertIn("recipe.remove", decisions[0].read_text(encoding="utf-8"))


class TestHelperRecipesChat(unittest.TestCase):
    def test_read_only_intents_and_manual_mode_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for q in ("manual helper", "screen helper", "manual mode helper", "is the screen helper on"):
                r = route_chat_message(q, base_dir=base)
                self.assertTrue(r.handled, q)
                self.assertEqual(r.intent, "manual_helper_status", q)
                self.assertEqual(r.suggested_tab, "rewind", q)
                self.assertTrue(r.data["read_only"])
            for q in ("goal recipes", "list my recipes", "self-written recipes", "what capabilities do you have"):
                r = route_chat_message(q, base_dir=base)
                self.assertTrue(r.handled, q)
                self.assertEqual(r.intent, "goal_recipes_status", q)
                self.assertEqual(r.suggested_tab, "apps", q)
            self.assertFalse(route_chat_message("I wanna use the pc manually", base_dir=base).handled)

            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                st, d = _request(host, port, "POST", "/api/chat", {"text": "I wanna use the pc manually"})
                self.assertEqual(d["action"], "switch_manual", d)
                st, d = _request(host, port, "POST", "/api/chat", {"text": "manual mode helper"})
                self.assertEqual(d.get("intent"), "manual_helper_status", d)
                self.assertEqual(d.get("suggested_tab"), "rewind", d)
                st, d = _request(host, port, "POST", "/api/chat", {"text": "goal recipes"})
                self.assertEqual(d.get("suggested_tab"), "apps", d)
            finally:
                srv.stop()


class TestHelperRecipesHygiene(unittest.TestCase):
    def test_python310_and_function_lengths(self) -> None:
        for rel in ("src/sios/ui/helper_recipes_api.py", "tests/test_helper_recipes.py"):
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"), feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertLessEqual(node.end_lineno - node.lineno + 1, 250, f"{rel}:{node.name}")
        js = (ROOT / "src/sios/ui/web/control_center.js").read_text(encoding="utf-8")
        self.assertNotIn("innerHTML", js)


class TestHelperRecipesChrome(unittest.TestCase):
    def test_cards_across_viewports(self) -> None:
        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            _seed_custom(base)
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
                    ready = cdp.eval_js(_wait_js('document.readyState === "complete" && window.__siosControlCenter', "true"))
                    self.assertTrue(ready, f"{label}: shell did not load")
                    time.sleep(0.5)
                    initial = cdp.eval_js(
                        '(() => ({hidden: Boolean(document.getElementById("control-center-drawer").hidden),'
                        ' fetches: (window.__ccFetchLog || []).slice(), ' + _OVERFLOW + '}))()'
                    )
                    self.assertTrue(initial["hidden"], f"{label}: drawer must be closed on load")
                    eager = [u for u in initial["fetches"] if any(k in u for k in (
                            "/api/helper/", "/api/recipes/", "/api/journal/", "/api/quick-settings/", "/api/apps",
                            "/api/watchdog", "/api/rewind/", "/api/memory", "/api/profiles/live"))]
                    self.assertEqual(eager, [], f"{label}: eager Control Center fetches {eager}")
                    self.assertLessEqual(initial["overflow"], 1, f"{label}: overflow on load")

                    cdp.eval_js("window.__siosControlCenter.openTab('rewind')")
                    rw = cdp.eval_js(_wait_js(
                        '(document.getElementById("cc-manual-helper-nudges") || {}).textContent.indexOf("Recent nudges") === 0',
                        '(() => ({card: Boolean(document.getElementById("cc-manual-helper-card")),'
                        ' title: (document.querySelector("#cc-manual-helper-card h3") || {}).textContent || "",'
                        ' privacy: (document.getElementById("cc-helper-privacy-badge") || {}).textContent || "",'
                        ' enabled: Boolean((document.getElementById("cc-manual-helper-enabled") || {}).checked),'
                        ' sens: (document.getElementById("cc-manual-helper-sensitivity") || {}).value || "",'
                        ' fetches: (window.__ccFetchLog || []).slice(), ' + _OVERFLOW + '}))()'
                    ))
                    self.assertTrue(rw["card"], f"{label}: helper card missing")
                    self.assertIn("Manual Mode Helper", rw["title"])
                    self.assertIn("never uploads screenshots", rw["privacy"])
                    self.assertTrue(rw["enabled"], f"{label}: {rw}")
                    self.assertEqual(rw["sens"], "balanced")
                    self.assertTrue(any("/api/helper/live" in u for u in rw["fetches"]), f"{label}: {rw}")
                    self.assertFalse(any("/api/recipes/" in u for u in rw["fetches"]), f"{label}: {rw}")
                    self.assertLessEqual(rw["overflow"], 1, f"{label}: overflow on rewind {rw}")

                    cdp.eval_js(
                        "(() => { document.getElementById('cc-manual-helper-situation').value = 'setup.exe failed to launch';"
                        " document.getElementById('cc-manual-helper-preview-form').requestSubmit(); return true; })()"
                    )
                    hp = cdp.eval_js(_wait_js(
                        'document.querySelector("#cc-manual-helper-preview-box .cc-helper-preview")',
                        '(() => ({text: document.getElementById("cc-manual-helper-preview-box").textContent,'
                        ' steps: document.querySelectorAll("#cc-manual-helper-preview-box li").length}))()'
                    ))
                    self.assertIn("Do you want some help?", hp["text"], f"{label}: {hp}")
                    self.assertIn("is this what you wanted to do?", hp["text"], f"{label}: {hp}")
                    self.assertGreaterEqual(hp["steps"], 1, f"{label}: {hp}")

                    cdp.eval_js(
                        "(() => { const s = document.getElementById('cc-manual-helper-sensitivity'); s.value = 'gentle';"
                        " s.dispatchEvent(new Event('change', {bubbles: true})); return true; })()"
                    )
                    hs = cdp.eval_js(_wait_js(
                        'document.getElementById("cc-manual-helper-status").textContent.indexOf("saved") >= 0',
                        '(() => ({status: document.getElementById("cc-manual-helper-status").textContent}))()'
                    ))
                    self.assertIn("saved", hs["status"], f"{label}: {hs}")
                    st, live = _request(host, port, "GET", "/api/helper/live")
                    self.assertEqual(live["sensitivity"], "gentle")
                    _request(host, port, "POST", "/api/helper/settings", {"sensitivity": "balanced"})

                    cdp.eval_js("window.__siosControlCenter.openTab('apps')")
                    ap = cdp.eval_js(_wait_js(
                        'document.querySelectorAll("#cc-recipes-list [data-recipe-id]").length >= 1',
                        '(() => ({card: Boolean(document.getElementById("cc-recipes-card")),'
                        ' title: (document.querySelector("#cc-recipes-card h3") || {}).textContent || "",'
                        ' builtin: document.getElementById("cc-recipes-builtin-pill").textContent,'
                        ' custom: document.getElementById("cc-recipes-custom-pill").textContent,'
                        ' caps: document.getElementById("cc-recipes-caps-pill").textContent,'
                        ' remove: document.querySelectorAll("#cc-recipes-list [data-recipe-remove]").length,'
                        ' fetches: (window.__ccFetchLog || []).slice(), ' + _OVERFLOW + '}))()'
                    ))
                    self.assertTrue(ap["card"], f"{label}: recipes card missing")
                    self.assertIn("Goal Recipes & Capabilities", ap["title"])
                    self.assertIn("Built-in:", ap["builtin"])
                    _st, live_r = _request(host, port, "GET", "/api/recipes/live")
                    self.assertEqual(ap["custom"], "Self-written: " + str(live_r["summary"]["self_written"]), f"{label}: {ap}")
                    self.assertGreaterEqual(ap["remove"], 1, f"{label}: {ap}")
                    self.assertIn("Capabilities:", ap["caps"])
                    self.assertTrue(any("/api/recipes/live" in u for u in ap["fetches"]), f"{label}: {ap}")
                    self.assertLessEqual(ap["overflow"], 1, f"{label}: overflow on apps {ap}")

                    cdp.eval_js(
                        "(() => { const s = document.getElementById('cc-recipes-search'); s.value = 'ProjectAlpha';"
                        " s.dispatchEvent(new Event('input', {bubbles: true})); return true; })()"
                    )
                    flt = cdp.eval_js('document.querySelectorAll("#cc-recipes-list [data-recipe-id]").length')
                    self.assertEqual(flt, 1, f"{label}: search filter")
                    cdp.eval_js(
                        "(() => { const s = document.getElementById('cc-recipes-search'); s.value = '';"
                        " s.dispatchEvent(new Event('input', {bubbles: true})); return true; })()"
                    )

                    cdp.eval_js(
                        "(() => { document.getElementById('cc-recipes-goal').value = 'connect my bluetooth headphones';"
                        " document.getElementById('cc-recipes-preview-form').requestSubmit(); return true; })()"
                    )
                    rp = cdp.eval_js(_wait_js(
                        'document.querySelector("#cc-recipes-preview-box .cc-recipe-preview")',
                        '(() => ({text: document.getElementById("cc-recipes-preview-box").textContent}))()'
                    ))
                    self.assertIn("Dry-run", rp["text"], f"{label}: {rp}")
                    self.assertIn("Required capabilities", rp["text"], f"{label}: {rp}")

                    if label == "desktop":
                        cdp.eval_js('document.querySelector("#cc-recipes-list [data-recipe-remove=\\"' + CUSTOM_ID + '\\"]").click()')
                        modal = cdp.eval_js(_wait_js(
                            'document.getElementById("cc-confirm-modal") && !document.getElementById("cc-confirm-modal").hidden',
                            '(() => ({badge: document.getElementById("cc-confirm-action-badge").textContent}))()'
                        ))
                        self.assertEqual(modal["badge"], "recipe.remove", modal)
                        cdp.eval_js('document.getElementById("cc-confirm-cancel-btn").click()')
                        cdp.eval_js(_wait_js(
                            'document.getElementById("cc-confirm-modal").hidden'
                            ' && document.getElementById("cc-recipes-status").textContent.indexOf("cancelled") >= 0',
                            "true",
                        ))
                        st, live = _request(host, port, "GET", "/api/recipes/live")
                        self.assertTrue(any(r["id"] == CUSTOM_ID for r in live["recipes"]))

                        cdp.eval_js('document.querySelector("#cc-recipes-list [data-recipe-remove=\\"' + CUSTOM_ID + '\\"]").click()')
                        cdp.eval_js(_wait_js(
                            'document.getElementById("cc-confirm-modal") && !document.getElementById("cc-confirm-modal").hidden',
                            "true",
                        ))
                        cdp.eval_js('document.getElementById("cc-confirm-approve-btn").click()')
                        rm = cdp.eval_js(_wait_js(
                            '!document.querySelector("#cc-recipes-list [data-recipe-id=\\"' + CUSTOM_ID + '\\"]")',
                            '(() => ({status: document.getElementById("cc-recipes-status").textContent}))()'
                        ))
                        self.assertIn("Removed", rm["status"], rm)
                        _st, live = _request(host, port, "GET", "/api/recipes/live")
                        self.assertFalse(any(r["id"] == CUSTOM_ID for r in live["recipes"]))
                        _seed_custom(base)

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
