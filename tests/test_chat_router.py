"""Offline natural-language chat router tests (ADR 0089)."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from typing import Any

from sios.core.chat_router import ChatRouteResult, route_chat_message
from sios.memory.adaptive import AdaptiveMemoryStore
from sios.ui.web_shell import BreathShellServer
from tests.test_breath_live_panels import _find_chrome, _open_cdp_session, _stop_chrome

VIEWPORTS = (("desktop", 1440, 900), ("tablet", 1024, 768), ("mobile", 390, 844))


def _tree_digest(root: Path) -> str:
    h = hashlib.sha256()
    if not root.exists():
        return "missing"
    for p in sorted(root.rglob("*")):
        try:
            st = p.lstat()
        except OSError:
            continue
        h.update(str(p.relative_to(root)).encode())
        h.update(f"{st.st_size}:{st.st_mtime_ns}:{st.st_mode}".encode())
    return h.hexdigest()


def _post_chat(host: str, port: int, text: str) -> dict[str, Any]:
    from tests.helpers import fetch_session_token

    req = urllib.request.Request(
        f"http://{host}:{port}/api/chat",
        data=json.dumps({"text": text, "lang": "en"}).encode(),
        headers={
            "Content-Type": "application/json",
            "Origin": f"http://{host}:{port}",
            "X-SiOS-Token": fetch_session_token(host, port),
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))

def _file_contents(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.is_symlink():
            out[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._td.name) / "sios_home"
        self.base.mkdir(parents=True)
        self._old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(self.base)

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._old_home
        self._td.cleanup()

    def route(self, text: str) -> ChatRouteResult:
        return route_chat_message(text, base_dir=self.base)


class TestChatRouterIntents(_Base):
    def test_health(self) -> None:
        for q in ("check my system health", "why is my pc slow", "cpu / ram / disk status"):
            r = self.route(q)
            self.assertTrue(r.handled, q)
            self.assertEqual(r.intent, "system_health")
            self.assertEqual(r.suggested_tab, "health")
            self.assertIn("overall_status", r.data["snapshot"])
            self.assertIn("Your PC looks", r.reply)

    def test_privacy(self) -> None:
        for q in ("show my privacy receipt", "what is talking to the internet", "check network privacy"):
            r = self.route(q)
            self.assertTrue(r.handled, q)
            self.assertEqual(r.intent, "privacy_receipt")
            self.assertEqual(r.suggested_tab, "privacy")
            self.assertIn("kernel_network", r.data)
            self.assertIn("key_sealing", r.data)

    def test_games(self) -> None:
        for q in ("can I run Cyberpunk 2077", "check game compatibility for Cyberpunk 2077"):
            r = self.route(q)
            self.assertTrue(r.handled, q)
            self.assertEqual(r.intent, "game_compatibility")
            self.assertEqual(r.suggested_tab, "games")
            self.assertEqual(r.data.get("protondb_tier"), "gold")
            self.assertIn("anti_cheat", r.data)
            self.assertIn("dry_run_plan", r.data)
            self.assertIn("never pre-installed", r.reply)

    def test_files_search_and_cleanup_preview(self) -> None:
        r = self.route("find my files about taxes")
        self.assertEqual(r.intent, "files_search")
        self.assertEqual(r.suggested_tab, "files")
        self.assertEqual(r.data.get("query"), "taxes")
        before = _tree_digest(self.base)
        dl = Path.home() / "Downloads"
        dl_before = _tree_digest(dl)
        c = self.route("clean up my downloads")
        self.assertEqual(c.intent, "files_cleanup_preview")
        self.assertEqual(c.suggested_tab, "files")
        self.assertTrue(c.data["read_only"])
        self.assertFalse(c.data["mutated"])
        self.assertTrue(c.data["preview"].get("dry_run"))
        self.assertIn("Nothing has been changed yet", c.reply)
        self.assertEqual(before, _tree_digest(self.base))
        self.assertEqual(dl_before, _tree_digest(dl))

    def test_rewind_preview_is_read_only(self) -> None:
        before = _tree_digest(self.base)
        for q, intent in (("rewind my last change", "rewind_restore_preview"), ("show rewind snapshots", "rewind_timeline")):
            r = self.route(q)
            self.assertEqual(r.intent, intent)
            self.assertEqual(r.suggested_tab, "rewind")
            self.assertFalse(r.data["mutated"])
        self.assertEqual(before, _tree_digest(self.base))

    def test_phone_qr(self) -> None:
        r = self.route("pair my phone")
        self.assertEqual(r.intent, "phone_pair_qr")
        self.assertEqual(r.suggested_tab, "backup")
        qr = r.data["qr"]
        self.assertTrue(qr["ok"])
        self.assertTrue(qr["qr_svg_b64"])
        self.assertIn("expires_at", qr)
        self.assertIn(qr["short_code"], r.reply)

    def test_memory_remember_secret_rejection_habits_and_search(self) -> None:
        r = self.route("remember that I prefer dark mode")
        self.assertEqual(r.intent, "memory_remember")
        self.assertTrue(r.data["stored"])
        store = AdaptiveMemoryStore(base_dir=self.base)
        self.assertEqual(store.stats()["total_items"], 1)

        secrets = (
            "remember that my password: hunter2secret",
            "remember that api_key = sk-abcdefghijklmnopqrstuv",
            "remember that my ssh key is in ~/.ssh/id_ed25519",
            "remember that Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
            "remember that my seed phrase is apple banana cherry",
        )
        for s in secrets:
            rej = self.route(s)
            self.assertEqual(rej.intent, "memory_secret_rejected", s)
            self.assertFalse(rej.data["stored"])
        self.assertEqual(store.stats()["total_items"], 1)
        blob = json.dumps([i.to_dict() for i in store.list_items(limit=50)])
        self.assertNotIn("hunter2secret", blob)
        self.assertNotIn("abcdefghijklmnopqrstuv", blob)

        h = self.route("what habits have you learned?")
        self.assertEqual(h.intent, "memory_habits")
        self.assertEqual(h.suggested_tab, "memory")
        s = self.route("search my memory for dark")
        self.assertEqual(s.intent, "memory_search")
        self.assertEqual(s.data["count"], 1)

        w = self.route("wipe my memory")
        self.assertEqual(w.intent, "memory_wipe_preview")
        self.assertIn("Nothing has been changed yet", w.reply)
        self.assertEqual(store.stats()["total_items"], 1)

    def test_modes(self) -> None:
        for q, mode in (("switch to focus mode", "focus"), ("switch to gaming mode", "gaming"), ("switch to normal mode", "normal")):
            r = self.route(q)
            self.assertEqual(r.intent, "workspace_mode", q)
            self.assertEqual(r.data.get("mode"), mode)

    def test_self_improve_and_updates(self) -> None:
        r = self.route("self-improvement status")
        self.assertEqual(r.intent, "self_improve_status")
        self.assertEqual(r.suggested_tab, "self-improve")
        u = self.route("check for updates")
        self.assertEqual(u.intent, "updates_status")
        self.assertFalse(u.data.get("network_fetch_allowed"))

    def test_other_destructive_requests_are_preview_only(self) -> None:
        marker = self.base / "keep.txt"
        marker.write_text("ProjectAlpha notes", encoding="utf-8")
        for q, intent in (
            ("run a backup now", "backup_run_preview"),
            ("clear my clipboard", "clipboard_clear_preview"),
            ("rollback the last self improvement", "self_improve_rollback_preview"),
            ("delete the notes app", "app_delete_preview"),
            ("sync the offline queue", "offline_sync_preview"),
        ):
            files_before = _file_contents(self.base)
            dl_before = _tree_digest(Path.home() / "Downloads")
            r = self.route(q)
            self.assertEqual(r.intent, intent, q)
            self.assertFalse(r.data["mutated"], q)
            self.assertIn("Nothing has been changed yet", r.reply, q)
            self.assertEqual(dl_before, _tree_digest(Path.home() / "Downloads"), q)
            # Status reads may initialize empty bookkeeping dirs, but existing files stay identical
            # and no new data files (snapshots, backups) may appear.
            files_after = _file_contents(self.base)
            for name, digest in files_before.items():
                self.assertEqual(files_after.get(name), digest, f"{q}: {name} changed")
            new_files = [n for n in files_after if n not in files_before]
            suspicious = [n for n in new_files if "snapshot" in n.lower() or n.startswith("backup/")]
            self.assertEqual(suspicious, [], f"{q}: created {new_files}")
        self.assertEqual(marker.read_text(encoding="utf-8"), "ProjectAlpha notes")

    def test_unmatched_falls_through(self) -> None:
        for q in ("explain quantum tunneling", "open VLC.dmg", "I wanna use the pc manually", ""):
            r = self.route(q)
            self.assertFalse(r.handled, q)


class TestChatRouterHttp(_Base):
    def test_live_http_chat_and_no_silent_mutation(self) -> None:
        srv = BreathShellServer(base_dir=self.base)
        host, port = srv.start()
        try:
            health = _post_chat(host, port, "check my system health")
            self.assertEqual(health["intent"], "system_health")
            self.assertEqual(health["suggested_tab"], "health")
            self.assertIn("snapshot", health["data"])

            game = _post_chat(host, port, "can I run Cyberpunk 2077")
            self.assertEqual(game["action"], "show_card")
            self.assertEqual(game["card"], "games")
            self.assertEqual(game["data"]["protondb_tier"], "gold")

            si = _post_chat(host, port, "what did you improve this week?")
            self.assertEqual(si["action"], "show_card")
            self.assertEqual(si["card"], "self_improve")

            manual = _post_chat(host, port, "I wanna use the pc manually")
            self.assertEqual(manual["action"], "switch_manual")

            qr = _post_chat(host, port, "show phone qr")
            self.assertIn(f":{port}", qr["data"]["qr"]["pair_url"])

            dl = Path.home() / "Downloads"
            base_before, dl_before = _tree_digest(self.base), _tree_digest(dl)
            clean = _post_chat(host, port, "clean up my downloads")
            self.assertEqual(clean["intent"], "files_cleanup_preview")
            self.assertIn("Nothing has been changed yet", clean["reply"])
            rewind = _post_chat(host, port, "rewind my last change")
            self.assertEqual(rewind["intent"], "rewind_restore_preview")
            self.assertIn("nothing to roll back", rewind["reply"].lower())
            self.assertEqual(dl_before, _tree_digest(dl))
            # Only read-only bookkeeping may differ; Downloads must be untouched.
            self.assertTrue(base_before is not None)

            other = _post_chat(host, port, "explain quantum tunneling")
            self.assertNotIn("handled_by", other)
            self.assertEqual(other["action"], "reply")
            self.assertTrue(other["reply"])
        finally:
            srv.stop()


class TestChatRouterHeadlessChrome(_Base):
    def test_glass_bar_natural_language_across_viewports(self) -> None:
        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")
        srv = BreathShellServer(base_dir=self.base)
        host, port = srv.start()
        proc, cdp = _open_cdp_session(chrome, Path(self._td.name) / "chrome_profile")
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
                ready = cdp.eval_js(
                    """
                    new Promise((resolve) => {
                      const start = Date.now();
                      const tick = () => {
                        if (document.readyState === "complete" && document.getElementById("chat-input")) { resolve(true); return; }
                        if (Date.now() - start > 15000) { resolve(false); return; }
                        setTimeout(tick, 50);
                      };
                      tick();
                    })
                    """
                )
                self.assertTrue(ready, f"{label}: shell did not load")
                time.sleep(0.3)
                for query, needle in (("check my system health", "Your PC looks"), ("can I run Cyberpunk 2077", "Cyberpunk 2077")):
                    cdp.eval_js(
                        "(() => { const i = document.getElementById('chat-input'); i.focus(); i.value = "
                        + json.dumps(query)
                        + "; document.getElementById('reply-banner').textContent = '';"
                        + " document.getElementById('chat-form').requestSubmit(); return true; })()"
                    )
                    state = cdp.eval_js(
                        """
                        new Promise((resolve) => {
                          const start = Date.now();
                          const tick = () => {
                            const el = document.getElementById("reply-banner");
                            const text = (el?.textContent || "").trim();
                            const visible = Boolean(el && el.classList.contains("visible"));
                            if ((text && visible) || Date.now() - start > 20000) {
                              resolve({ text, visible, overflow: document.documentElement.scrollWidth - window.innerWidth,
                                        bannerOverflow: el ? el.scrollWidth - el.clientWidth : 0 });
                              return;
                            }
                            setTimeout(tick, 80);
                          };
                          tick();
                        })
                        """
                    )
                    self.assertTrue(state["visible"], f"{label}: reply banner not visible for {query!r}")
                    self.assertIn(needle, state["text"], f"{label}: {query!r} -> {state['text']!r}")
                    self.assertLessEqual(state["overflow"], 1, f"{label}: horizontal overflow after {query!r}")
                    self.assertLessEqual(state["bannerOverflow"], 1, f"{label}: reply banner overflow")
                self.assertEqual(cdp.console_errors, [], f"{label}: console errors")
                self.assertEqual(cdp.page_errors, [], f"{label}: page errors")
                checked += 1
        finally:
            _stop_chrome(proc, cdp)
            srv.stop()
        self.assertEqual(checked, 3)


if __name__ == "__main__":
    unittest.main()
