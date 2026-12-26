"""Zero-knowledge Ants E2EE relay for outside-LAN Phone Companion traffic (ADR 0061).

The relay forwards ONLY opaque AES-256-GCM envelopes between a remote phone
and a PC behind NAT. It has no pairing keys and cannot inspect chat messages,
files, photos, or approval decisions.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable


class _RateLimiter:
    def __init__(self, max_per_min: int = 120) -> None:
        self.max_per_min = max_per_min
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            arr = [t for t in self._hits.get(key, []) if now - t < 60.0]
            if len(arr) >= self.max_per_min:
                self._hits[key] = arr
                return False
            arr.append(now)
            self._hits[key] = arr
            return True


class PhoneAntsRelay:
    """Zero-knowledge HTTP circuit relay for phone <-> PC E2EE envelopes."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self.host = host
        self.port = port
        self._lock = threading.Lock()
        self._queues: dict[str, list[dict[str, Any]]] = {}
        self._pending_responses: dict[str, dict[str, Any]] = {}
        self._events: dict[str, threading.Event] = {}
        self._limiter = _RateLimiter(max_per_min=300)
        self._push: dict[str, threading.Condition] = {}
        self.observed_payloads: list[str] = []  # For zero-knowledge audit proof
        self.access_token = secrets.token_urlsafe(24)
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        assert self._httpd is not None
        h, p = self._httpd.server_address
        return f"http://{h}:{p}"

    def start(self) -> str:
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                pass

            def _json(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.end_headers()
                self.wfile.write(raw)

            def do_OPTIONS(self) -> None:
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.end_headers()

            def do_POST(self) -> None:
                ip = self.client_address[0]
                if not relay._limiter.allow(ip):
                    self._json(429, {"error": "rate_limited"})
                    return
                n = int(self.headers.get("Content-Length", "0"))
                if n <= 0 or n > 4 * 1024 * 1024:
                    self._json(413, {"error": "payload_too_large"})
                    return
                raw_text = self.rfile.read(n).decode("utf-8", errors="replace")
                relay.observed_payloads.append(raw_text)
                try:
                    data = json.loads(raw_text)
                except (ValueError, TypeError):
                    self._json(400, {"error": "invalid_json"})
                    return

                # Phone -> Relay -> PC: POST /relay/send/<pc_node_id>
                if self.path.startswith("/relay/send/"):
                    pc_id = self.path.split("/relay/send/", 1)[1].strip("/")
                    # Enforce opaque envelope shape only (zero-knowledge check)
                    if not isinstance(data, dict) or "ciphertext_b64" not in data or "nonce_b64" not in data:
                        self._json(400, {"error": "only_encrypted_envelopes_allowed"})
                        return
                    req_id = secrets.token_hex(12)
                    ev = threading.Event()
                    with relay._lock:
                        relay._events[req_id] = ev
                        relay._queues.setdefault(pc_id, []).append({"req_id": req_id, "envelope": data})
                        cond = relay._push.get(pc_id)
                        if cond is not None:
                            cond.notify_all()
                    if not ev.wait(timeout=15.0):
                        with relay._lock:
                            relay._events.pop(req_id, None)
                        self._json(504, {"error": "pc_timeout"})
                        return
                    with relay._lock:
                        resp_env = relay._pending_responses.pop(req_id, None)
                        relay._events.pop(req_id, None)
                    if resp_env is None:
                        self._json(502, {"error": "missing_response"})
                        return
                    self._json(200, resp_env)
                    return

                # PC -> Relay: POST /relay/respond/<req_id>
                if self.path.startswith("/relay/respond/"):
                    if not self._pc_authorized():
                        self._json(401, {"error": "relay_token_required"})
                        return
                    req_id = self.path.split("/relay/respond/", 1)[1].strip("/")
                    if not isinstance(data, dict) or "ciphertext_b64" not in data:
                        self._json(400, {"error": "only_encrypted_envelopes_allowed"})
                        return
                    with relay._lock:
                        ev = relay._events.get(req_id)
                        if ev is not None:
                            relay._pending_responses[req_id] = data
                            ev.set()
                    self._json(200, {"ok": True})
                    return

                self._json(404, {"error": "not_found"})


            def _pc_authorized(self) -> bool:
                got = self.headers.get("X-SiOS-Relay-Token", "")
                return bool(got) and secrets.compare_digest(got, relay.access_token)

            def do_GET(self) -> None:
                # PC push stream: GET /relay/subscribe/<pc_node_id> (SSE). Poll remains as fallback.
                if self.path.startswith("/relay/subscribe/"):
                    if not self._pc_authorized():
                        self._json(401, {"error": "relay_token_required"})
                        return
                    pc_id = self.path.split("/relay/subscribe/", 1)[1].strip("/")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    with relay._lock:
                        cond = relay._push.setdefault(pc_id, threading.Condition(relay._lock))
                    try:
                        while True:
                            with cond:
                                while not relay._queues.get(pc_id):
                                    cond.wait(timeout=15.0)
                                    if not relay._queues.get(pc_id):
                                        break
                                items = relay._queues.pop(pc_id, [])
                            if not items:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                                continue
                            payload = json.dumps({"items": items}).encode("utf-8")
                            self.wfile.write(b"data: " + payload + b"\n\n")
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return
                    return
                # PC polls for queued encrypted envelopes: GET /relay/poll/<pc_node_id>
                if self.path.startswith("/relay/poll/"):
                    if not self._pc_authorized():
                        self._json(401, {"error": "relay_token_required"})
                        return
                    pc_id = self.path.split("/relay/poll/", 1)[1].strip("/")
                    with relay._lock:
                        items = relay._queues.pop(pc_id, [])
                    self._json(200, {"items": items})
                    return
                if self.path == "/health":
                    self._json(200, {"ok": True, "zero_knowledge": True})
                    return
                self._json(404, {"error": "not_found"})

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self.url

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


class PhoneRelayBridgeClient:
    """Runs on the PC behind NAT, polling the Ants relay and handling E2EE envelopes."""

    def __init__(
        self,
        relay_url: str,
        pc_node_id: str,
        handler: Callable[[dict[str, Any]], dict[str, Any]],
        poll_interval_s: float = 0.05,
        access_token: str = "",
    ) -> None:
        self.relay_url = relay_url.rstrip("/")
        self.pc_node_id = pc_node_id
        self.access_token = access_token
        self.handler = handler
        self.poll_interval_s = poll_interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _handle_items(self, items: list[dict[str, Any]]) -> None:
        for item in items:
            req_id = item["req_id"]
            env = item["envelope"]
            resp_env = self.handler(env)
            req = urllib.request.Request(
                f"{self.relay_url}/relay/respond/{req_id}",
                data=json.dumps(resp_env).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-SiOS-Relay-Token": self.access_token},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3.0):
                pass

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                req = urllib.request.Request(
                    f"{self.relay_url}/relay/subscribe/{self.pc_node_id}",
                    headers={"Accept": "text/event-stream", "X-SiOS-Relay-Token": self.access_token},
                )
                with urllib.request.urlopen(req, timeout=30.0) as resp:
                    buf = b""
                    while not self._stop.is_set():
                        chunk = resp.read(1)
                        if not chunk:
                            break
                        buf += chunk
                        if buf.endswith(b"\n\n"):
                            for line in buf.split(b"\n"):
                                if line.startswith(b"data: "):
                                    data = json.loads(line[6:].decode("utf-8"))
                                    self._handle_items(data.get("items", []))
                            buf = b""
                continue
            except OSError:
                pass
            try:
                poll_req = urllib.request.Request(
                    f"{self.relay_url}/relay/poll/{self.pc_node_id}",
                    headers={"X-SiOS-Relay-Token": self.access_token},
                )
                with urllib.request.urlopen(poll_req, timeout=3.0) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                for item in data.get("items", []):
                    req_id = item["req_id"]
                    env = item["envelope"]
                    resp_env = self.handler(env)
                    req = urllib.request.Request(
                        f"{self.relay_url}/relay/respond/{req_id}",
                        data=json.dumps(resp_env).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-SiOS-Relay-Token": self.access_token},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=3.0):
                        pass
            except OSError:
                pass
            self._stop.wait(self.poll_interval_s)
