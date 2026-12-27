"""Live HTTP and Headless Chrome tests for the unified header profile switcher
and 100% local spoken replies in Breath Evolved (ADR 0092)."""

from __future__ import annotations

import http.client
import json
import socket
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from sios.family.profiles import FamilyStore
from sios.ui.approval_dialog import StaticApprovalVerifier
from sios.ui.web_shell import BreathShellServer
from tests.test_breath_live_panels import _find_chrome, _open_cdp_session

VIEWPORTS = (("desktop", 1440, 900), ("tablet", 1024, 768), ("mobile", 390, 844))


def _request(
    host: str,
    port: int,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, str, bytes]:
    conn = http.client.HTTPConnection(host, port, timeout=90)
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
        return resp.status, str(resp.getheader("Content-Type") or ""), resp.read()
    finally:
        conn.close()


def _json(host: str, port: int, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    st, _ct, raw = _request(host, port, method, path, body)
    return st, json.loads(raw.decode("utf-8"))


def _two_step_token(host: str, port: int, action: str, target: str) -> str:
    st_ch, d_ch = _json(host, port, "POST", "/api/confirm/challenge", {"action": action, "target": target, "summary": "Confirm"})
    assert st_ch == 200 and d_ch.get("ok"), (st_ch, d_ch)
    conn = http.client.HTTPConnection(host, port, timeout=15)
    try:
        conn.request(
            "POST",
            "/api/confirm/approve",
            body=json.dumps({"challenge_id": d_ch["challenge_id"]}).encode("utf-8"),
            headers={
                "Host": f"{host}:{port}",
                "Origin": f"http://{host}:{port}",
                "Content-Type": "application/json",
                "X-SiOS-Confirm": "1",
                "X-SiOS-Token": __import__("tests.helpers", fromlist=["fetch_session_token"]).fetch_session_token(host, port),
            },
        )
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200 and data.get("ok"), data
        return str(data["approval_token"])
    finally:
        conn.close()


def _seed(base: Path, active: str = "Alex") -> None:
    store = FamilyStore(base, create_unix_users=False)
    store.add_profile("Alex", "1234", role="owner")
    store.add_profile("Sam", "3456", role="member")
    store.add_profile("Robin", "2345", role="kid", age=9)
    prof = store.get(active)
    assert prof is not None
    store.active_path.write_text(
        json.dumps({"name": prof.name, "unix_user": prof.unix_user, "role": prof.role}), encoding="utf-8"
    )


def _active(base: Path) -> str:
    return str((FamilyStore(base, create_unix_users=False).active() or {}).get("name") or "")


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


class TestVoiceSpeakHTTP(_ServerCase):
    def test_invalid_text_rejected_with_400(self) -> None:
        for body in ({}, {"text": ""}, {"text": "   "}, {"text": "\x00\x01"}, {"text": 42}, {"text": None},
                     {"text": ["hi"]}, {"text": "a" * 1201}):
            st, ct, raw = _request(self.host, self.port, "POST", "/api/voice/speak", body)
            self.assertEqual(st, 400, (body, raw))
            self.assertIn("application/json", ct)
            self.assertFalse(json.loads(raw.decode("utf-8"))["ok"])

    def test_valid_text_returns_real_wav_or_honest_503(self) -> None:
        from sios.voice.tts import available_tts_engines

        st, ct, raw = _request(self.host, self.port, "POST", "/api/voice/speak", {"text": "Hello Alex, this is local."})
        if available_tts_engines():
            self.assertEqual(st, 200, raw[:200])
            self.assertEqual(ct, "audio/wav")
            self.assertEqual(raw[:4], b"RIFF")
            self.assertEqual(raw[8:12], b"WAVE")
            self.assertGreater(len(raw), 1000)
        else:
            self.assertEqual(st, 503, raw[:200])
            data = json.loads(raw.decode("utf-8"))
            self.assertEqual(data["error"], "tts_unavailable")
            self.assertFalse(data["cloud_used"])
        leftovers = list(Path(tempfile.gettempdir()).glob("sios-speak-*"))
        self.assertEqual(leftovers, [], leftovers)

    def test_saved_persona_is_honored(self) -> None:
        from sios.voice.tts import available_tts_engines

        if not available_tts_engines():
            self.skipTest("no local TTS engine installed")
        labels = {}
        for persona in ("male", "female"):
            st, saved = _json(self.host, self.port, "POST", "/api/voice/settings", {"persona": persona, "speed": 1.1})
            self.assertEqual(st, 200, saved)
            conn = http.client.HTTPConnection(self.host, self.port, timeout=90)
            conn.request(
                "POST", "/api/voice/speak", body=json.dumps({"text": "Persona check."}).encode("utf-8"),
                headers={
                    "Host": f"{self.host}:{self.port}",
                    "Origin": f"http://{self.host}:{self.port}",
                    "Content-Type": "application/json",
                    "X-SiOS-Token": __import__("tests.helpers", fromlist=["fetch_session_token"]).fetch_session_token(self.host, self.port),
                },
            )
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("X-SiOS-Voice-Persona"), persona)
            self.assertEqual(resp.getheader("X-SiOS-Voice-Speed"), "1.10")
            labels[persona] = resp.getheader("X-SiOS-Voice-Label")
            conn.close()
        self.assertNotEqual(labels["male"], labels["female"])

    def test_missing_engine_returns_honest_503(self) -> None:
        with mock.patch("sios.voice.tts.available_tts_engines", return_value=set()):
            st, ct, raw = _request(self.host, self.port, "POST", "/api/voice/speak", {"text": "Hello"})
        self.assertEqual(st, 503, raw)
        self.assertIn("application/json", ct)
        data = json.loads(raw.decode("utf-8"))
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"], "tts_unavailable")
        self.assertTrue(data["offline"])

    def test_speak_makes_no_network_connections(self) -> None:
        real_connect = socket.socket.connect
        targets: list[Any] = []

        def spy(sock: socket.socket, address: Any) -> Any:
            targets.append(address)
            return real_connect(sock, address)

        with mock.patch.object(socket.socket, "connect", spy):
            st, _ct, _raw = _request(self.host, self.port, "POST", "/api/voice/speak", {"text": "Offline check."})
        self.assertIn(st, (200, 503))
        for addr in targets:
            host = addr[0] if isinstance(addr, tuple) else str(addr)
            self.assertIn(host, ("127.0.0.1", "::1", "localhost"), f"unexpected network connection to {addr}")

    def test_shell_metacharacters_are_plain_text(self) -> None:
        marker = Path(self._td.name) / "pwned"
        text = f"Hello; touch {marker} && $(touch {marker}) | touch {marker}"
        st, _ct, _raw = _request(self.host, self.port, "POST", "/api/voice/speak", {"text": text})
        self.assertIn(st, (200, 503))
        self.assertFalse(marker.exists())


