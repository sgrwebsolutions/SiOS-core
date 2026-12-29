from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from sios.ui.web_shell import BreathShellServer

CHROME_CANDIDATES = (
    "/opt/google/chrome/chrome",
    shutil.which("google-chrome") or "",
    shutil.which("chromium") or "",
    shutil.which("chromium-browser") or "",
)


def _find_chrome() -> str | None:
    for cand in CHROME_CANDIDATES:
        if cand and Path(cand).is_file():
            return cand
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _MinimalCDPClient:
    """Tiny stdlib-only WebSocket client for Chrome DevTools Protocol."""

    def __init__(self, ws_url: str, timeout: float = 60.0) -> None:
        assert ws_url.startswith("ws://"), ws_url
        rest = ws_url[len("ws://") :]
        host_port, path = rest.split("/", 1)
        host, port_s = host_port.split(":", 1)
        self._sock = socket.create_connection((host, int(port_s)), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = bytearray()
        self._next_id = 1
        self.console_errors: list[str] = []
        self.page_errors: list[str] = []

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {host_port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        header_bytes = self._read_until(b"\r\n\r\n")
        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if b"101" not in header_bytes.splitlines()[0] or expected.encode("ascii") not in header_bytes:
            raise RuntimeError(f"CDP WebSocket handshake failed: {header_bytes[:200]!r}")

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise RuntimeError("CDP socket closed unexpectedly")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _read_until(self, marker: bytes) -> bytes:
        while True:
            idx = self._buf.find(marker)
            if idx != -1:
                end = idx + len(marker)
                out = bytes(self._buf[:end])
                del self._buf[:end]
                return out
            chunk = self._sock.recv(65536)
            if not chunk:
                raise RuntimeError("CDP socket closed during handshake")
            self._buf.extend(chunk)

    def _send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _read_ws_frame(self) -> tuple[bool, int, bytes]:
        b0, b1 = self._read_exact(2)
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        mask = self._read_exact(4) if masked else b""
        payload = self._read_exact(length)
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    def _send_pong(self, payload: bytes) -> None:
        mask = os.urandom(4)
        header = bytearray([0x8A])
        length = min(len(payload), 125)
        header.append(0x80 | length)
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload[:length]))
        self._sock.sendall(bytes(header) + masked)

    def _recv_frame(self) -> dict[str, Any]:
        """Read one complete CDP JSON message, reassembling fragmented frames."""
        fragments = bytearray()
        started = False
        while True:
            fin, opcode, payload = self._read_ws_frame()
            if opcode == 0x9:  # ping -> pong
                self._send_pong(payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:
                raise RuntimeError("CDP WebSocket closed by Chrome")
            if opcode in (0x1, 0x2):
                fragments = bytearray(payload)
                started = True
            elif opcode == 0x0 and started:
                fragments.extend(payload)
            else:
                continue
            if not fin:
                continue
            started = False
            try:
                msg = json.loads(bytes(fragments).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                fragments = bytearray()
                continue
            fragments = bytearray()
            if isinstance(msg, dict):
                return msg

    def _record_event(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "Runtime.consoleAPICalled":
            if params.get("type") == "error":
                args = [str(a.get("value", a.get("description", ""))) for a in (params.get("args") or [])]
                self.console_errors.append(" ".join(args))
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            text = details.get("text") or ""
            exc = (details.get("exception") or {}).get("description") or ""
            self.page_errors.append(f"{text} {exc}".strip())

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        cid = self._next_id
        self._next_id += 1
        nav_marker = self._mark_document() if method == "Page.navigate" else ""
        nav_url = str((params or {}).get("url", "")) if method == "Page.navigate" else ""
        self._send_text(json.dumps({"id": cid, "method": method, "params": params or {}}))
        while True:
            msg = self._recv_frame()
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} failed: {msg['error']}")
                result = msg.get("result") or {}
                if method == "Page.navigate" and not result.get("errorText"):
                    self.wait_for_navigation(nav_marker, expected_url=nav_url)
                elif method == "Emulation.setDeviceMetricsOverride":
                    self.wait_for_layout_frame()
                return result
            self._record_event(msg)

    def _eval_value(self, expression: str) -> Any:
        try:
            res = self.call(
                "Runtime.evaluate",
                {"expression": expression, "returnByValue": True},
            )
        except RuntimeError:
            return None
        return (res.get("result") or {}).get("value")

    def _mark_document(self) -> str:
        """Tag the current document so a later navigation can be detected reliably."""
        token = "nav-" + os.urandom(6).hex()
        self._eval_value(f"window.__siosNavToken = {json.dumps(token)}")
        return token

    def wait_for_navigation(self, token: str, timeout: float = 60.0, expected_url: str = "") -> None:
        """Block until the tagged document is gone and the requested document finished loading."""
        deadline = time.monotonic() + timeout
        check = (
            "(window.__siosNavToken === " + json.dumps(token) + ") ? 'old' : "
            "(location.href === 'about:blank' && " + json.dumps(expected_url) + " !== 'about:blank') ? 'blank' : "
            "(" + json.dumps(expected_url) + " && location.href !== " + json.dumps(expected_url) + ") ? 'other' : "
            "document.readyState"
        )
        while time.monotonic() < deadline:
            if self._eval_value(check) == "complete":
                # Confirm on a second read so a transient execution context cannot end the wait early.
                time.sleep(0.05)
                if self._eval_value(check) == "complete" and self._eval_value("window.__siosNavToken || null") != token:
                    return
            time.sleep(0.05)

    def wait_for_layout_frame(self) -> None:
        """Await two animation frames so CSS media queries and layout flush deterministically."""
        try:
            self.call(
                "Runtime.evaluate",
                {
                    "expression": "new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(() => r(true))))",
                    "returnByValue": True,
                    "awaitPromise": True,
                },
            )
        except RuntimeError:
            pass

    def eval_js(self, expression: str, *, await_promise: bool = True) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": await_promise},
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
        return (res.get("result") or {}).get("value")

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


def _open_cdp_session(chrome_bin: str, profile_dir: Path) -> tuple[subprocess.Popen[bytes], _MinimalCDPClient]:
    debug_port = _free_port()
    proc = subprocess.Popen(
        [
            chrome_bin,
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            f"--user-data-dir={profile_dir}",
            f"--remote-debugging-port={debug_port}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    ws_url = ""
    deadline = time.monotonic() + 35.0
    while time.monotonic() < deadline:
        try:
            conn = http.client.HTTPConnection("127.0.0.1", debug_port, timeout=5.0)
            conn.request("GET", "/json/list")
            resp = conn.getresponse()
            raw = resp.read()
            conn.close()
            targets = json.loads(raw.decode("utf-8"))
            for t in targets:
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    ws_url = str(t["webSocketDebuggerUrl"])
                    break
            if ws_url:
                break
        except (OSError, http.client.HTTPException, json.JSONDecodeError):
            time.sleep(0.15)
    if not ws_url:
        _stop_chrome(proc)
        raise RuntimeError("Headless Chrome did not expose a CDP page target in time")
    client = _MinimalCDPClient(ws_url)
    client.call("Page.enable")
    client.call("Runtime.enable")
    return proc, client



def _stop_chrome(proc: subprocess.Popen[bytes], cdp: _MinimalCDPClient | None = None) -> None:
    """Close the CDP socket and stop Headless Chrome plus its child processes."""
    if cdp is not None:
        cdp.close()
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


class TestBreathLivePanels(unittest.TestCase):
    def _req(self, host: str, port: int, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, bytes]:
        from tests.helpers import fetch_session_token

        conn = http.client.HTTPConnection(host, port, timeout=15)
        try:
            hdrs: dict[str, str] = {"Host": f"{host}:{port}"}
            if path.startswith("/api/"):
                hdrs["X-SiOS-Token"] = fetch_session_token(host, port)
                hdrs["Origin"] = f"http://{host}:{port}"
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
                conn.request(method, path, body=raw, headers=hdrs)
            else:
                conn.request(method, path, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_static_shell_has_zero_cdn_and_zero_unsafe_dom_sinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            srv = BreathShellServer(host="127.0.0.1", port=0, base_dir=Path(td))
            host, port = srv.start()
            try:
                sc_html, html_bytes = self._req(host, port, "GET", "/")
                sc_css, css_bytes = self._req(host, port, "GET", "/web/control_center.css")
                sc_js, js_bytes = self._req(host, port, "GET", "/web/control_center.js")
                sc_trav, _ = self._req(host, port, "GET", "/web/../web_shell.py")

                self.assertEqual(sc_html, 200)
                self.assertEqual(sc_css, 200)
                self.assertEqual(sc_js, 200)
                self.assertIn(sc_trav, (400, 404))

                html = html_bytes.decode("utf-8")
                css = css_bytes.decode("utf-8")
                js = js_bytes.decode("utf-8")

                # Control Center button & drawer present
                self.assertIn('id="btn-control-center"', html)
                self.assertIn('id="control-center-drawer"', html)
                self.assertIn("/web/control_center.css", html)
                self.assertIn("/web/control_center.js", html)

                # Zero external CDN links across HTML/CSS/JS
                for label, text in (("index.html", html), ("control_center.css", css), ("control_center.js", js)):
                    self.assertNotRegex(text, r"https?://", f"External URL found in {label}")

                # Zero untrusted innerHTML / document.write / eval sinks
                for label, text in (("index.html", html), ("control_center.js", js)):
                    self.assertNotIn("innerHTML", text, f"innerHTML sink in {label}")
                    self.assertNotIn("outerHTML", text, f"outerHTML sink in {label}")
                    self.assertNotIn("insertAdjacentHTML", text, f"insertAdjacentHTML sink in {label}")
                    self.assertNotIn("document.write", text, f"document.write sink in {label}")
                    self.assertNotRegex(text, r"\beval\s*\(", f"eval sink in {label}")
            finally:
                srv.stop()

    def test_headless_chrome_live_panels_across_viewports(self) -> None:
        chrome_bin = _find_chrome()
        if not chrome_bin:
            self.skipTest("Headless Chrome not installed")

        viewports = [
            ("desktop", 1440, 900),
            ("tablet", 1024, 768),
            ("mobile", 390, 844),
        ]

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir(parents=True, exist_ok=True)
            srv = BreathShellServer(host="127.0.0.1", port=0, base_dir=base)
            host, port = srv.start()
            base_url = srv.launch_url()

            # Pre-forge one verified local web app so the Local Apps tab has live data immediately
            st_create, _ = self._req(host, port, "POST", "/api/apps/create", {"prompt": "Quick Pomodoro timer", "kind": "web"})
            self.assertEqual(st_create, 201)

            profile_dir = Path(td) / "chrome_profile"
            profile_dir.mkdir(parents=True, exist_ok=True)
            proc, cdp = _open_cdp_session(chrome_bin, profile_dir)
            try:
                for label, width, height in viewports:
                    cdp.console_errors.clear()
                    cdp.page_errors.clear()
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": label == "mobile"},
                    )
                    cdp.call("Page.navigate", {"url": base_url})

                    # Wait for DOM + initial loadOverview()
                    ready = cdp.eval_js(
                        """
                        new Promise((resolve) => {
                          const start = Date.now();
                          const tick = () => {
                            const inp = document.getElementById("chat-input");
                            const btn = document.getElementById("btn-control-center");
                            if (inp && btn && window.__siosControlCenter) {
                              resolve(true);
                              return;
                            }
                            if (Date.now() - start > 8000) { resolve(false); return; }
                            setTimeout(tick, 50);
                          };
                          tick();
                        })
                        """
                    )
                    self.assertTrue(ready, f"Shell did not become ready on {label}")

                    # 1. Default view stays clean: central glass bar visible, drawer closed, no horizontal overflow
                    default_state = cdp.eval_js(
                        """
                        (() => {
                          const bar = document.getElementById("chat-input");
                          const orb = document.getElementById("glass-orb");
                          const drawer = document.getElementById("control-center-drawer");
                          const barRect = bar.getBoundingClientRect();
                          const orbRect = orb.getBoundingClientRect();
                          return {
                            barVisible: barRect.width > 100 && barRect.height > 15,
                            orbVisible: orbRect.width > 80 && orbRect.height > 80,
                            drawerHidden: drawer.hidden && getComputedStyle(drawer).display === "none",
                            noOverflow: document.documentElement.scrollWidth <= window.innerWidth + 1,
                          };
                        })()
                        """
                    )
                    self.assertTrue(default_state["barVisible"], f"Central glass bar hidden on {label}")
                    self.assertTrue(default_state["orbVisible"], f"Glass orb hidden on {label}")
                    self.assertTrue(default_state["drawerHidden"], f"Control Center should be closed by default on {label}")
                    self.assertTrue(default_state["noOverflow"], f"Horizontal overflow on {label}")

                    # 2. Open Control Center (lazy: Health tab only), then visit each live tab
                    populated = cdp.eval_js(
                        """
                        new Promise((resolve) => {
                          document.getElementById("btn-control-center").click();
                          const start = Date.now();
                          const text = (id) => document.getElementById(id)?.textContent || "";
                          const snap = () => ({
                            wd: text("cc-watchdog-content"),
                            act: text("cc-activity-content"),
                            priv: text("cc-privacy-content"),
                            apps: text("cc-apps-list"),
                            ants: text("cc-ants-content"),
                            pwr: text("cc-power-content"),
                          });
                          const ready = (s) => s.wd.includes("Memory") && s.act.includes("Broker:")
                            && s.priv.includes("Outbound Remote") && s.apps.includes("Quick Pomodoro timer")
                            && s.ants.includes("Chain Height") && s.pwr.includes("Completed Jobs");
                          const tabs = ["privacy", "apps", "ants"];
                          let idx = 0;
                          const check = () => {
                            const s = snap();
                            if (s.wd.includes("Memory") && s.act.includes("Broker:") && idx < tabs.length) {
                              document.querySelector('[data-cc-tab="' + tabs[idx] + '"]').click();
                              idx += 1;
                            }
                            if (ready(s)) {
                              resolve({ ok: true, ...s });
                              return;
                            }
                            if (Date.now() - start > 15000) {
                              resolve({ ok: false, ...s });
                              return;
                            }
                            setTimeout(check, 80);
                          };
                          check();
                        })
                        """
                    )
                    self.assertTrue(populated["ok"], f"Live panels failed to populate on {label}: {populated}")

                    # 3. Verify tab switching & Launch link on Local Apps tab
                    tab_check = cdp.eval_js(
                        """
                        (() => {
                          document.querySelector('[data-cc-tab="apps"]').click();
                          const link = document.querySelector('#cc-apps-list .cc-launch-link');
                          const href = link ? (link.getAttribute("data-app-url") || link.getAttribute("href") || "") : "";
                          document.querySelector('[data-cc-tab="ants"]').click();
                          const antsVisible = !document.querySelector('[data-cc-panel="ants"]').hidden;
                          document.querySelector('[data-cc-tab="privacy"]').click();
                          const privVisible = !document.querySelector('[data-cc-panel="privacy"]').hidden;
                          document.getElementById("cc-close").click();
                          const closed = document.getElementById("control-center-drawer").hidden;
                          return { href, antsVisible, privVisible, closed };
                        })()
                        """
                    )
                    self.assertIn("/apps/", tab_check["href"], f"Missing /apps/ launch link on {label}: {tab_check}")
                    self.assertTrue(tab_check["antsVisible"], f"Ants tab did not activate on {label}")
                    self.assertTrue(tab_check["privVisible"], f"Privacy tab did not activate on {label}")
                    self.assertTrue(tab_check["closed"], f"Drawer did not close on {label}")

                    # 4. Zero console errors & zero uncaught page errors
                    self.assertEqual(cdp.console_errors, [], f"Console errors on {label}: {cdp.console_errors}")
                    self.assertEqual(cdp.page_errors, [], f"Page errors on {label}: {cdp.page_errors}")

                # 5. Inline "Ask for an app" form end-to-end test inside Control Center (desktop)
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False},
                )
                forge_res = cdp.eval_js(
                    """
                    new Promise((resolve) => {
                      window.__siosControlCenter.open();
                      window.__siosControlCenter.setTab("apps");
                      const inp = document.getElementById("cc-app-prompt");
                      inp.value = "Unit converter";
                      document.getElementById("cc-app-form").dispatchEvent(new Event("submit", { cancelable: true, bubbles: true }));
                      const start = Date.now();
                      const tick = () => {
                        const st = document.getElementById("cc-app-status")?.textContent || "";
                        const list = document.getElementById("cc-apps-list")?.textContent || "";
                        if (st.includes("Forged") && list.includes("Unit converter")) {
                          resolve({ ok: true, st, list });
                          return;
                        }
                        if (Date.now() - start > 12000) {
                          resolve({ ok: false, st, list });
                          return;
                        }
                        setTimeout(tick, 100);
                      };
                      tick();
                    })
                    """
                )
                self.assertTrue(forge_res["ok"], f"Inline App Forge failed: {forge_res}")
                self.assertEqual(cdp.console_errors, [])
                self.assertEqual(cdp.page_errors, [])
            finally:
                _stop_chrome(proc, cdp)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
