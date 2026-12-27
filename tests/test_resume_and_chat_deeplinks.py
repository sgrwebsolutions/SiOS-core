"""Live HTTP, chat router, and Headless Chrome tests for chat deep-link pills and
Pick Up Where I Left Off session continuity in Breath Evolved (ADR 0090)."""

from __future__ import annotations

import hashlib
import http.client
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from sios.core.chat_router import route_chat_message
from sios.resume.models import DocumentEntry, TerminalEntry, WindowEntry
from sios.resume.store import SessionStore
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


def _digest(root: Path) -> str:
    h = hashlib.sha256()
    if root.is_dir():
        for p in sorted(root.rglob("*")):
            if p.is_file():
                h.update(str(p.relative_to(root)).encode())
                h.update(p.read_bytes())
    return h.hexdigest()


def _seed_session(base: Path) -> str:
    store = SessionStore(base / "resume")
    snap = store.record_snapshot(
        windows=[
            WindowEntry(app_id="editor", title="ProjectAlpha notes - editor"),
            WindowEntry(app_id="firefox", title="Private Browsing - secrets"),
        ],
        documents=[
            DocumentEntry(path="/home/alex/Documents/ProjectAlpha-plan.md", app="editor"),
            DocumentEntry(path="/home/alex/.ssh/id_ed25519", app="editor"),
        ],
        terminals=[
            TerminalEntry(cwd="/home/alex/Projects/ProjectAlpha"),
            TerminalEntry(cwd="/home/alex/.gnupg"),
        ],
    )
    assert snap is not None
    return snap.session_id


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


class TestResumeLiveHTTP(_ServerCase):
    def test_live_empty_then_capture_and_secret_exclusion(self) -> None:
        st, live = _http_json(self.host, self.port, "GET", "/api/resume/live")
        self.assertEqual(st, 200)
        self.assertEqual(live["count"], 0)
        self.assertIsNone(live["latest"])
        self.assertEqual(live["sessions"], [])

        st, cap = _http_json(self.host, self.port, "POST", "/api/resume/capture", {})
        self.assertEqual(st, 200, cap)
        self.assertTrue(cap["recorded"])
        self.assertTrue(str(cap["snapshot_id"]).startswith("ses-"))

        sid = _seed_session(self.base)
        st, live = _http_json(self.host, self.port, "GET", "/api/resume/live")
        self.assertEqual(st, 200)
        self.assertEqual(live["count"], 2)
        latest = live["latest"]
        self.assertEqual(latest["snapshot_id"], sid)
        blob = json.dumps(live)
        self.assertNotIn(".ssh", blob)
        self.assertNotIn(".gnupg", blob)
        self.assertNotIn("Private Browsing", blob)
        self.assertIn("ProjectAlpha-plan.md", blob)
        self.assertGreaterEqual(latest["secret_or_private_items_excluded"], 2)
        self.assertIn("active_mode", live)

    def test_blind_restore_denied_and_two_step_restore_succeeds(self) -> None:
        sid = _seed_session(self.base)
        for body in (
            {"snapshot_id": sid, "confirmed": True},
            {"snapshot_id": sid},
            {"snapshot_id": sid, "confirmed": True, "approval_token": "forged-token"},
        ):
            st, denied = _http_json(self.host, self.port, "POST", "/api/resume/restore", body)
            self.assertEqual(st, 403, (body, denied))
            self.assertFalse(denied["ok"])
        self.assertFalse((self.base / "resume" / "last_restored.json").exists())

        wrong = _two_step_token(self.host, self.port, "rewind_restore", sid)
        st, denied = _http_json(
            self.host, self.port, "POST", "/api/resume/restore",
            {"snapshot_id": sid, "confirmed": True, "approval_token": wrong},
        )
        self.assertEqual(st, 403, denied)

        tok = _two_step_token(self.host, self.port, "resume_restore", sid)
        st, ok = _http_json(
            self.host, self.port, "POST", "/api/resume/restore",
            {"snapshot_id": sid, "confirmed": True, "approval_token": tok},
        )
        self.assertEqual(st, 200, ok)
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["snapshot_id"], sid)
        self.assertEqual(ok["apps_launched"], [])
        self.assertNotIn(".ssh", json.dumps(ok))
        self.assertTrue((self.base / "resume" / "last_restored.json").is_file())

        # Single-use token: replay is rejected.
        st, replay = _http_json(
            self.host, self.port, "POST", "/api/resume/restore",
            {"snapshot_id": sid, "confirmed": True, "approval_token": tok},
        )
        self.assertEqual(st, 403, replay)

        st, live = _http_json(self.host, self.port, "GET", "/api/resume/live")
        self.assertEqual(live["last_restored"]["snapshot_id"], sid)

    def test_confirmed_restore_unknown_snapshot_is_404(self) -> None:
        tok = _two_step_token(self.host, self.port, "resume_restore", "ses-deadbeef")
        st, res = _http_json(
            self.host, self.port, "POST", "/api/resume/restore",
            {"snapshot_id": "ses-deadbeef", "confirmed": True, "approval_token": tok},
        )
        self.assertEqual(st, 404, res)