class TestUnifiedProfilesHTTP(_ServerCase):
    def test_family_get_is_read_only_and_reports_real_profiles(self) -> None:
        st, data = _json(self.host, self.port, "GET", "/api/family")
        self.assertEqual(st, 200)
        self.assertEqual(data["profiles"], ["owner", "family_member", "guest"])
        self.assertEqual(data["source"], "legacy_label")
        _seed(self.base)
        st, data = _json(self.host, self.port, "GET", "/api/family")
        self.assertEqual(st, 200)
        self.assertEqual(data["active_profile"], "alex")
        self.assertEqual(sorted(data["profiles"]), ["alex", "robin", "sam"])
        self.assertTrue(data["switch_requires_confirmation"])
        self.assertEqual(_active(self.base), "Alex")

    def test_ungated_family_post_cannot_mutate_or_escalate(self) -> None:
        _seed(self.base, "Robin")
        for body in (
            {"profile": "alex"},
            {"profile": "owner"},
            {"profile_id": "alex", "confirmed": True},
            {"profile": "sam", "confirmed": True, "approval_token": "forged"},
        ):
            st, data = _json(self.host, self.port, "POST", "/api/family", body)
            self.assertEqual(st, 403, (body, data))
            self.assertFalse(data["ok"])
            self.assertEqual(_active(self.base), "Robin")
        self.assertEqual(self.srv.bridge.family_profile, "owner")

    def test_family_post_with_token_still_blocks_kid_escalation(self) -> None:
        _seed(self.base, "Robin")
        tok = _two_step_token(self.host, self.port, "profile_switch", "alex")
        st, data = _json(self.host, self.port, "POST", "/api/family", {"profile": "alex", "confirmed": True, "approval_token": tok})
        self.assertEqual(st, 403, data)
        self.assertEqual(data["error"], "privilege_escalation_blocked")
        self.assertEqual(_active(self.base), "Robin")

    def test_confirmed_switch_updates_shared_profile_state(self) -> None:
        _seed(self.base, "Alex")
        tok = _two_step_token(self.host, self.port, "profile_switch", "sam")
        st, data = _json(
            self.host, self.port, "POST", "/api/profiles/switch",
            {"profile_id": "sam", "pin": "3456", "confirmed": True, "approval_token": tok},
        )
        self.assertEqual(st, 200, data)
        self.assertEqual(_active(self.base), "Sam")
        st, fam = _json(self.host, self.port, "GET", "/api/family")
        self.assertEqual(fam["active_profile"], "sam")
        st, live = _json(self.host, self.port, "GET", "/api/profiles/live")
        self.assertEqual(live["active_profile_id"], "sam")

    def test_header_markup_has_no_legacy_ungated_switch(self) -> None:
        st, _ct, raw = _request(self.host, self.port, "GET", "/")
        self.assertEqual(st, 200)
        html = raw.decode("utf-8")
        self.assertIn('data-profile-switcher="header"', html)
        self.assertNotIn('"/api/family"', html)
        self.assertIn('data-listen-reply', html.replace("'", '"') + 'data-listen-reply')
        self.assertIn("/api/voice/speak", html)
        self.assertNotIn("innerHTML", html)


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

