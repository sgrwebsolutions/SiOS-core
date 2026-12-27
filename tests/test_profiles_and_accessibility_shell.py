"""Live HTTP, chat router, and Headless Chrome tests for local profiles
(Guardian / Kid-Safe boundaries) and live accessibility in Breath Evolved (ADR 0091)."""

from __future__ import annotations

import http.client
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from sios.core.chat_router import route_chat_message
from sios.family.profiles import FamilyStore
from sios.ui.approval_dialog import StaticApprovalVerifier
from sios.ui.web_shell import BreathShellServer
from tests.test_breath_live_panels import _find_chrome, _open_cdp_session

VIEWPORTS = (("desktop", 1440, 900), ("tablet", 1024, 768), ("mobile", 390, 844))


def _http_json(
    host: str,
    port: int,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection(host, port, timeout=15)
    try:
        from tests.helpers import fetch_session_token
        headers: dict[str, str] = {"Host": f"{host}:{port}", "Origin": f"http://{host}:{port}", "X-SiOS-Token": fetch_session_token(host, port)}
        if extra_headers:
            headers.update(extra_headers)
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


def _two_step_token(host: str, port: int, action: str, target: str) -> str:
    st_ch, d_ch = _http_json(
        host, port, "POST", "/api/confirm/challenge",
        {"action": action, "target": target, "summary": "Confirm protected action"},
    )
    assert st_ch == 200 and d_ch.get("ok"), f"challenge failed: {st_ch} {d_ch}"
    st_ap, d_ap = _http_json(
        host, port, "POST", "/api/confirm/approve",
        {"challenge_id": d_ch["challenge_id"]},
        extra_headers={"X-SiOS-Confirm": "1"},
    )
    assert st_ap == 200 and d_ap.get("ok"), f"approve failed: {st_ap} {d_ap}"
    return str(d_ap["approval_token"])


def _seed_profiles(base: Path) -> None:
    store = FamilyStore(base, create_unix_users=False)
    store.add_profile("Alex", "1234", role="owner")
    store.add_profile("Robin", "2345", role="kid", age=9)


def _set_active(base: Path, name: str) -> None:
    store = FamilyStore(base, create_unix_users=False)
    prof = store.get(name)
    assert prof is not None
    store.active_path.write_text(
        json.dumps({"name": prof.name, "unix_user": prof.unix_user, "role": prof.role}), encoding="utf-8"
    )


def _active_name(base: Path) -> str:
    active = FamilyStore(base, create_unix_users=False).active()
    return str((active or {}).get("name") or "")


class _ServerCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name) / "sios_home"
        self.base.mkdir(parents=True)
        self.srv = BreathShellServer(base_dir=self.base, approval_verifier=StaticApprovalVerifier(approved=True))
        self.host, self.port = self.srv.start()

    def tearDown(self) -> None:
        self.srv.stop()
        self._td.cleanup()


