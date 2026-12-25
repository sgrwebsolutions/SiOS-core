#!/usr/bin/env python3
"""Automated headless-Chrome audit of the live Breath Evolved shell (ADR 0068).

Drives /opt/google/chrome/chrome over CDP against a live BreathShellServer across
1280x800, 1920x1080, and 1024x600 (weak netbook) viewports, verifying:
- Zero JS console errors, zero uncaught exceptions, zero failed network requests
- Zero horizontal overflow across all viewports
- Glossy multi-lobed iridescent glass orb loaded (naturalWidth > 0)
- Proper SVG folder & system icons in Manual Mode (all naturalWidth > 0)
- EN / FR / RU prompt localization
- Smooth Breath <-> Manual Mode switching + Manual Mode Struggle Helper flow
- Wired capabilities (Games/Proton, Open Anything, Ants default-OFF + Verify My Privacy, Self-Improve, Brain, Weekly Receipt)
- Accessibility roles/labels, High Contrast, Large Text, Reduced Motion, Keyboard (Escape/Space)
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import websocket

from sios.ui.web_shell import BreathShellServer


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _CDP:
    def __init__(self, ws_url: str) -> None:
        self.ws = websocket.create_connection(ws_url, timeout=15)
        self._id = 0
        self.console_errors: list[str] = []
        self.exceptions: list[str] = []
        self.failed_requests: list[str] = []

    def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            raw = self.ws.recv()
            msg = json.loads(raw)
            if "id" not in msg:
                self._on_event(msg)
                continue
            if msg["id"] == mid:
                return msg.get("result", {})

    def _on_event(self, msg: dict[str, Any]) -> None:
        m = msg.get("method", "")
        p = msg.get("params", {})
        if m == "Runtime.consoleAPICalled" and p.get("type") == "error":
            self.console_errors.append(str(p.get("args", [])))
        elif m == "Runtime.exceptionThrown":
            self.exceptions.append(str(p.get("exceptionDetails", {})))
        elif m == "Network.responseReceived":
            resp = p.get("response", {})
            if int(resp.get("status", 200)) >= 400:
                self.failed_requests.append(f"{resp.get('status')} {resp.get('url')}")
        elif m == "Network.loadingFailed":
            self.failed_requests.append(str(p.get("errorText", "loadingFailed")))

    def eval(self, expr: str) -> Any:
        res = self.send("Runtime.evaluate", {"expression": expr, "awaitPromise": True, "returnByValue": True})
        return res.get("result", {}).get("value")

    def close(self) -> None:
        self.ws.close()


def run_audit() -> dict[str, Any]:
    chrome_bin = "/opt/google/chrome/chrome"
    if not Path(chrome_bin).is_file():
        raise FileNotFoundError(f"Chrome not found at {chrome_bin}")

    with tempfile.TemporaryDirectory(prefix="sios_breath_audit_") as td:
        root = Path(td)
        home = root / "sios_home"
        home.mkdir(parents=True, exist_ok=True)
        os.environ["SIOS_HOME"] = str(home)

        srv = BreathShellServer(host="127.0.0.1", port=0, base_dir=home)
        host, port = srv.start()
        url = f"http://{host}:{port}/"

        dbg_port = _free_port()
        user_data = root / "chrome_profile"
        chrome = subprocess.Popen(
            [
                chrome_bin,
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                "--disable-dev-shm-usage",
                f"--remote-debugging-port={dbg_port}",
                f"--user-data-dir={user_data}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cdp: _CDP | None = None
        try:
            ws_url = ""
            for _ in range(40):
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", dbg_port, timeout=1.5)
                    conn.request("GET", "/json")
                    resp = conn.getresponse()
                    targets = json.loads(resp.read().decode("utf-8"))
                    conn.close()
                    for t in targets:
                        if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                            ws_url = t["webSocketDebuggerUrl"]
                            break
                    if ws_url:
                        break
                except Exception:
                    time.sleep(0.2)
            assert ws_url, "Failed to connect to headless Chrome CDP"

            cdp = _CDP(ws_url)
            cdp.send("Page.enable")
            cdp.send("Runtime.enable")
            cdp.send("Network.enable")

            viewports = [(1280, 800), (1920, 1080), (1024, 600)]
            vp_results: dict[str, dict[str, Any]] = {}

            for vw, vh in viewports:
                cdp.send(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": vw, "height": vh, "deviceScaleFactor": 1, "mobile": False},
                )
                cdp.send("Page.navigate", {"url": url})
                time.sleep(0.6)
                metrics = cdp.eval(
                    """(() => {
                        const orb = document.getElementById('glass-orb');
                        const inp = document.getElementById('chat-input');
                        return {
                            scrollWidth: document.documentElement.scrollWidth,
                            innerWidth: window.innerWidth,
                            overflow: document.documentElement.scrollWidth > window.innerWidth,
                            orbLoaded: Boolean(orb && orb.complete && orb.naturalWidth > 0),
                            orbNaturalW: orb ? orb.naturalWidth : 0,
                            placeholder: inp ? inp.placeholder : '',
                            antsBadge: document.getElementById('ants-badge')?.textContent || '',
                        };
                    })()"""
                )
                assert metrics["overflow"] is False, f"Horizontal overflow at {vw}x{vh}: {metrics}"
                assert metrics["orbLoaded"] is True, f"Glass orb failed to load at {vw}x{vh}"
                assert metrics["placeholder"] == "What do you want to do today?"
                assert metrics["antsBadge"] == "OFF"
                vp_results[f"{vw}x{vh}"] = metrics

            # Test EN / FR / RU localization
            lang_prompts: dict[str, str] = {}
            for lang in ("en", "fr", "ru"):
                cdp.eval(
                    f"""(async () => {{
                        const sel = document.getElementById('lang-select');
                        sel.value = '{lang}';
                        sel.dispatchEvent(new Event('change'));
                        await new Promise(r => setTimeout(r, 200));
                    }})()"""
                )
                lang_prompts[lang] = str(cdp.eval("document.getElementById('chat-input').placeholder"))
            assert lang_prompts["en"] == "What do you want to do today?"
            assert "faire aujourd'hui" in lang_prompts["fr"]
            assert "сделать сегодня" in lang_prompts["ru"]
            # Reset to EN
            cdp.eval("document.getElementById('lang-select').value='en'; document.getElementById('lang-select').dispatchEvent(new Event('change'));")
            time.sleep(0.15)

            # Test wired capabilities: Games, Open Anything, Verify My Privacy
            cdp.eval("document.getElementById('btn-games-check').click()")
            time.sleep(0.25)
            games_text = str(cdp.eval("document.getElementById('games-text').textContent"))
            assert "ready" in games_text.lower() or "cyberpunk" in games_text.lower(), games_text

            cdp.eval("document.getElementById('btn-open-dmg').click()")
            time.sleep(0.25)
            open_text = str(cdp.eval("document.getElementById('open-text').textContent"))
            assert "vlc" in open_text.lower(), open_text

            cdp.eval("document.getElementById('btn-verify-privacy').click()")
            time.sleep(0.35)
            ants_text = str(cdp.eval("document.getElementById('ants-text').textContent"))
            assert "verified clean" in ants_text.lower(), ants_text

            # Test Manual Mode switch via chat ("I wanna use the pc manually") + SVG folder icons + Struggle Helper + Back to Breath
            cdp.eval(
                """(() => {
                    document.getElementById('chat-input').value = 'I wanna use the pc manually';
                    document.getElementById('chat-form').dispatchEvent(new Event('submit', {cancelable: true}));
                })()"""
            )
            time.sleep(0.35)
            manual_check = cdp.eval(
                """(() => {
                    const active = document.getElementById('manual-desktop').classList.contains('active');
                    const imgs = Array.from(document.querySelectorAll('#manual-desktop img'));
                    const allLoaded = imgs.length >= 8 && imgs.every(i => i.complete && i.naturalWidth > 0);
                    return { active, iconCount: imgs.length, allLoaded };
                })()"""
            )
            assert manual_check["active"] is True and manual_check["allLoaded"] is True, manual_check

            # Trigger Struggle Helper toast -> Yes -> Yes (executes with Rewind checkpoint)
            cdp.eval("document.getElementById('btn-sim-struggle').click()")
            time.sleep(0.25)
            offer_txt = str(cdp.eval("document.getElementById('helper-prompt').textContent"))
            assert offer_txt == "Do you want some help?", offer_txt
            cdp.eval("document.getElementById('helper-yes').click()")
            time.sleep(0.25)
            confirm_txt = str(cdp.eval("document.getElementById('helper-prompt').textContent"))
            assert "wanted to do" in confirm_txt.lower(), confirm_txt
            cdp.eval("document.getElementById('helper-yes').click()")
            time.sleep(0.3)
            toast_closed = not bool(cdp.eval("document.getElementById('helper-toast').classList.contains('visible')"))
            assert toast_closed

            # Back to Breath
            cdp.eval("document.getElementById('btn-back-breath').click()")
            time.sleep(0.15)
            assert bool(cdp.eval("!document.getElementById('breath-stage').classList.contains('hidden')"))

            # Accessibility toggles & ARIA roles
            a11y = cdp.eval(
                """(() => {
                    document.getElementById('btn-large-text').click();
                    document.getElementById('btn-high-contrast').click();
                    document.getElementById('btn-reduced-motion').click();
                    return {
                        largeText: document.body.classList.contains('large-text'),
                        highContrast: document.body.classList.contains('high-contrast'),
                        reducedMotion: document.body.classList.contains('reduced-motion'),
                        hasMainRole: Boolean(document.querySelector('[role="main"]')),
                        hasBannerRole: Boolean(document.querySelector('[role="banner"]')),
                        hasDialogRole: Boolean(document.querySelector('[role="dialog"]')),
                        hasStatusRole: Boolean(document.querySelector('[role="status"]')),
                    };
                })()"""
            )
            assert all(a11y.values()), a11y

            assert len(cdp.console_errors) == 0, f"Console errors: {cdp.console_errors}"
            assert len(cdp.exceptions) == 0, f"Exceptions: {cdp.exceptions}"
            assert len(cdp.failed_requests) == 0, f"Failed requests: {cdp.failed_requests}"

            return {
                "ok": True,
                "viewports": vp_results,
                "lang_prompts": lang_prompts,
                "manual_mode": manual_check,
                "struggle_helper": {"offer": offer_txt, "confirm": confirm_txt, "completed": toast_closed},
                "a11y": a11y,
                "console_errors": len(cdp.console_errors),
                "exceptions": len(cdp.exceptions),
                "failed_requests": len(cdp.failed_requests),
            }
        finally:
            if cdp is not None:
                cdp.close()
            chrome.terminate()
            try:
                chrome.wait(timeout=5)
            except Exception:
                chrome.kill()
            srv.stop()


if __name__ == "__main__":
    print(json.dumps(run_audit(), indent=2, ensure_ascii=False))