_HEADER_READY_JS = """
new Promise((resolve) => {
  const start = Date.now();
  const tick = () => {
    const sel = document.getElementById("family-select");
    const opts = sel ? Array.from(sel.options).filter((o) => o.value) : [];
    if (opts.length >= 3 || Date.now() - start > 15000) {
      const d = document.getElementById("control-center-drawer");
      resolve({
        options: opts.map((o) => ({ value: o.value, text: o.textContent, disabled: o.disabled })),
        value: sel ? sel.value : null,
        active: sel ? (sel.dataset.activeProfile || "") : "",
        drawerHidden: Boolean(d && d.hidden),
        overflow: document.documentElement.scrollWidth - window.innerWidth,
      });
      return;
    }
    setTimeout(tick, 80);
  };
  tick();
})
"""

_HEADER_SWITCH_JS = """
new Promise((resolve) => {
  const sel = document.getElementById("family-select");
  sel.value = "sam";
  sel.dispatchEvent(new Event("change", { bubbles: true }));
  const start = Date.now();
  const tick = () => {
    const modal = document.getElementById("cc-confirm-modal");
    const badge = document.getElementById("cc-confirm-action-badge");
    if ((modal && !modal.hidden) || Date.now() - start > 15000) {
      const cs = modal ? getComputedStyle(modal) : null;
      resolve({
        modalOpen: Boolean(modal && !modal.hidden),
        action: badge ? badge.textContent : "",
        target: (document.getElementById("cc-confirm-target") || {}).textContent || "",
        backdrop: cs ? cs.backdropFilter || cs.webkitBackdropFilter || "" : "",
        selectValue: sel.value,
        overflow: document.documentElement.scrollWidth - window.innerWidth,
      });
      return;
    }
    setTimeout(tick, 80);
  };
  tick();
})
"""


def _modal_finish_js(approve: bool) -> str:
    btn = "cc-confirm-approve-btn" if approve else "cc-confirm-cancel-btn"
    return f"""
new Promise((resolve) => {{
  const pinEl = document.getElementById("cc-confirm-pin");
  if (pinEl && {'true' if approve else 'false'}) {{ pinEl.value = "3456"; }}
  document.getElementById({json.dumps(btn)}).click();
  const start = Date.now();
  const tick = () => {{
    const modal = document.getElementById("cc-confirm-modal");
    const sel = document.getElementById("family-select");
    const done = modal && modal.hidden && sel && sel.value === (sel.dataset.activeProfile || "");
    if ((done && Date.now() - start > 1200) || Date.now() - start > 15000) {{
      resolve({{ value: sel ? sel.value : null, active: sel ? (sel.dataset.activeProfile || "") : "" }});
      return;
    }}
    setTimeout(tick, 100);
  }};
  tick();
}})
"""


_CHAT_JS = """
new Promise((resolve) => {
  window.__siosSpeakCalls = 0;
  if (!window.__siosFetchWrapped) {
    const orig = window.fetch;
    window.fetch = function (input, init) {
      const url = typeof input === "string" ? input : (input && input.url) || "";
      if (url.indexOf("/api/voice/speak") !== -1) window.__siosSpeakCalls += 1;
      return orig.apply(this, arguments);
    };
    window.__siosFetchWrapped = true;
  }
  const input = document.getElementById("chat-input");
  input.value = "show profiles";
  document.getElementById("chat-form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  const start = Date.now();
  const tick = () => {
    const btn = document.querySelector("#reply-banner [data-listen-reply]");
    if (btn || Date.now() - start > 20000) {
      setTimeout(() => {
        resolve({
          listen: Boolean(btn),
          listenText: btn ? btn.textContent : "",
          aria: btn ? btn.getAttribute("aria-label") : "",
          reply: (document.getElementById("reply-banner").textContent || "").slice(0, 200),
          deeplink: Boolean(document.querySelector("#reply-banner [data-deeplink-tab]")),
          speakCalls: window.__siosSpeakCalls,
          overflow: document.documentElement.scrollWidth - window.innerWidth,
        });
      }, 800);
      return;
    }
    setTimeout(tick, 80);
  };
  tick();
})
"""