class TestResumeChatRouter(unittest.TestCase):
    def test_resume_phrases_are_read_only_and_suggest_rewind(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            empty = route_chat_message("pick up where I left off", base_dir=base)
            self.assertTrue(empty.handled)
            self.assertEqual(empty.suggested_tab, "rewind")
            self.assertIn("no saved sessions", empty.reply)

            sid = _seed_session(base)
            before = _digest(base)
            for phrase in ("pick up where I left off", "what was I working on?", "resume my last session"):
                res = route_chat_message(phrase, base_dir=base)
                self.assertTrue(res.handled, phrase)
                self.assertEqual(res.intent, "resume_status", phrase)
                self.assertEqual(res.suggested_tab, "rewind", phrase)
                self.assertIn(sid, res.reply, phrase)
                self.assertIn("Nothing was restored", res.reply, phrase)
                self.assertFalse(res.data["mutated"])
            self.assertEqual(before, _digest(base))
            self.assertFalse((base / "resume" / "last_restored.json").exists())

    def test_resume_chat_over_http(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "home"
            base.mkdir()
            sid = _seed_session(base)
            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                st, res = _http_json(host, port, "POST", "/api/chat", {"text": "what was I working on", "lang": "en"})
                self.assertEqual(st, 200)
                self.assertEqual(res["suggested_tab"], "rewind")
                self.assertIn(sid, res["reply"])
                st, game = _http_json(host, port, "POST", "/api/chat", {"text": "can I run Cyberpunk 2077", "lang": "en"})
                self.assertEqual(game["suggested_tab"], "games")
            finally:
                srv.stop()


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


def _ask_js(query: str) -> str:
    return (
        "(() => { const i = document.getElementById('chat-input'); i.focus(); i.value = "
        + json.dumps(query)
        + "; document.getElementById('reply-banner').replaceChildren();"
        + " document.getElementById('chat-form').requestSubmit(); return true; })()"
    )


_WAIT_PILL_JS = """
new Promise((resolve) => {
  const start = Date.now();
  const tick = () => {
    const banner = document.getElementById("reply-banner");
    const pill = banner ? banner.querySelector(".chat-deeplink-pill") : null;
    const text = (banner?.textContent || "").trim();
    if ((pill && text.includes("ProtonDB tier")) || Date.now() - start > 20000) {
      const drawer = document.getElementById("control-center-drawer");
      resolve({
        pillText: pill ? pill.textContent.trim() : "",
        tab: pill ? pill.getAttribute("data-deeplink-tab") : "",
        text,
        drawerClosed: Boolean(drawer && drawer.hidden),
        overflow: document.documentElement.scrollWidth - window.innerWidth,
      });
      return;
    }
    setTimeout(tick, 80);
  };
  tick();
})
"""

_CLICK_PILL_JS = """
new Promise((resolve) => {
  const pill = document.querySelector("#reply-banner .chat-deeplink-pill");
  if (pill) pill.click();
  const start = Date.now();
  const tick = () => {
    const drawer = document.getElementById("control-center-drawer");
    const panel = document.querySelector('.cc-panel[data-cc-panel="games-devices"]');
    const tab = document.querySelector('.cc-tab[data-cc-tab="games-devices"]');
    const loaded = panel && !panel.hidden && !/Open to load|loading/i.test(panel.textContent || "") && (panel.textContent || "").trim().length > 40;
    if ((drawer && !drawer.hidden && loaded) || Date.now() - start > 20000) {
      resolve({
        drawerOpen: Boolean(drawer && !drawer.hidden && drawer.classList.contains("open")),
        panelVisible: Boolean(panel && !panel.hidden),
        tabActive: Boolean(tab && tab.classList.contains("active")),
        panelText: (panel?.textContent || "").trim().slice(0, 200),
        overflow: document.documentElement.scrollWidth - window.innerWidth,
      });
      return;
    }
    setTimeout(tick, 80);
  };
  tick();
})
"""

class TestDeepLinkAndResumeHeadlessChrome(unittest.TestCase):
    def test_games_deeplink_pill_and_resume_card_across_viewports(self) -> None:
        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "home"
            base.mkdir()
            sid = _seed_session(base)
            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, Path(td) / "chrome_profile")
            checked = 0
            try:
                for label, width, height in VIEWPORTS:
                    cdp.console_errors.clear()
                    cdp.page_errors.clear()
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": width < 600},
                    )
                    cdp.call("Page.navigate", {"url": srv.launch_url()})
                    self.assertTrue(cdp.eval_js(_READY_JS), f"{label}: shell did not load")
                    time.sleep(0.3)
                    initial = cdp.eval_js(
                        """(() => { const d = document.getElementById("control-center-drawer");
                          return { hidden: Boolean(d && d.hidden), pills: document.querySelectorAll(".chat-deeplink-pill").length }; })()"""
                    )
                    self.assertTrue(initial["hidden"], f"{label}: drawer should be closed on load")
                    self.assertEqual(initial["pills"], 0, f"{label}: no pills before any chat")

                    cdp.eval_js(_ask_js("can I run Cyberpunk 2077"))
                    pill = cdp.eval_js(_WAIT_PILL_JS)
                    self.assertEqual(pill["pillText"], "Open Games & Devices", f"{label}: {pill}")
                    self.assertEqual(pill["tab"], "games-devices")
                    self.assertTrue(pill["drawerClosed"], f"{label}: pill must not auto-open the drawer")
                    self.assertLessEqual(pill["overflow"], 1, f"{label}: overflow with pill")

                    opened = cdp.eval_js(_CLICK_PILL_JS)
                    self.assertTrue(opened["drawerOpen"], f"{label}: {opened}")
                    self.assertTrue(opened["panelVisible"], f"{label}: {opened}")
                    self.assertTrue(opened["tabActive"], f"{label}: {opened}")
                    self.assertLessEqual(opened["overflow"], 1, f"{label}: overflow in games tab")

                    # Resume card in Rewind & Focus: live saved session + two-step confirmed resume.
                    resume = cdp.eval_js(
                        """new Promise((resolve) => {
                          window.__siosControlCenter.openTab("rewind");
                          const start = Date.now();
                          const tick = () => {
                            const list = document.getElementById("cc-resume-list");
                            const txt = (list?.textContent || "");
                            if (txt.includes(%SID%) || Date.now() - start > 15000) {
                              const btn = document.getElementById("cc-resume-restore-btn");
                              resolve({ text: txt, restoreEnabled: Boolean(btn && !btn.disabled),
                                        capture: Boolean(document.getElementById("cc-resume-capture-btn")) });
                              return;
                            }
                            setTimeout(tick, 80);
                          };
                          tick();
                        })""".replace("%SID%", json.dumps(sid))
                    )
                    self.assertIn(sid, resume["text"], f"{label}: {resume}")
                    self.assertNotIn(".ssh", resume["text"])
                    self.assertTrue(resume["restoreEnabled"], f"{label}: resume button disabled")
                    self.assertTrue(resume["capture"])

                    confirmed = cdp.eval_js(
                        """new Promise((resolve) => {
                          document.getElementById("cc-resume-restore-btn").click();
                          const start = Date.now();
                          const waitModal = () => {
                            const modal = document.getElementById("cc-confirm-modal");
                            if (modal && !modal.hidden) {
                              const action = (document.getElementById("cc-confirm-action-badge")?.textContent || "").trim();
                              document.getElementById("cc-confirm-approve-btn").click();
                              const waitDone = () => {
                                const st = (document.getElementById("cc-resume-status")?.textContent || "").trim();
                                if (st.startsWith("Resumed session") || Date.now() - start > 15000) {
                                  resolve({ action, status: st, overflow: document.documentElement.scrollWidth - window.innerWidth });
                                  return;
                                }
                                setTimeout(waitDone, 60);
                              };
                              waitDone();
                            } else if (Date.now() - start > 15000) {
                              resolve({ action: "", status: "modal never opened" });
                            } else {
                              setTimeout(waitModal, 50);
                            }
                          };
                          waitModal();
                        })"""
                    )
                    self.assertEqual(confirmed["action"], "resume_restore", f"{label}: {confirmed}")
                    self.assertTrue(confirmed["status"].startswith("Resumed session"), f"{label}: {confirmed}")
                    self.assertLessEqual(confirmed["overflow"], 1, f"{label}: overflow after resume")

                    # Chat resume summary offers the Rewind & Focus pill and never restores.
                    cdp.eval_js("window.__siosControlCenter.close()")
                    cdp.eval_js(_ask_js("pick up where I left off"))
                    rp = cdp.eval_js(
                        """new Promise((resolve) => {
                          const start = Date.now();
                          const tick = () => {
                            const banner = document.getElementById("reply-banner");
                            const pill = banner ? banner.querySelector(".chat-deeplink-pill") : null;
                            const text = (banner?.textContent || "").trim();
                            if ((text.includes("Pick up where you left off") ) || Date.now() - start > 15000) {
                              resolve({ text, pillText: pill ? pill.textContent.trim() : "" });
                              return;
                            }
                            setTimeout(tick, 80);
                          };
                          tick();
                        })"""
                    )
                    self.assertIn(sid, rp["text"], f"{label}: {rp}")
                    self.assertEqual(rp["pillText"], "Open Rewind & Focus", f"{label}: {rp}")

                    self.assertEqual(cdp.console_errors, [], f"{label}: console errors")
                    self.assertEqual(cdp.page_errors, [], f"{label}: page errors")
                    checked += 1
            finally:
                cdp.close()
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    proc.kill()
                srv.stop()
            self.assertEqual(checked, 3)


if __name__ == "__main__":
    unittest.main()
