"""Tests for Upgrade 65 (ADR 0141): Breath Visual & Interaction Craft Pass."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = REPO_ROOT / "src" / "sios" / "ui" / "web"

FORBIDDEN_CDN_PATTERNS = (
    "https://cdn.",
    "http://cdn.",
    "unpkg.com",
    "jsdelivr.net",
    "googleapis.com",
    "cdnjs.cloudflare.com",
    "fonts.gstatic.com",
)


def _wait_js(expr: str, timeout_ms: int = 8000) -> str:
    return (
        "new Promise((resolve, reject) => {"
        "  const deadline = Date.now() + " + str(timeout_ms) + ";"
        "  const tick = () => {"
        "    try {"
        "      if (" + expr + ") return resolve(true);"
        "    } catch (e) {}"
        "    if (Date.now() > deadline) return reject(new Error('timeout waiting for ' + " + json.dumps(expr) + "));"
        "    setTimeout(tick, 40);"
        "  };"
        "  tick();"
        "})"
    )


class TestBreathCraftStaticAssets(unittest.TestCase):
    def test_css_reduced_motion_focus_visible_and_no_cdns(self) -> None:
        index_html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        cc_css = (WEB_DIR / "control_center.css").read_text(encoding="utf-8")
        cc_js = (WEB_DIR / "control_center.js").read_text(encoding="utf-8")

        for label, content in (
            ("index.html", index_html),
            ("control_center.css", cc_css),
        ):
            self.assertIn(
                "@media (prefers-reduced-motion: reduce)",
                content,
                f"Missing prefers-reduced-motion media query in {label}",
            )
            self.assertIn(
                ":focus-visible",
                content,
                f"Missing :focus-visible outline rule in {label}",
            )

        self.assertIn("weak_pc_still", index_html)
        self.assertIn("weak_pc_still", cc_css)
        self.assertIn('id="breath-starter-chips"', index_html)
        self.assertIn("Get a deleted file back", index_html)
        self.assertIn("Why is my PC slow?", index_html)
        self.assertIn("Open an app or .exe/.dmg", index_html)
        self.assertIn('src="/assets/glass/home.png"', index_html)

        for label, content in (
            ("index.html", index_html),
            ("control_center.css", cc_css),
            ("control_center.js", cc_js),
        ):
            low = content.lower()
            for pat in FORBIDDEN_CDN_PATTERNS:
                self.assertNotIn(pat, low, f"External CDN URL {pat!r} found in {label}")
            # Ensure no script/link tags load external http(s) assets
            if label == "index.html":
                ext_tags = re.findall(r'<(?:script|link)[^>]+(?:src|href)=["\']https?://', low)
                self.assertEqual(ext_tags, [], f"External asset tags found in index.html: {ext_tags}")

    def test_protected_core_manifest_healthy(self) -> None:
        status = verify_protected_core(root=REPO_ROOT)
        self.assertTrue(status.get("healthy"), f"Manifest unhealthy: {status}")
        self.assertEqual(status.get("mismatched", []), [])
        self.assertEqual(status.get("missing", []), [])


class TestBreathCraftHeadlessChrome(unittest.TestCase):
    def _run_viewport_craft_audit(self, width: int, height: int) -> None:
        from tests.test_breath_live_panels import _stop_chrome
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            srv = BreathShellServer(base_dir=base, user_root=home)
            srv.start()
            proc, cdp = _open_cdp_session(chrome, root / "chrome_profile")
            try:
                cdp.call(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {
                        "source": _FETCH_LOG
                        + ";window.__pageErrs=[];window.__consoleErrs=[];"
                        + "const _origErr=console.error.bind(console);"
                        + "console.error=(...a)=>{window.__consoleErrs.push(a.map(String).join(' '));_origErr(...a);};"
                        + "window.addEventListener('error',e=>window.__pageErrs.push(String(e.message||e)));"
                        + "window.addEventListener('unhandledrejection',e=>window.__pageErrs.push(String(e.reason||e)));"
                    },
                )
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
                )
                cdp.call("Page.navigate", {"url": srv.launch_url()})
                cdp.eval_js(
                    _wait_js(
                        'document.readyState === "complete" '
                        '&& Boolean(window.__siosControlCenter) '
                        '&& Boolean(document.getElementById("breath-starter-chips"))'
                    )
                )

                init = cdp.eval_js(
                    """(() => {
                      const chips = Array.from(document.querySelectorAll("#breath-starter-chips .starter-chip"));
                      const visibleChips = chips.filter((el) => {
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                      });
                      const orb = document.getElementById("glass-orb");
                      const logs = window.__ccFetchLog || [];
                      const eagerForbidden = logs.filter((u) =>
                        u.includes("/api/mode/") ||
                        u.includes("/api/rewind/undo-last") ||
                        u.includes("/api/hardware/preflight") ||
                        u.includes("/api/open-anything/") ||
                        u.includes("/api/palette/") ||
                        u.includes("/api/control-center/")
                      );
                      return {
                        scrollWidth: document.documentElement.scrollWidth,
                        innerWidth: window.innerWidth,
                        tabCount: document.querySelectorAll(".cc-tab").length,
                        chipCount: chips.length,
                        visibleChipCount: visibleChips.length,
                        chipLabels: chips.map((c) => (c.textContent || "").trim()),
                        orbSrc: orb ? orb.getAttribute("src") : "",
                        eagerForbidden,
                        pageErrs: window.__pageErrs || [],
                        consoleErrs: window.__consoleErrs || [],
                      };
                    })()"""
                )

                self.assertEqual(init["pageErrs"], [], f"Page errors at {width}x{height}: {init['pageErrs']}")
                self.assertEqual(init["consoleErrs"], [], f"Console errors at {width}x{height}: {init['consoleErrs']}")
                self.assertLessEqual(
                    init["scrollWidth"],
                    init["innerWidth"],
                    f"Horizontal overflow at {width}x{height}: scrollWidth={init['scrollWidth']} > innerWidth={init['innerWidth']}",
                )
                self.assertEqual(init["tabCount"], 12)
                self.assertEqual(init["chipCount"], 3)
                self.assertEqual(init["visibleChipCount"], 3)
                self.assertEqual(
                    init["chipLabels"],
                    [
                        "Get a deleted file back",
                        "Why is my PC slow?",
                        "Open an app or .exe/.dmg",
                    ],
                )
                self.assertEqual(init["orbSrc"], "/assets/glass/home.png")
                self.assertEqual(init["eagerForbidden"], [], f"Eager fetches found: {init['eagerForbidden']}")

                # Keyboard shortcut 1: '/' focuses #chat-input when body is focused
                slash_res = cdp.eval_js(
                    """(() => {
                      document.body.focus();
                      document.dispatchEvent(new KeyboardEvent("keydown", { key: "/", bubbles: true, cancelable: true }));
                      return { activeId: document.activeElement ? document.activeElement.id : "" };
                    })()"""
                )
                self.assertEqual(slash_res["activeId"], "chat-input")

                # Guard check: Ctrl+Z while focused inside #chat-input must NOT open undo modal
                guard_res = cdp.eval_js(
                    """(() => {
                      const inp = document.getElementById("chat-input");
                      inp.focus();
                      inp.dispatchEvent(new KeyboardEvent("keydown", { key: "z", ctrlKey: true, bubbles: true, cancelable: true }));
                      return { undoHidden: Boolean(document.getElementById("undo-last-modal")?.hidden) };
                    })()"""
                )
                self.assertTrue(guard_res["undoHidden"], "Ctrl+Z inside #chat-input should not open Undo modal")

                # Keyboard shortcut 2: Ctrl+K opens Command Palette, Esc closes it cleanly
                cdp.eval_js(
                    """(() => {
                      document.activeElement && document.activeElement.blur();
                      document.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true, bubbles: true, cancelable: true }));
                    })()"""
                )
                cdp.eval_js(_wait_js('!document.getElementById("cc-palette-overlay").hidden'))
                cdp.eval_js(
                    """(() => {
                      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
                    })()"""
                )
                cdp.eval_js(_wait_js('document.getElementById("cc-palette-overlay").hidden'))
                # Close Control Center drawer if Ctrl+K opened it
                cdp.eval_js(
                    """(() => {
                      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
                    })()"""
                )

                # Keyboard shortcut 3: Ctrl+Z (with body focused) opens Undo Last Change preview modal, Esc closes it
                cdp.eval_js(
                    """(() => {
                      document.activeElement && document.activeElement.blur();
                      document.body.focus();
                      document.dispatchEvent(new KeyboardEvent("keydown", { key: "z", ctrlKey: true, bubbles: true, cancelable: true }));
                    })()"""
                )
                cdp.eval_js(_wait_js('!document.getElementById("undo-last-modal").hidden'))
                cdp.eval_js(
                    """(() => {
                      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
                    })()"""
                )
                cdp.eval_js(_wait_js('document.getElementById("undo-last-modal").hidden'))

                # Click starter chip "Why is my PC slow?" -> populates & submits cleanly
                cdp.eval_js(
                    """(() => {
                      const chips = Array.from(document.querySelectorAll("#breath-starter-chips .starter-chip"));
                      const slowChip = chips.find((c) => (c.textContent || "").trim() === "Why is my PC slow?");
                      if (!slowChip) throw new Error("slow chip not found");
                      slowChip.click();
                    })()"""
                )
                cdp.eval_js(
                    _wait_js(
                        'document.getElementById("reply-banner").classList.contains("visible") '
                        '&& (document.getElementById("reply-banner").textContent || "").trim().length > 0'
                    )
                )
                after = cdp.eval_js(
                    """(() => ({
                      inputVal: document.getElementById("chat-input").value,
                      replyText: (document.getElementById("reply-banner").textContent || "").trim(),
                      scrollWidth: document.documentElement.scrollWidth,
                      innerWidth: window.innerWidth,
                      pageErrs: window.__pageErrs || [],
                      consoleErrs: window.__consoleErrs || [],
                    }))()"""
                )
                self.assertEqual(after["inputVal"], "Why is my laptop so slow lately?")
                self.assertTrue(len(after["replyText"]) > 5)
                self.assertLessEqual(after["scrollWidth"], after["innerWidth"])
                self.assertEqual(after["pageErrs"], [])
                self.assertEqual(after["consoleErrs"], [])
            finally:
                _stop_chrome(proc)
                srv.stop()

    def test_chrome_craft_1280x800(self) -> None:
        self._run_viewport_craft_audit(1280, 800)

    def test_chrome_craft_1024x768(self) -> None:
        self._run_viewport_craft_audit(1024, 768)


if __name__ == "__main__":
    unittest.main()