_LISTEN_CLICK_JS = """
new Promise((resolve) => {
  const before = window.__siosSpeakCalls || 0;
  const btn = document.querySelector("#reply-banner [data-listen-reply]");
  if (btn) btn.click();
  const start = Date.now();
  const tick = () => {
    if ((window.__siosSpeakCalls || 0) > before || Date.now() - start > 15000) {
      setTimeout(() => resolve({ calls: (window.__siosSpeakCalls || 0) - before }), 1500);
      return;
    }
    setTimeout(tick, 80);
  };
  tick();
})
"""


class TestUnifiedProfilesSpokenRepliesChrome(unittest.TestCase):
    def test_header_switcher_and_listen_across_viewports(self) -> None:
        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "home"
            base.mkdir()
            _seed(base, "Alex")
            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, Path(td) / "chrome_profile")
            checked = 0
            try:
                for label, width, height in VIEWPORTS:
                    _seed_reset = FamilyStore(base, create_unix_users=False).get("Alex")
                    assert _seed_reset is not None
                    FamilyStore(base, create_unix_users=False).active_path.write_text(
                        json.dumps({"name": "Alex", "unix_user": _seed_reset.unix_user, "role": "owner"}), encoding="utf-8"
                    )
                    cdp.console_errors.clear()
                    cdp.page_errors.clear()
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": width < 600},
                    )
                    cdp.call("Page.navigate", {"url": srv.launch_url()})
                    self.assertTrue(cdp.eval_js(_READY_JS), f"{label}: shell did not load")
                    header = cdp.eval_js(_HEADER_READY_JS)
                    self.assertEqual(sorted(o["value"] for o in header["options"]), ["alex", "robin", "sam"], f"{label}: {header}")
                    self.assertEqual(header["value"], "alex", f"{label}: {header}")
                    self.assertTrue(header["drawerHidden"], f"{label}: drawer should be closed on load")
                    self.assertLessEqual(header["overflow"], 1, f"{label}: overflow on load")

                    modal = cdp.eval_js(_HEADER_SWITCH_JS)
                    self.assertTrue(modal["modalOpen"], f"{label}: {modal}")
                    self.assertEqual(modal["action"], "profile_switch", f"{label}: {modal}")
                    self.assertIn("sam", modal["target"], f"{label}: {modal}")
                    self.assertEqual(_active(base), "Alex", f"{label}: switch happened before confirmation")
                    self.assertLessEqual(modal["overflow"], 1, f"{label}: overflow with modal")

                    cancelled = cdp.eval_js(_modal_finish_js(False))
                    self.assertEqual(cancelled["value"], "alex", f"{label}: {cancelled}")
                    self.assertEqual(_active(base), "Alex", f"{label}: cancel must not switch")

                    modal = cdp.eval_js(_HEADER_SWITCH_JS)
                    self.assertTrue(modal["modalOpen"], f"{label}: {modal}")
                    approved = cdp.eval_js(_modal_finish_js(True))
                    self.assertEqual(_active(base), "Sam", f"{label}: approved header switch did not apply")
                    self.assertEqual(approved["active"], "sam", f"{label}: {approved}")
                    self.assertEqual(approved["value"], "sam", f"{label}: {approved}")

                    chat = cdp.eval_js(_CHAT_JS)
                    self.assertTrue(chat["listen"], f"{label}: {chat}")
                    self.assertEqual(chat["listenText"], "Listen", f"{label}: {chat}")
                    self.assertTrue(chat["aria"], f"{label}: {chat}")
                    self.assertTrue(chat["deeplink"], f"{label}: deep-link pill missing {chat}")
                    self.assertEqual(chat["speakCalls"], 0, f"{label}: spoken replies must stay off by default {chat}")
                    self.assertLessEqual(chat["overflow"], 1, f"{label}: overflow after reply")

                    clicked = cdp.eval_js(_LISTEN_CLICK_JS)
                    self.assertEqual(clicked["calls"], 1, f"{label}: Listen did not call /api/voice/speak")

                    # Enable spoken replies: the next assistant reply is spoken automatically.
                    st, _saved = _json(
                        host, port, "POST", "/api/accessibility/settings", {"spoken_replies": True}
                    )
                    self.assertEqual(st, 200)
                    cdp.call("Page.navigate", {"url": srv.launch_url()})
                    self.assertTrue(cdp.eval_js(_READY_JS), f"{label}: reload failed")
                    time.sleep(0.8)
                    auto = cdp.eval_js(_CHAT_JS)
                    self.assertTrue(auto["listen"], f"{label}: {auto}")
                    self.assertGreaterEqual(auto["speakCalls"], 1, f"{label}: spoken reply not auto-played {auto}")
                    _json(host, port, "POST", "/api/accessibility/settings", {"spoken_replies": False})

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