class TestProfilesLiveHTTP(_ServerCase):
    def test_live_empty_then_seeded_profiles(self) -> None:
        st, live = _http_json(self.host, self.port, "GET", "/api/profiles/live")
        self.assertEqual(st, 200)
        self.assertEqual(live["count"], 0)
        self.assertEqual(live["profiles"], [])
        self.assertIsNone(live["active"])
        self.assertTrue(live["old_os_import"]["optional"])
        self.assertFalse(live["old_os_import"]["mandatory"])

        _seed_profiles(self.base)
        _set_active(self.base, "Alex")
        st, live = _http_json(self.host, self.port, "GET", "/api/profiles/live")
        self.assertEqual(st, 200)
        self.assertEqual(live["count"], 2)
        self.assertEqual(live["active_profile_id"], "alex")
        by_id = {p["profile_id"]: p for p in live["profiles"]}
        self.assertEqual(by_id["robin"]["role"], "kid")
        self.assertTrue(by_id["robin"]["restrictions"]["kid_safe"])
        self.assertFalse(by_id["robin"]["restrictions"]["can_switch_to_privileged"])
        self.assertFalse(by_id["alex"]["restrictions"]["restricted"])
        blob = json.dumps(live)
        self.assertNotIn("pin_hash", blob)
        self.assertNotIn("pin_salt", blob)

    def test_blind_switch_rejected_and_two_step_switch_succeeds(self) -> None:
        _seed_profiles(self.base)
        _set_active(self.base, "Alex")
        for body in (
            {"profile_id": "robin", "confirmed": True},
            {"profile_id": "robin"},
            {"profile_id": "robin", "confirmed": True, "approval_token": "forged-token"},
        ):
            st, denied = _http_json(self.host, self.port, "POST", "/api/profiles/switch", body)
            self.assertEqual(st, 403, (body, denied))
            self.assertFalse(denied["ok"])
        self.assertEqual(_active_name(self.base), "Alex")

        wrong = _two_step_token(self.host, self.port, "resume_restore", "robin")
        st, denied = _http_json(
            self.host, self.port, "POST", "/api/profiles/switch",
            {"profile_id": "robin", "confirmed": True, "approval_token": wrong},
        )
        self.assertEqual(st, 403, denied)
        self.assertEqual(_active_name(self.base), "Alex")

        tok = _two_step_token(self.host, self.port, "profile_switch", "robin")
        st, no_confirm = _http_json(
            self.host, self.port, "POST", "/api/profiles/switch",
            {"profile_id": "robin", "approval_token": tok},
        )
        self.assertEqual(st, 403, no_confirm)

        tok = _two_step_token(self.host, self.port, "profile_switch", "robin")
        st, ok = _http_json(
            self.host, self.port, "POST", "/api/profiles/switch",
            {"profile_id": "robin", "pin": "2345", "confirmed": True, "approval_token": tok},
        )
        self.assertEqual(st, 200, ok)
        self.assertEqual(ok["active_profile_id"], "robin")
        self.assertEqual(_active_name(self.base), "Robin")

        st, replay = _http_json(
            self.host, self.port, "POST", "/api/profiles/switch",
            {"profile_id": "robin", "confirmed": True, "approval_token": tok},
        )
        self.assertEqual(st, 403, replay)

    def test_invalid_and_unknown_profile_ids_rejected(self) -> None:
        _seed_profiles(self.base)
        _set_active(self.base, "Alex")
        tok = _two_step_token(self.host, self.port, "profile_switch", "nobody")
        st, res = _http_json(
            self.host, self.port, "POST", "/api/profiles/switch",
            {"profile_id": "nobody", "confirmed": True, "approval_token": tok},
        )
        self.assertEqual(st, 404, res)
        tok = _two_step_token(self.host, self.port, "profile_switch", "../etc")
        st, res = _http_json(
            self.host, self.port, "POST", "/api/profiles/switch",
            {"profile_id": "../etc", "confirmed": True, "approval_token": tok},
        )
        self.assertEqual(st, 400, res)
        st, res = _http_json(
            self.host, self.port, "POST", "/api/profiles/switch",
            {"confirmed": True, "approval_token": _two_step_token(self.host, self.port, "profile_switch", "x")},
        )
        self.assertEqual(st, 400, res)
        self.assertEqual(_active_name(self.base), "Alex")

    def test_kid_profile_cannot_escalate_to_owner(self) -> None:
        _seed_profiles(self.base)
        _set_active(self.base, "Robin")
        tok = _two_step_token(self.host, self.port, "profile_switch", "alex")
        st, res = _http_json(
            self.host, self.port, "POST", "/api/profiles/switch",
            {"profile_id": "alex", "confirmed": True, "approval_token": tok},
        )
        self.assertEqual(st, 403, res)
        self.assertEqual(res["error"], "privilege_escalation_blocked")
        self.assertEqual(_active_name(self.base), "Robin")


