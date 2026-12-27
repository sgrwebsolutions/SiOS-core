"""Personal Learning & Offline Artifact Trust Verifier in Breath Evolved (ADR 0094)."""

from __future__ import annotations

import ast
import hashlib
import http.client
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from sios.ants.signing import Signer
from sios.core.chat_router import route_chat_message
from sios.personal.engine import PersonalLearningEngine
from sios.trust.provenance import build_provenance, sign_provenance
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


def _seed(base: Path) -> PersonalLearningEngine:
    eng = PersonalLearningEngine(base / "personal")
    for day in range(1, 6):
        eng.observe_event(routine_key="morning_notes", label="Morning notes", hour=9, day=day,
                          apps=["notes"], files=["ProjectAlpha.md"], goal_prompt="open morning notes")
        eng.observe_event(routine_key="evening_music", label="Evening music", hour=19, day=day, apps=["music"])
    return eng


class _ServerCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.base = self.tmp / "sios_home"
        self.base.mkdir()
        self.eng = _seed(self.base)
        self.srv = BreathShellServer(base_dir=self.base, approval_verifier=StaticApprovalVerifier(approved=True))
        self.host, self.port = self.srv.start()

    def tearDown(self) -> None:
        self.srv.stop()
        self._td.cleanup()


class TestPersonalHTTP(_ServerCase):
    def test_live_is_read_only_snapshot(self) -> None:
        before = (self.base / "personal" / "profile.json").read_bytes()
        st, d = _request(self.host, self.port, "GET", "/api/personal/live")
        self.assertEqual(st, 200, d)
        self.assertTrue(d["read_only"])
        self.assertEqual(d["routines_count"], 2)
        self.assertIn("settings", d)
        self.assertTrue(d["settings"]["enabled"])
        self.assertIsInstance(d["suggestions"], list)
        self.assertIn("reason", d["prewarm"])
        self.assertEqual(d["shortcuts"], [])
        self.assertEqual(d["knowledge"]["routines"][0]["key"] in ("morning_notes", "evening_music"), True)
        self.assertEqual((self.base / "personal" / "profile.json").read_bytes(), before)

    def test_shortcut_bind_and_rejections(self) -> None:
        st, d = _request(self.host, self.port, "POST", "/api/personal/shortcut",
                         {"phrase": "  Project   Alpha time ", "routine_key": "morning_notes"})
        self.assertEqual(st, 200, d)
        self.assertEqual(d["shortcuts_count"], 1)
        self.assertEqual(d["shortcuts"][0]["phrase"], "project alpha time")
        for body in ({"phrase": "", "routine_key": "morning_notes"}, {"phrase": "   ", "routine_key": "morning_notes"},
                     {"phrase": "x" * 121, "routine_key": "morning_notes"}, {"phrase": "ok", "routine_key": ""},
                     {"phrase": "ok"}, {"phrase": "ok", "routine_key": "no_such_routine"}):
            st, d = _request(self.host, self.port, "POST", "/api/personal/shortcut", body)
            self.assertEqual(st, 400, (body, d))
        st, d = _request(self.host, self.port, "GET", "/api/personal/live")
        self.assertEqual(d["shortcuts_count"], 1)

    def test_settings_toggle(self) -> None:
        st, d = _request(self.host, self.port, "POST", "/api/personal/settings", {"enabled": False})
        self.assertEqual(st, 200, d)
        self.assertFalse(d["settings"]["enabled"])
        self.assertFalse(PersonalLearningEngine(self.base / "personal").settings().enabled)
        st, d = _request(self.host, self.port, "POST", "/api/personal/settings", {"enabled": True, "paused": True})
        self.assertEqual(st, 200, d)
        self.assertTrue(d["settings"]["paused"])
        for body in ({"enabled": "yes"}, {}, {"paused": 1}):
            st, d = _request(self.host, self.port, "POST", "/api/personal/settings", body)
            self.assertEqual(st, 400, (body, d))

    def test_forget_and_dont_learn(self) -> None:
        st, d = _request(self.host, self.port, "POST", "/api/personal/forget", {"mode": "forget", "key": "evening_music"})
        self.assertEqual(st, 200, d)
        self.assertTrue(d["removed"])
        self.assertEqual(d["routines_count"], 1)
        st, d = _request(self.host, self.port, "POST", "/api/personal/forget", {"mode": "dont_learn", "key": "morning_notes"})
        self.assertEqual(st, 200, d)
        self.assertEqual(d["routines_count"], 0)
        self.assertIn("morning_notes", d["do_not_learn"])
        st, d = _request(self.host, self.port, "POST", "/api/personal/forget", {"mode": "forget", "key": ""})
        self.assertEqual(st, 400)
        st, d = _request(self.host, self.port, "POST", "/api/personal/forget", {"mode": "explode", "key": "x"})
        self.assertEqual(st, 400)

    def test_reset_is_fail_closed_and_single_use(self) -> None:
        reset = {"mode": "reset"}
        for body in (reset, dict(reset, confirmed=True), dict(reset, confirmed=True, approval_token="bogus")):
            st, d = _request(self.host, self.port, "POST", "/api/personal/forget", body)
            self.assertEqual(st, 403, (body, d))
        wrong = _token(self.host, self.port, "memory_clear", "all")
        st, d = _request(self.host, self.port, "POST", "/api/personal/forget", dict(reset, confirmed=True, approval_token=wrong))
        self.assertEqual(st, 403, d)
        tok_nc = _token(self.host, self.port, "personal_reset", "all")
        st, d = _request(self.host, self.port, "POST", "/api/personal/forget", dict(reset, approval_token=tok_nc))
        self.assertEqual(st, 403, d)
        st, live = _request(self.host, self.port, "GET", "/api/personal/live")
        self.assertEqual(live["routines_count"], 2, "rejected resets must not change anything")

        tok = _token(self.host, self.port, "personal_reset", "all")
        st, d = _request(self.host, self.port, "POST", "/api/personal/forget", dict(reset, confirmed=True, approval_token=tok))
        self.assertEqual(st, 200, d)
        self.assertEqual(d["routines_count"], 0)
        self.assertTrue(d["settings"]["enabled"])
        st, d = _request(self.host, self.port, "POST", "/api/personal/forget", dict(reset, confirmed=True, approval_token=tok))
        self.assertEqual(st, 403, "replayed token must be rejected")


