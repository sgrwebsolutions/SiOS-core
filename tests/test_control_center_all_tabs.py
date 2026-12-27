"""Unified all-tabs Headless Chrome smoke test for the Breath Evolved Control Center (ADR 0088)."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from sios.ui.web_shell import BreathShellServer
from tests.test_breath_live_panels import _find_chrome, _open_cdp_session, _stop_chrome

VIEWPORTS = (
    ("desktop", 1440, 900),
    ("tablet", 1024, 768),
    ("mobile", 390, 844),
)

# tab -> (endpoints that tab is allowed to fetch on activation, DOM ids that must hold live content)
TABS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("health", ("/api/watchdog", "/api/activity", "/api/comfort/live"), ("cc-watchdog-content", "cc-activity-content")),
    ("privacy", ("/api/privacy/live",), ("cc-privacy-content",)),
    ("apps", ("/api/apps",), ("cc-apps-list",)),
    ("ants", ("/api/ants/live", "/api/power/live"), ("cc-ants-content", "cc-power-content")),
    ("files", ("/api/files/search",), ("cc-files-indexed-badge",)),
    ("rewind", ("/api/workspaces", "/api/rewind/timeline", "/api/automations", "/api/journal/live"), ("cc-workspaces-list", "cc-automations-list", "cc-journal-list")),
    ("models", ("/api/hardware/profile", "/api/models/live", "/api/voice/settings"), ("cc-hw-profile-content", "cc-models-list")),
    ("backup", ("/api/backup/status", "/api/phone/status", "/api/offline/queue", "/api/import/live"), ("cc-backup-status-content", "cc-phone-meta")),
    ("memory", ("/api/memory/live", "/api/personal/live"), ("cc-memory-items-list",)),
    ("self-improve", ("/api/self-improve/live", "/api/updates/status", "/api/helper/status"), ("cc-si-metrics",)),
    ("games-devices", ("/api/games/live", "/api/peripherals/status", "/api/clipboard/status", "/api/quick-settings/live"), ("cc-games-metrics", "cc-periph-metrics", "cc-qs-volume-value")),
    ("profiles", ("/api/profiles/live",), ("cc-profiles-list",)),
)

CC_ENDPOINTS = sorted({ep for _, eps, _ in TABS for ep in eps})

_INSTALL_FETCH_LOG = """
(() => {
  if (window.__ccFetchLog) return;
  window.__ccFetchLog = [];
  const orig = window.fetch;
  window.fetch = function (input, init) {
    try {
      const url = typeof input === "string" ? input : (input && input.url) || String(input);
      window.__ccFetchLog.push(url);
    } catch (_e) {}
    return orig.apply(this, arguments);
  };
})();
"""


def _tab_state_js(tab: str, ids: tuple[str, ...]) -> str:
    ids_js = "[" + ", ".join(f'"{i}"' for i in ids) + "]"
    return f"""
    new Promise((resolve) => {{
      const tab = {tab!r};
      const ids = {ids_js};
      const start = Date.now();
      const snapshot = () => {{
        const panel = document.querySelector('[data-cc-panel="' + tab + '"]');
        const btn = document.querySelector('.cc-tab[data-cc-tab="' + tab + '"]');
        const texts = ids.map((id) => (document.getElementById(id)?.textContent || "").trim());
        const errors = panel ? panel.querySelectorAll(".cc-error").length : -1;
        const placeholder = texts.some((t) => t.startsWith("Open to "));
        const empty = texts.some((t) => t.length === 0);
        const drawer = document.getElementById("control-center-drawer");
        const tabsBar = document.querySelector(".cc-tabs");
        return {{
          active: Boolean(panel && !panel.hidden && btn && btn.classList.contains("active")),
          errors,
          placeholder,
          empty,
          texts,
          drawerOverflow: drawer ? drawer.scrollWidth - drawer.clientWidth : 0,
          tabsScrollable: tabsBar ? getComputedStyle(tabsBar).overflowX : "",
          overflow: document.documentElement.scrollWidth - window.innerWidth,
          fetches: (window.__ccFetchLog || []).slice(),
        }};
      }};
      const tick = () => {{
        const s = snapshot();
        if ((s.active && !s.placeholder && !s.empty) || Date.now() - start > 15000) {{
          resolve(s);
          return;
        }}
        setTimeout(tick, 80);
      }};
      tick();
    }})
    """


class TestControlCenterAllTabs(unittest.TestCase):
    def test_every_tab_lazy_loads_cleanly_across_viewports(self) -> None:
        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            base = Path(td) / "sios_home"
            base.mkdir(parents=True, exist_ok=True)
            srv = BreathShellServer(base_dir=base)
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, Path(td) / "chrome_profile")
            try:
                cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": _INSTALL_FETCH_LOG})
                for label, width, height in VIEWPORTS:
                    self._check_viewport(cdp, srv, host, port, label, width, height)
            finally:
                _stop_chrome(proc, cdp)
                srv.stop()

    def _check_viewport(self, cdp: Any, srv: Any, host: str, port: int, label: str, width: int, height: int) -> None:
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
                if (document.readyState === "complete" && window.__siosControlCenter) { resolve(true); return; }
                if (Date.now() - start > 15000) { resolve(false); return; }
                setTimeout(tick, 50);
              };
              tick();
            })
            """
        )
        self.assertTrue(ready, f"{label}: shell did not finish loading")
        time.sleep(0.3)

        # Default canvas: drawer closed, and no Control Center tab data fetched eagerly.
        initial = cdp.eval_js(
            """(() => ({
              hidden: Boolean(document.getElementById("control-center-drawer")?.hidden),
              fetches: (window.__ccFetchLog || []).slice(),
              overflow: document.documentElement.scrollWidth - window.innerWidth,
            }))()"""
        )
        self.assertTrue(initial["hidden"], f"{label}: drawer must be closed by default")
        self.assertLessEqual(initial["overflow"], 1, f"{label}: overflow on default canvas")
        eager = [u for u in initial["fetches"] if any(ep in u for ep in CC_ENDPOINTS)]
        self.assertEqual(eager, [], f"{label}: Control Center data fetched before opening: {eager}")

        # Keyboard: Ctrl+K opens the drawer and loads only the active (Health) tab.
        cdp.eval_js(
            """(() => {
              window.__ccFetchLog.length = 0;
              document.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true, bubbles: true }));
            })()"""
        )
        health = cdp.eval_js(_tab_state_js("health", TABS[0][2]))
        self._assert_tab(label, "health", health, set())
        opened = cdp.eval_js('!document.getElementById("control-center-drawer").hidden')
        self.assertTrue(opened, f"{label}: Ctrl+K did not open the drawer")
        time.sleep(0.4)
        after_open = cdp.eval_js("(window.__ccFetchLog || []).slice()")
        allowed = set(TABS[0][1])
        unrelated = [
            u for u in after_open
            if any(ep in u for ep in CC_ENDPOINTS) and not any(ep in u for ep in allowed)
        ]
        self.assertEqual(unrelated, [], f"{label}: opening drawer eagerly fetched other tabs: {after_open}")
        self.assertTrue(any("/api/watchdog" in u for u in after_open), f"{label}: health tab did not load: {after_open}")

        seen: set[str] = set(allowed)
        for tab, endpoints, ids in TABS[1:]:
            cdp.eval_js(
                "(window.__ccFetchLog.length = 0, "
                f"document.querySelector('.cc-tab[data-cc-tab=\"{tab}\"]').click(), true)"
            )
            state = cdp.eval_js(_tab_state_js(tab, ids))
            self._assert_tab(label, tab, state, seen)
            time.sleep(0.3)
            fetches = cdp.eval_js("(window.__ccFetchLog || []).slice()")
            others = [
                u for u in fetches
                if any(ep in u for ep in CC_ENDPOINTS) and not any(ep in u for ep in endpoints)
            ]
            self.assertEqual(others, [], f"{label}: tab {tab} fetched unrelated endpoints: {fetches}")
            for ep in endpoints:
                self.assertTrue(any(ep in u for u in fetches), f"{label}: tab {tab} did not fetch {ep}: {fetches}")
            seen.update(endpoints)

        # Manual Refresh reloads only the active tab.
        cdp.eval_js("(window.__ccFetchLog.length = 0, document.getElementById('cc-refresh').click(), true)")
        time.sleep(0.8)
        refreshed = cdp.eval_js("(window.__ccFetchLog || []).slice()")
        games_eps = TABS[-1][1]
        bad = [u for u in refreshed if any(ep in u for ep in CC_ENDPOINTS) and not any(ep in u for ep in games_eps)]
        self.assertEqual(bad, [], f"{label}: Refresh fetched inactive tabs: {refreshed}")
        self.assertTrue(any(ep in u for ep in games_eps for u in refreshed), f"{label}: Refresh did not reload active tab")

        # Tab key moves focus; Escape closes the drawer.
        cdp.eval_js('document.querySelector(\'.cc-tab[data-cc-tab="health"]\').focus()')
        focus_ok = cdp.eval_js(
            """(() => {
              const a = document.activeElement;
              return Boolean(a && a.classList && a.classList.contains("cc-tab"));
            })()"""
        )
        self.assertTrue(focus_ok, f"{label}: tab button is not keyboard focusable")
        cdp.eval_js('document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }))')
        closed = cdp.eval_js('Boolean(document.getElementById("control-center-drawer").hidden)')
        self.assertTrue(closed, f"{label}: Escape did not close the drawer")

        self.assertEqual(cdp.console_errors, [], f"{label}: console errors: {cdp.console_errors}")
        self.assertEqual(cdp.page_errors, [], f"{label}: page errors: {cdp.page_errors}")

    def _assert_tab(self, label: str, tab: str, state: dict[str, Any], _seen: set[str]) -> None:
        self.assertTrue(state["active"], f"{label}: tab {tab} did not activate: {state}")
        self.assertEqual(state["errors"], 0, f"{label}: tab {tab} rendered an error: {state['texts']}")
        self.assertFalse(state["placeholder"], f"{label}: tab {tab} still shows placeholder: {state['texts']}")
        self.assertFalse(state["empty"], f"{label}: tab {tab} rendered empty content: {state['texts']}")
        joined = " ".join(state["texts"]).lower()
        self.assertNotIn("unavailable", joined, f"{label}: tab {tab} unavailable: {state['texts']}")
        self.assertLessEqual(state["overflow"], 1, f"{label}: horizontal overflow on tab {tab}")
        self.assertLessEqual(state["drawerOverflow"], 1, f"{label}: drawer overflow on tab {tab}")


if __name__ == "__main__":
    unittest.main()