class TestAccessibilityLiveHTTP(_ServerCase):
    def test_defaults_persist_and_validation(self) -> None:
        st, live = _http_json(self.host, self.port, "GET", "/api/accessibility/live")
        self.assertEqual(st, 200)
        self.assertEqual(
            live["settings"],
            {"reduced_motion": False, "high_contrast": False, "text_scale": 1.0, "spoken_replies": False},
        )
        self.assertTrue(live["is_default"])

        st, saved = _http_json(
            self.host, self.port, "POST", "/api/accessibility/settings",
            {"high_contrast": True, "reduced_motion": True, "text_scale": 1.25, "spoken_replies": True},
        )
        self.assertEqual(st, 200, saved)
        self.assertEqual(saved["settings"]["text_scale"], 1.25)
        on_disk = json.loads((self.base / "accessibility.json").read_text(encoding="utf-8"))
        self.assertTrue(on_disk["high_contrast"])
        self.assertEqual(on_disk["text_scale"], 1.25)

        st, live = _http_json(self.host, self.port, "GET", "/api/accessibility/live")
        self.assertTrue(live["settings"]["reduced_motion"])
        self.assertTrue(live["settings"]["spoken_replies"])
        self.assertFalse(live["is_default"])

        for bad in (
            {"text_scale": 1.5},
            {"text_scale": 0.5},
            {"text_scale": "1.2"},
            {"text_scale": True},
            {"high_contrast": "yes"},
            {"reduced_motion": 1},
            {},
        ):
            st, res = _http_json(self.host, self.port, "POST", "/api/accessibility/settings", bad)
            self.assertEqual(st, 400, (bad, res))
        st, live = _http_json(self.host, self.port, "GET", "/api/accessibility/live")
        self.assertEqual(live["settings"]["text_scale"], 1.25)

        st, saved = _http_json(
            self.host, self.port, "POST", "/api/accessibility/settings",
            {"high_contrast": False, "reduced_motion": False, "text_scale": 1.0, "spoken_replies": False},
        )
        self.assertEqual(st, 200, saved)
        self.assertTrue(saved["is_default"])


class TestProfilesChatRouter(unittest.TestCase):
    def test_profiles_and_accessibility_phrases_are_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            _seed_profiles(base)
            _set_active(base, "Alex")
            for phrase in ("accessibility settings", "show profiles", "high contrast", "reduced motion"):
                res = route_chat_message(phrase, base_dir=base)
                self.assertTrue(res.handled, phrase)
                self.assertEqual(res.suggested_tab, "profiles", phrase)
                self.assertIn("Alex", res.reply, phrase)
                self.assertIn("high contrast", res.reply, phrase)
                self.assertFalse(res.data["mutated"], phrase)
            res = route_chat_message("switch profile to Robin", base_dir=base)
            self.assertTrue(res.handled)
            self.assertEqual(res.suggested_tab, "profiles")
            self.assertEqual(_active_name(base), "Alex")


_READY_JS = """
new Promise((resolve) => {
  const start = Date.now();
  const tick = () => {
    if (document.readyState === "complete" && document.getElementById("chat-input") && window.__siosControlCenter) { resolve(true); return; }
    if (Date.now() - start > 15000) { resolve(false); return; }
    setTimeout(tick, 50);
  };
  tick();
})
"""

_ROOT_STATE_JS = """
(() => {
  const r = document.documentElement;
  const d = document.getElementById("control-center-drawer");
  return {
    reduced: r.getAttribute("data-reduced-motion"),
    contrast: r.getAttribute("data-high-contrast"),
    scaled: r.getAttribute("data-text-scaled"),
    fontScale: r.style.getPropertyValue("--sios-font-scale"),
    drawerHidden: Boolean(d && d.hidden),
    bodyBg: getComputedStyle(document.body).backgroundImage,
    overflow: document.documentElement.scrollWidth - window.innerWidth,
  };
})()
"""


def _open_profiles_js() -> str:
    return """
new Promise((resolve) => {
  window.__siosControlCenter.openTab("profiles");
  const start = Date.now();
  const tick = () => {
    const panel = document.querySelector('.cc-panel[data-cc-panel="profiles"]');
    const list = document.getElementById("cc-profiles-list");
    const txt = (list && list.textContent) || "";
    const ready = panel && !panel.hidden && list && !/Open to load/.test(txt) && txt.trim().length > 0;
    if (ready || Date.now() - start > 20000) {
      const tab = document.querySelector('.cc-tab[data-cc-tab="profiles"]');
      resolve({
        visible: Boolean(panel && !panel.hidden),
        tabActive: Boolean(tab && tab.classList.contains("active")),
        text: ((panel && panel.textContent) || "").trim().slice(0, 400),
        rows: document.querySelectorAll("#cc-profiles-list [data-profile-id]").length,
        overflow: document.documentElement.scrollWidth - window.innerWidth,
      });
      return;
    }
    setTimeout(tick, 80);
  };
  tick();
})
"""