class TestTrustHTTP(_ServerCase):
    def setUp(self) -> None:
        super().setUp()
        self.artifact = self.tmp / "artifact.bin"
        self.artifact.write_bytes(b"ProjectAlpha artifact for Alex\n")
        self.digest = hashlib.sha256(self.artifact.read_bytes()).hexdigest()
        self.prov = self.tmp / "artifact.provenance.json"
        env = sign_provenance(build_provenance(self.artifact), Signer.generate())
        self.prov.write_text(json.dumps(env), encoding="utf-8")

    def _verify(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return _request(self.host, self.port, "POST", "/api/trust/verify", body)

    def test_digest_expected_and_provenance(self) -> None:
        before = self.artifact.read_bytes()
        st, d = self._verify({"artifact_path": str(self.artifact)})
        self.assertEqual(st, 200, d)
        self.assertEqual(d["sha256"], self.digest)
        self.assertEqual(d["verdict"], "digest_only")
        self.assertFalse(d["executed"])

        st, d = self._verify({"artifact_path": str(self.artifact), "expected_sha256": self.digest.upper()})
        self.assertEqual(st, 200, d)
        self.assertTrue(d["expected_match"])
        self.assertEqual(d["verdict"], "verified")

        st, d = self._verify({"artifact_path": str(self.artifact), "expected_sha256": "0" * 64})
        self.assertEqual(d["verdict"], "mismatch")
        self.assertFalse(d["expected_match"])

        st, d = self._verify({"artifact_path": str(self.artifact), "provenance_path": str(self.prov)})
        self.assertEqual(st, 200, d)
        self.assertTrue(d["provenance"]["ok"], d)
        self.assertEqual(d["verdict"], "verified")
        self.assertTrue(d["trust_report"]["ok"])

        env = json.loads(self.prov.read_text(encoding="utf-8"))
        env["statement"]["subject"][0]["name"] = "tampered"
        tampered = self.tmp / "tampered.provenance.json"
        tampered.write_text(json.dumps(env), encoding="utf-8")
        st, d = self._verify({"artifact_path": str(self.artifact), "provenance_path": str(tampered)})
        self.assertEqual(st, 200, d)
        self.assertFalse(d["provenance"]["ok"])
        self.assertEqual(d["verdict"], "mismatch")

        other = self.tmp / "other.bin"
        other.write_bytes(b"different content")
        st, d = self._verify({"artifact_path": str(other), "provenance_path": str(self.prov)})
        self.assertEqual(d["verdict"], "mismatch")
        self.assertEqual(self.artifact.read_bytes(), before)

    def test_bad_paths_rejected(self) -> None:
        secret_dir = self.tmp / ".ssh"
        secret_dir.mkdir()
        key = secret_dir / "id_ed25519"
        key.write_text("PRIVATE", encoding="utf-8")
        link = self.tmp / "innocent.txt"
        link.symlink_to(key)
        cases = [
            {},
            {"artifact_path": ""},
            {"artifact_path": str(self.tmp / "missing.bin")},
            {"artifact_path": str(self.tmp)},
            {"artifact_path": str(self.tmp) + "/../" + self.tmp.name + "/artifact.bin"},
            {"artifact_path": str(key)},
            {"artifact_path": str(link)},
            {"artifact_path": "/dev/null"},
            {"artifact_path": str(self.artifact), "expected_sha256": "xyz"},
            {"artifact_path": str(self.artifact), "provenance_path": str(self.tmp / "nope.json")},
            {"artifact_path": str(self.artifact), "provenance_path": str(self.tmp)},
        ]
        for body in cases:
            st, d = self._verify(body)
            self.assertEqual(st, 400, (body, d))
        bad_json = self.tmp / "bad.json"
        bad_json.write_text("{not json", encoding="utf-8")
        st, d = self._verify({"artifact_path": str(self.artifact), "provenance_path": str(bad_json)})
        self.assertEqual(st, 400, d)
        # Relative paths resolve inside the SiOS home.
        (self.base / "rel.txt").write_text("rel", encoding="utf-8")
        st, d = self._verify({"artifact_path": "rel.txt"})
        self.assertEqual(st, 200, d)


class TestPersonalTrustChat(_ServerCase):
    def test_intents(self) -> None:
        res = route_chat_message("what have you learned about me", base_dir=self.base)
        self.assertTrue(res.handled)
        self.assertEqual(res.suggested_tab, "memory")
        self.assertIn("2 routine(s)", res.reply)
        self.assertIn("learning is on", res.reply)
        for q in ("my learned routines", "my personal shortcuts"):
            r = route_chat_message(q, base_dir=self.base)
            self.assertEqual(r.intent, "personal_learning_status", q)

        res = route_chat_message("verify artifact", base_dir=self.base)
        self.assertTrue(res.handled)
        self.assertEqual(res.suggested_tab, "privacy")
        self.assertIn("SHA-256", res.reply)
        for q in ("check provenance", "verify sha256"):
            r = route_chat_message(q, base_dir=self.base)
            self.assertEqual(r.intent, "trust_verify_help", q)

        before = (self.base / "personal" / "profile.json").read_bytes()
        self.assertFalse(route_chat_message("project alpha time", base_dir=self.base).handled
                         and route_chat_message("project alpha time", base_dir=self.base).intent == "personal_shortcut_lookup")
        self.eng.bind_shortcut("project alpha time", "morning_notes")
        before = (self.base / "personal" / "profile.json").read_bytes()
        res = route_chat_message("project alpha time", base_dir=self.base)
        self.assertTrue(res.handled)
        self.assertEqual(res.intent, "personal_shortcut_lookup")
        self.assertEqual(res.suggested_tab, "memory")
        self.assertIn("Morning notes", res.reply)
        self.assertEqual((self.base / "personal" / "profile.json").read_bytes(), before)

    def test_python_310_ast_compatible(self) -> None:
        for rel in ("src/sios/ui/personal_trust_api.py", "src/sios/core/chat_router.py", "src/sios/ui/web_shell.py",
                    "tests/test_personal_and_trust_shell.py"):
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


class TestPersonalTrustChrome(unittest.TestCase):
    def test_cards_across_viewports(self) -> None:
        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            artifact = Path(td) / "artifact.bin"
            artifact.write_bytes(b"ProjectAlpha artifact\n")
            digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, Path(td) / "chrome_profile")
            checked = 0
            try:
                cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": _FETCH_LOG})
                for idx, (label, width, height) in enumerate(VIEWPORTS):
                    _seed(base)
                    phrase = f"alpha phrase {idx}"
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
                    eager = [u for u in initial["fetches"] if "/api/personal/" in u or "/api/trust/" in u
                             or "/api/memory/" in u or "/api/privacy/" in u or "/api/watchdog" in u]
                    self.assertEqual(eager, [], f"{label}: eager Control Center fetches {eager}")
                    self.assertLessEqual(initial["overflow"], 1, f"{label}: overflow on load")

                    cdp.eval_js("window.__siosControlCenter.openTab('memory')")
                    mem = cdp.eval_js(_wait_js(
                        'document.querySelectorAll("#cc-personal-routines [data-personal-key]").length >= 2',
                        '(() => ({card: Boolean(document.getElementById("cc-personal-card")),'
                        ' title: (document.querySelector("#cc-personal-card .cc-section-title") || {}).textContent || "",'
                        ' routines: document.querySelectorAll("#cc-personal-routines [data-personal-key]").length,'
                        ' forget: document.querySelectorAll("#cc-personal-card [data-personal-forget]").length,'
                        ' dont: document.querySelectorAll("#cc-personal-card [data-personal-dont-learn]").length,'
                        ' toggle: Boolean(document.getElementById("cc-personal-enabled-toggle")),'
                        ' reset: (document.getElementById("cc-personal-reset-btn") || {}).textContent || "",'
                        ' fetches: (window.__ccFetchLog || []).slice(), ' + _OVERFLOW + '}))()'
                    ))
                    self.assertTrue(mem["card"], f"{label}: personal card missing")
                    self.assertIn("What SiOS Learned", mem["title"])
                    self.assertGreaterEqual(mem["routines"], 2, f"{label}: {mem}")
                    self.assertGreaterEqual(mem["forget"], 2, f"{label}: {mem}")
                    self.assertGreaterEqual(mem["dont"], 2, f"{label}: {mem}")
                    self.assertTrue(mem["toggle"])
                    self.assertIn("Reset All Learned Routines", mem["reset"])
                    self.assertTrue(any("/api/personal/live" in u for u in mem["fetches"]), f"{label}: {mem}")
                    self.assertLessEqual(mem["overflow"], 1, f"{label}: overflow on memory {mem}")

                    cdp.eval_js(
                        "(() => { document.getElementById('cc-personal-phrase-input').value = " + json.dumps(phrase) + ";"
                        " document.getElementById('cc-personal-routine-input').value = 'morning_notes';"
                        " document.getElementById('cc-personal-shortcut-form').requestSubmit(); return true; })()"
                    )
                    bound = cdp.eval_js(_wait_js(
                        "document.getElementById('cc-personal-shortcuts').textContent.includes(" + json.dumps(phrase) + ")",
                        '(() => ({text: document.getElementById("cc-personal-shortcuts").textContent,'
                        ' status: document.getElementById("cc-personal-action-status").textContent, ' + _OVERFLOW + '}))()'
                    ))
                    self.assertIn(phrase, bound["text"], f"{label}: shortcut not bound {bound}")
                    self.assertIn("morning_notes", PersonalLearningEngine(base / "personal").profile().shortcuts[phrase]["routine_key"])
                    self.assertLessEqual(bound["overflow"], 1, f"{label}: overflow after bind")

                    cdp.eval_js("window.__siosControlCenter.openTab('privacy')")
                    priv = cdp.eval_js(_wait_js(
                        '!document.getElementById("cc-privacy-content").textContent.includes("Open to")',
                        '(() => ({card: Boolean(document.getElementById("cc-trust-card")),'
                        ' title: (document.querySelector("#cc-trust-card .cc-section-title") || {}).textContent || "",'
                        ' btn: (document.getElementById("cc-trust-verify-btn") || {}).textContent || "",'
                        ' fetches: (window.__ccFetchLog || []).slice(), ' + _OVERFLOW + '}))()'
                    ))
                    self.assertTrue(priv["card"], f"{label}: trust card missing")
                    self.assertIn("Artifact Trust & Provenance Verifier", priv["title"])
                    self.assertIn("Verify Artifact", priv["btn"])
                    self.assertTrue(any("/api/privacy/live" in u for u in priv["fetches"]), f"{label}: {priv}")
                    self.assertLessEqual(priv["overflow"], 1, f"{label}: overflow on privacy")

                    cdp.eval_js(
                        "(() => { document.getElementById('cc-trust-artifact-input').value = " + json.dumps(str(artifact)) + ";"
                        " document.getElementById('cc-trust-expected-input').value = " + json.dumps(digest) + ";"
                        " document.getElementById('cc-trust-verify-btn').click(); return true; })()"
                    )
                    ver = cdp.eval_js(_wait_js(
                        "document.getElementById('cc-trust-result').textContent.includes(" + json.dumps(digest) + ")",
                        '(() => ({text: document.getElementById("cc-trust-result").textContent, ' + _OVERFLOW + '}))()'
                    ))
                    self.assertIn(digest, ver["text"], f"{label}: digest not shown {ver}")
                    self.assertIn("VERIFIED", ver["text"], f"{label}: {ver}")
                    self.assertLessEqual(ver["overflow"], 1, f"{label}: overflow after verify")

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