def _toggle_js(elem_id: str, attr: str) -> str:
    return f"""
new Promise((resolve) => {{
  const box = document.getElementById({json.dumps(elem_id)});
  box.click();
  const start = Date.now();
  const tick = () => {{
    const v = document.documentElement.getAttribute({json.dumps(attr)});
    if (v === "true" || Date.now() - start > 15000) {{
      resolve({{ attr: v, checked: box.checked, overflow: document.documentElement.scrollWidth - window.innerWidth }});
      return;
    }}
    setTimeout(tick, 80);
  }};
  tick();
}})
"""


class TestProfilesAccessibilityHeadlessChrome(unittest.TestCase):
    def test_profiles_tab_and_live_accessibility_across_viewports(self) -> None:
        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "home"
            base.mkdir()
            _seed_profiles(base)
            _set_active(base, "Alex")
            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, Path(td) / "chrome_profile")
            checked = 0
            try:
                for label, width, height in VIEWPORTS:
                    # Reset to defaults between viewports.
                    _http_json(
                        host, port, "POST", "/api/accessibility/settings",
                        {"high_contrast": False, "reduced_motion": False, "text_scale": 1.0},
                    )
                    cdp.console_errors.clear()
                    cdp.page_errors.clear()
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": width < 600},
                    )
                    cdp.call("Page.navigate", {"url": srv.launch_url()})
                    self.assertTrue(cdp.eval_js(_READY_JS), f"{label}: shell did not load")
                    time.sleep(0.6)
                    initial = cdp.eval_js(_ROOT_STATE_JS)
                    self.assertIsNone(initial["reduced"], f"{label}: {initial}")
                    self.assertIsNone(initial["contrast"], f"{label}: {initial}")
                    self.assertIsNone(initial["scaled"], f"{label}: {initial}")
                    self.assertEqual(initial["fontScale"], "", f"{label}: {initial}")
                    self.assertTrue(initial["drawerHidden"], f"{label}: drawer should be closed on load")
                    self.assertLessEqual(initial["overflow"], 1, f"{label}: overflow on load")

                    opened = cdp.eval_js(_open_profiles_js())
                    self.assertTrue(opened["visible"], f"{label}: {opened}")
                    self.assertTrue(opened["tabActive"], f"{label}: {opened}")
                    self.assertEqual(opened["rows"], 2, f"{label}: {opened}")
                    self.assertIn("Alex", opened["text"], f"{label}: {opened}")
                    self.assertIn("Robin", opened["text"], f"{label}: {opened}")
                    self.assertLessEqual(opened["overflow"], 1, f"{label}: overflow in profiles tab")

                    hc = cdp.eval_js(_toggle_js("cc-a11y-high-contrast", "data-high-contrast"))
                    self.assertEqual(hc["attr"], "true", f"{label}: {hc}")
                    self.assertTrue(hc["checked"], f"{label}: {hc}")
                    rm = cdp.eval_js(_toggle_js("cc-a11y-reduced-motion", "data-reduced-motion"))
                    self.assertEqual(rm["attr"], "true", f"{label}: {rm}")
                    self.assertLessEqual(rm["overflow"], 1, f"{label}: overflow after toggles")
                    contrasted = cdp.eval_js(_ROOT_STATE_JS)
                    self.assertNotEqual(contrasted["bodyBg"], initial["bodyBg"], f"{label}: high contrast not applied")

                    st, live = _http_json(host, port, "GET", "/api/accessibility/live")
                    self.assertEqual(st, 200)
                    self.assertTrue(live["settings"]["high_contrast"])
                    self.assertTrue(live["settings"]["reduced_motion"])

                    # Saved settings are re-applied on reload.
                    cdp.call("Page.navigate", {"url": srv.launch_url()})
                    self.assertTrue(cdp.eval_js(_READY_JS), f"{label}: reload failed")
                    time.sleep(0.6)
                    reloaded = cdp.eval_js(_ROOT_STATE_JS)
                    self.assertEqual(reloaded["contrast"], "true", f"{label}: {reloaded}")
                    self.assertEqual(reloaded["reduced"], "true", f"{label}: {reloaded}")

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
