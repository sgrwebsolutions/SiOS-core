"""SiOS Phone Companion PWA HTTP Server (ADR 0061).

Security invariants:
1. Nothing reachable without pairing: every /api/* endpoint (except /api/pair/complete)
   requires a valid paired device session token (401 otherwise) or valid E2EE envelope.
2. CSRF protection: all state-changing /api/* POSTs require matching X-SiOS-CSRF header
   and reject cross-origin Origin headers (403).
3. Rate limits: strict per-IP limit on /api/pair/complete (brute-force protection) and
   per-device limit on /api/* (429).
4. Path-traversal guard on file upload and download.
5. E2EE envelope dispatch (/api/e2ee and Ants relay bridge) uses AES-256-GCM keys derived
   from the paired X25519 handshake with monotonic sequence numbers (replay protection).
"""

from __future__ import annotations

import base64
import hmac
import json
import re
import ssl
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from sios.backup.engine import BackupEngine, backup_privacy_receipt_section
from sios.backup.intents import handle_backup_text
from sios.phone.pairing import ApprovalQueue, PairedDevice, PhonePairingManager, phone_root
from sios.phone.relay_bridge import PhoneRelayBridgeClient
from sios.privacy.receipt import build_weekly_receipt

MAX_UPLOAD_BYTES = 10 * 1024 * 1024

PWA_MANIFEST = json.dumps(
    {
        "name": "SiOS Phone Companion",
        "short_name": "SiOS",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0b1020",
        "theme_color": "#1d4ed8",
        "icons": [],
    },
    indent=2,
)

SW_JS = """self.addEventListener('install', (e) => { self.skipWaiting(); });
self.addEventListener('activate', (e) => { e.waitUntil(self.clients.claim()); });
self.addEventListener('fetch', (e) => { /* network-first for live PC state */ });
"""

PWA_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#1d4ed8">
<link rel="manifest" href="/manifest.webmanifest">
<title>SiOS Phone Companion</title>
<script src="/pure_crypto.js"></script>
<style>
  body { font-family: system-ui, sans-serif; background: #0b1020; color: #e5e7eb; margin: 0; padding: 16px; max-width: 680px; margin-inline: auto; }
  .card { background: #131b31; border: 1px solid #263252; border-radius: 12px; padding: 14px; margin-bottom: 14px; }
  button { background: #2563eb; color: #fff; border: 0; border-radius: 8px; padding: 8px 14px; cursor: pointer; font-weight: 600; }
  button.deny { background: #dc2626; }
  input, textarea { width: 100%; box-sizing: border-box; background: #0b1020; color: #fff; border: 1px solid #334155; border-radius: 8px; padding: 8px; margin: 6px 0; }
  .muted { color: #94a3b8; font-size: 0.9em; }
  .ok { color: #4ade80; }
  .err { color: #f87171; }
  pre { background: #0b1020; padding: 8px; border-radius: 8px; overflow-x: auto; font-size: 0.85em; }
</style>
</head>
<body>
  <h1>SiOS Companion</h1>
  <div id="status-banner" class="card muted">Not paired yet. Scan the QR code on your SiOS PC.</div>

  <div id="pair-card" class="card">
    <h3>Pair with SiOS PC</h3>
    <input id="pair-code" placeholder="Paste pairing code or open QR link">
    <input id="phone-name" value="My Phone" placeholder="Phone name">
    <button id="btn-pair">Pair (X25519)</button>
    <div id="pair-log" class="muted"></div>
  </div>

  <div id="app-area" style="display:none">
    <div class="card">
      <h3>Chat &amp; Voice</h3>
      <input id="chat-input" placeholder="Ask SiOS anything...">
      <button id="btn-chat">Send</button>
      <div id="chat-reply" class="muted"></div>
    </div>

    <div class="card">
      <h3>Drop Files &amp; Photos</h3>
      <input id="file-input" type="file">
      <button id="btn-upload">Send to PC</button>
      <div id="file-log" class="muted"></div>
      <div id="pc-files" class="muted"></div>
    </div>

    <div class="card">
      <h3>Pending Approvals</h3>
      <div id="approvals-list" class="muted">None</div>
    </div>

    <div class="card">
      <h3>Backup &amp; Privacy Status</h3>
      <pre id="privacy-status">Loading...</pre>
    </div>
  </div>

<script>
const b64uEnc = (buf) => {
  const bytes = new Uint8Array(buf);
  let bin = '';
  for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
  return btoa(bin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
};
const b64uDec = (str) => {
  str = str.replace(/-/g, '+').replace(/_/g, '/');
  while (str.length % 4) str += '=';
  const bin = atob(str);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
};

let state = {
  deviceId: null,
  sessionToken: null,
  csrfToken: null,
  e2eeKey: null,
  pcNodeId: null,
  relayUrl: '',
  seqOut: 0,
};

const usePureCrypto = !(window.isSecureContext && window.crypto && crypto.subtle);

async function deriveKeys(sharedBits, nonceBytes) {
  if (usePureCrypto) {
    const P = window.SiosPureCrypto;
    const te = new TextEncoder();
    return {
      pure: true,
      e2eeKey: P.hkdfSha256(new Uint8Array(sharedBits), nonceBytes, te.encode('sios-phone-e2ee-aes256gcm-v1'), 32),
      authKey: P.hkdfSha256(new Uint8Array(sharedBits), nonceBytes, te.encode('sios-phone-pair-auth-v1'), 32),
    };
  }
  const base = await crypto.subtle.importKey('raw', sharedBits, 'HKDF', false, ['deriveBits', 'deriveKey']);
  const e2eeKey = await crypto.subtle.deriveKey(
    { name: 'HKDF', hash: 'SHA-256', salt: nonceBytes, info: new TextEncoder().encode('sios-phone-e2ee-aes256gcm-v1') },
    base,
    { name: 'AES-GCM', length: 256 },
    true,
    ['encrypt', 'decrypt']
  );
  const authKey = await crypto.subtle.deriveKey(
    { name: 'HKDF', hash: 'SHA-256', salt: nonceBytes, info: new TextEncoder().encode('sios-phone-pair-auth-v1') },
    base,
    { name: 'HMAC', hash: 'SHA-256', length: 256 },
    false,
    ['sign']
  );
  return { e2eeKey, authKey };
}

async function pairWithCode(codeStr) {
  const t0 = performance.now();
  const payload = JSON.parse(new TextDecoder().decode(b64uDec(codeStr.trim())));
  const pcPubRaw = b64uDec(payload.pc_x25519_pub);
  let phonePubRaw, shared;
  if (usePureCrypto) {
    const kp = window.SiosPureCrypto.x25519Generate();
    phonePubRaw = kp.pub;
    shared = window.SiosPureCrypto.x25519(kp.priv, pcPubRaw);
  } else {
    const kp = await crypto.subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
    phonePubRaw = new Uint8Array(await crypto.subtle.exportKey('raw', kp.publicKey));
    const pcPub = await crypto.subtle.importKey('raw', pcPubRaw, { name: 'X25519' }, false, []);
    shared = await crypto.subtle.deriveBits({ name: 'X25519', public: pcPub }, kp.privateKey, 256);
  }
  const nonceBytes = b64uDec(payload.nonce);
  const { e2eeKey, authKey } = await deriveKeys(shared, nonceBytes);

  const prefix = new TextEncoder().encode('sios-pair-proof-v1:' + payload.nonce);
  const msg = new Uint8Array(prefix.length + phonePubRaw.length + pcPubRaw.length);
  msg.set(prefix, 0);
  msg.set(phonePubRaw, prefix.length);
  msg.set(pcPubRaw, prefix.length + phonePubRaw.length);
  const sigBuf = usePureCrypto ? window.SiosPureCrypto.hmacSha256(authKey, msg) : await crypto.subtle.sign('HMAC', authKey, msg);
  const proofB64 = b64uEnc(sigBuf);

  const resp = await fetch('/api/pair/complete', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      nonce: payload.nonce,
      phone_x25519_pub: b64uEnc(phonePubRaw),
      proof_mac: proofB64,
      phone_name: document.getElementById('phone-name').value || 'Phone PWA',
    }),
  });
  const data = await resp.json();
  if (!resp.ok) throw new Error(data.error || 'Pairing failed');
  state.deviceId = data.device_id;
  state.sessionToken = data.session_token;
  state.csrfToken = data.csrf_token;
  state.e2eeKey = e2eeKey;
  state.pcNodeId = payload.pc_node_id;
  state.relayUrl = payload.relay_url || '';
  state.pairMs = Math.round(performance.now() - t0);
  state.cryptoPath = usePureCrypto ? 'pure-js' : 'webcrypto';
  state.secureContext = !!window.isSecureContext;
  window.__siosState = state;
  document.getElementById('status-banner').textContent = 'Paired as ' + state.deviceId + ' (' + state.pairMs + ' ms)';
  document.getElementById('status-banner').className = 'card ok';
  document.getElementById('pair-card').style.display = 'none';
  document.getElementById('app-area').style.display = 'block';
  await refreshAll();
  return data;
}

async function apiHeaders(isPost) {
  const h = { 'Authorization': 'Bearer ' + state.sessionToken };
  if (isPost) {
    h['Content-Type'] = 'application/json';
    h['X-SiOS-CSRF'] = state.csrfToken;
  }
  return h;
}

async function e2eeSend(action, params, targetUrl) {
  state.seqOut += 1;
  const seq = state.seqOut;
  const nonce = crypto.getRandomValues(new Uint8Array(12));
  const aad = new TextEncoder().encode(state.deviceId + ':' + seq);
  const plain = new TextEncoder().encode(JSON.stringify({ action, params }));
  const ct = usePureCrypto ? window.SiosPureCrypto.aesGcmEncrypt(state.e2eeKey, nonce, plain, aad) : await crypto.subtle.encrypt({ name: 'AES-GCM', iv: nonce, additionalData: aad }, state.e2eeKey, plain);
  const env = { v: 1, device_id: state.deviceId, seq, nonce_b64: b64uEnc(nonce), ciphertext_b64: b64uEnc(ct) };
  const url = targetUrl || (state.relayUrl ? (state.relayUrl + '/relay/send/' + state.pcNodeId) : '/api/e2ee');
  const headers = { 'Content-Type': 'application/json' };
  if (url === '/api/e2ee') {
    headers['Authorization'] = 'Bearer ' + state.sessionToken;
    headers['X-SiOS-CSRF'] = state.csrfToken;
  }
  const resp = await fetch(url, { method: 'POST', headers, body: JSON.stringify(env) });
  const respEnv = await resp.json();
  if (!resp.ok) throw new Error(respEnv.error || 'E2EE request failed');
  const rNonce = b64uDec(respEnv.nonce_b64);
  const rCt = b64uDec(respEnv.ciphertext_b64);
  const rAad = new TextEncoder().encode(respEnv.device_id + ':' + respEnv.seq);
  const rPlain = usePureCrypto ? window.SiosPureCrypto.aesGcmDecrypt(state.e2eeKey, rNonce, new Uint8Array(rCt), rAad) : await crypto.subtle.decrypt({ name: 'AES-GCM', iv: rNonce, additionalData: rAad }, state.e2eeKey, rCt);
  return JSON.parse(new TextDecoder().decode(rPlain));
}
window.__siosE2eeSend = e2eeSend;
window.__siosPairWithCode = pairWithCode;

async function refreshAll() {
  const st = await e2eeSend('status', {});
  document.getElementById('privacy-status').textContent = JSON.stringify(st, null, 2);
  const ap = await e2eeSend('approvals_list', {});
  const box = document.getElementById('approvals-list');
  if (!ap.items || !ap.items.length) {
    box.textContent = 'No pending approvals.';
  } else {
    box.innerHTML = '';
    for (const item of ap.items) {
      const div = document.createElement('div');
      div.style.marginBottom = '8px';
      const b = document.createElement('b'); b.textContent = item.title; div.appendChild(b); div.appendChild(document.createTextNode(' (' + item.status + ') '));
      if (item.status === 'pending') {
        const b1 = document.createElement('button');
        b1.textContent = 'Approve';
        b1.dataset.approveId = item.id;
        b1.onclick = async () => {
          await e2eeSend('approvals_decide', { id: item.id, approve: true });
          await refreshAll();
        };
        const b2 = document.createElement('button');
        b2.textContent = 'Deny';
        b2.className = 'deny';
        b2.onclick = async () => {
          await e2eeSend('approvals_decide', { id: item.id, approve: false });
          await refreshAll();
        };
        div.appendChild(b1);
        div.appendChild(b2);
      }
      box.appendChild(div);
    }
  }
}

document.getElementById('btn-pair').onclick = async () => {
  try {
    await pairWithCode(document.getElementById('pair-code').value);
  } catch (e) {
    document.getElementById('pair-log').textContent = String(e);
    document.getElementById('pair-log').className = 'err';
  }
};

document.getElementById('btn-chat').onclick = async () => {
  const txt = document.getElementById('chat-input').value;
  let r;
  try {
    r = await e2eeSend('chat', { text: txt });
  } catch (e) {
    r = { reply: 'Encrypted request failed: ' + String(e) };
  }
  document.getElementById('chat-reply').textContent = r.reply || JSON.stringify(r);
};

document.getElementById('btn-upload').onclick = async () => {
  const f = document.getElementById('file-input').files[0];
  if (!f) return;
  const buf = await f.arrayBuffer();
  let r;
  try {
    r = await e2eeSend('upload', { name: f.name, data_b64: b64uEnc(buf) });
  } catch (e) {
    r = { ok: false, error: String(e) };
  }
  document.getElementById('file-log').textContent = r.ok ? ('Saved ' + r.name) : (r.error || 'Upload failed');
};

if (window.isSecureContext && 'serviceWorker' in navigator) {
  navigator.serviceWorker.register('/sw.js').catch(() => {});
}
if (location.hash && location.hash.startsWith('#code=')) {
  const code = decodeURIComponent(location.hash.slice(6));
  document.getElementById('pair-code').value = code;
  pairWithCode(code).catch((e) => {
    document.getElementById('pair-log').textContent = String(e);
    document.getElementById('pair-log').className = 'err';
  });
}
</script>
</body>
</html>
"""


class _WindowRateLimiter:
    def __init__(self, limit: int, window_s: float = 60.0) -> None:
        self.limit = limit
        self.window_s = window_s
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            arr = [t for t in self._hits.get(key, []) if now - t < self.window_s]
            if len(arr) >= self.limit:
                self._hits[key] = arr
                return False
            arr.append(now)
            self._hits[key] = arr
            return True


def _safe_filename(name: str) -> str:
    base = Path(name or "file.bin").name
    cleaned = re.sub(r"[^a-zA-Z0-9._-]", "_", base).strip(".")
    if not cleaned or cleaned in {".", ".."}:
        cleaned = "upload.bin"
    return cleaned[:120]


class PhoneCompanionServer:
    """Serves the SiOS Phone Companion PWA on LAN and optionally bridges via Ants Relay."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        base_dir: Path | None = None,
        backup_engine: BackupEngine | None = None,
        chat_handler: Callable[[str], str] | None = None,
        pair_rate_limit: int = 5,
        api_rate_limit: int = 120,
        require_e2ee: bool = True,
        tls_certfile: str | None = None,
        tls_keyfile: str | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.root = phone_root(base_dir)
        self.inbox_dir = self.root / "inbox"
        self.outbox_dir = self.root / "outbox"
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        self.pairing = PhonePairingManager(self.root)
        self.approvals = ApprovalQueue(self.root)
        self.backup = backup_engine or BackupEngine()
        self.chat_handler = chat_handler
        self.require_e2ee = bool(require_e2ee)
        self.tls_certfile = tls_certfile
        self.tls_keyfile = tls_keyfile
        self._pair_limiter = _WindowRateLimiter(limit=pair_rate_limit, window_s=60.0)
        self._api_limiter = _WindowRateLimiter(limit=api_rate_limit, window_s=60.0)
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._relay_client: PhoneRelayBridgeClient | None = None

    @property
    def url(self) -> str:
        assert self._httpd is not None
        h, p = self._httpd.server_address
        scheme = "https" if (self.tls_certfile and self.tls_keyfile) else "http"
        return f"{scheme}://{h}:{p}"

    def _run_chat(self, text: str) -> str:
        if self.chat_handler is not None:
            return self.chat_handler(text)
        bkp = handle_backup_text(text, engine=self.backup)
        if bkp is not None:
            return str(bkp.get("message", ""))
        try:
            from sios.hw_autopilot.peripherals import handle_peripheral_text

            p = handle_peripheral_text(text)
            if p is not None:
                return p.message
        except Exception:
            pass
        return f"SiOS received: {text}"

    def _status_payload(self, dev: PairedDevice) -> dict[str, Any]:
        bkp_sec = backup_privacy_receipt_section(base_dir=self.backup.root)
        receipt = build_weekly_receipt()
        return {
            "ok": True,
            "device": {"device_id": dev.device_id, "name": dev.name},
            "backup": bkp_sec,
            "privacy": {
                "ledger_ok": receipt["payload"]["ledger_ok"],
                "entry_count": receipt["payload"]["entry_count"],
                "voice_zero_egress": receipt["payload"]["voice_privacy"]["verified_zero_egress"],
            },
            "pending_approvals": len(self.approvals.list_items(status="pending")),
        }

    def dispatch_e2ee_envelope(self, envelope: dict[str, Any]) -> dict[str, Any]:
        """Decrypt an E2EE request envelope (from LAN or Ants Relay), run action, encrypt response."""
        dev, req = self.pairing.decrypt_envelope(envelope)
        action = str(req.get("action") or "")
        params = dict(req.get("params") or {})
        result: dict[str, Any]
        if action == "status":
            result = self._status_payload(dev)
        elif action == "chat":
            result = {"ok": True, "reply": self._run_chat(str(params.get("text") or ""))}
        elif action == "upload":
            name = _safe_filename(str(params.get("name") or "photo.jpg"))
            raw = base64.urlsafe_b64decode(str(params.get("data_b64") or "") + "===")
            if len(raw) > MAX_UPLOAD_BYTES:
                result = {"ok": False, "error": "file_too_large"}
            else:
                (self.inbox_dir / name).write_bytes(raw)
                result = {"ok": True, "name": name, "bytes": len(raw)}
        elif action == "approvals_list":
            result = {"ok": True, "items": self.approvals.list_items()}
        elif action == "approvals_decide":
            item = self.approvals.decide(str(params.get("id") or ""), approve=bool(params.get("approve")), device_id=dev.device_id)
            result = {"ok": True, "item": item}
        else:
            result = {"ok": False, "error": f"unknown_action:{action}"}
        return self.pairing.encrypt_envelope(dev.device_id, result)

    def attach_relay(self, relay_url: str, access_token: str = "") -> PhoneRelayBridgeClient:
        if self._relay_client is not None:
            self._relay_client.stop()
        self._relay_client = PhoneRelayBridgeClient(
            relay_url=relay_url,
            pc_node_id=self.pairing.pc_node_id,
            handler=self.dispatch_e2ee_envelope,
            access_token=access_token,
        )
        self._relay_client.start()
        return self._relay_client

    def start(self) -> str:
        srv = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                pass

            def _send(self, code: int, body: bytes, ctype: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.end_headers()
                self.wfile.write(body)

            def _json(self, code: int, obj: dict[str, Any]) -> None:
                self._send(code, json.dumps(obj).encode("utf-8"), "application/json")

            def _read_json(self) -> dict[str, Any] | None:
                n = int(self.headers.get("Content-Length", "0"))
                if n <= 0 or n > MAX_UPLOAD_BYTES + 4 * 1024 * 1024:
                    return None
                try:
                    return json.loads(self.rfile.read(n).decode("utf-8"))
                except (OSError, ValueError, UnicodeDecodeError):
                    return None

            def _require_auth(self, *, check_csrf: bool = False) -> PairedDevice | None:
                auth = self.headers.get("Authorization", "")
                token = auth[7:].strip() if auth.startswith("Bearer ") else ""
                dev = srv.pairing.authenticate_session(token)
                if dev is None:
                    self._json(401, {"error": "unauthorized_pairing_required"})
                    return None
                if not srv._api_limiter.allow(dev.device_id):
                    self._json(429, {"error": "rate_limited"})
                    return None
                if check_csrf:
                    origin = self.headers.get("Origin", "")
                    host = self.headers.get("Host", "")
                    if origin and host:
                        parsed = urllib.parse.urlparse(origin)
                        if parsed.netloc != host:
                            self._json(403, {"error": "csrf_origin_mismatch"})
                            return None
                    csrf = self.headers.get("X-SiOS-CSRF", "")
                    if not csrf or not hmac.compare_digest(csrf, dev.csrf_token):
                        self._json(403, {"error": "csrf_token_invalid"})
                        return None
                return dev

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                if path in ("/", "/pair"):
                    self._send(200, PWA_HTML.encode("utf-8"), "text/html; charset=utf-8")
                    return
                if path == "/manifest.webmanifest":
                    self._send(200, PWA_MANIFEST.encode("utf-8"), "application/manifest+json")
                    return
                if path == "/sw.js":
                    self._send(200, SW_JS.encode("utf-8"), "application/javascript")
                    return
                if path == "/pure_crypto.js":
                    js_path = Path(__file__).with_name("pure_crypto.js")
                    self._send(200, js_path.read_bytes(), "application/javascript")
                    return

                # Everything below requires pairing!
                dev = self._require_auth(check_csrf=False)
                if dev is None:
                    return
                if path == "/api/status":
                    self._json(200, srv._status_payload(dev))
                    return
                if path == "/api/approvals":
                    self._json(200, {"ok": True, "items": srv.approvals.list_items()})
                    return
                if path == "/api/files/list":
                    inbox = sorted(p.name for p in srv.inbox_dir.iterdir() if p.is_file())
                    outbox = sorted(p.name for p in srv.outbox_dir.iterdir() if p.is_file())
                    self._json(200, {"ok": True, "inbox": inbox, "outbox": outbox})
                    return
                if path == "/api/files/download":
                    qs = urllib.parse.parse_qs(parsed.query)
                    raw_name = (qs.get("name") or [""])[0]
                    safe = _safe_filename(raw_name)
                    if raw_name != safe or ".." in raw_name or "/" in raw_name:
                        self._json(400, {"error": "invalid_filename"})
                        return
                    target = (srv.outbox_dir / safe).resolve()
                    if not str(target).startswith(str(srv.outbox_dir.resolve())) or not target.is_file():
                        self._json(404, {"error": "not_found"})
                        return
                    self._send(200, target.read_bytes(), "application/octet-stream")
                    return
                self._json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path

                if path == "/api/pair/complete":
                    ip = self.client_address[0]
                    if not srv._pair_limiter.allow(ip):
                        self._json(429, {"error": "pair_rate_limited"})
                        return
                    body = self._read_json()
                    if not isinstance(body, dict):
                        self._json(400, {"error": "invalid_json"})
                        return
                    try:
                        dev = srv.pairing.complete_pairing(
                            nonce=str(body.get("nonce") or ""),
                            phone_x25519_pub_b64=str(body.get("phone_x25519_pub") or ""),
                            proof_mac_b64=str(body.get("proof_mac") or ""),
                            phone_name=str(body.get("phone_name") or "Phone"),
                        )
                    except (PermissionError, ValueError) as exc:
                        self._json(403, {"error": str(exc)})
                        return
                    self._json(
                        200,
                        {
                            "ok": True,
                            "device_id": dev.device_id,
                            "session_token": dev.session_token,
                            "csrf_token": dev.csrf_token,
                        },
                    )
                    return

                dev = self._require_auth(check_csrf=True)
                if dev is None:
                    return
                body = self._read_json()
                if not isinstance(body, dict):
                    self._json(400, {"error": "invalid_json"})
                    return

                def _unwrap_e2ee(raw_body: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
                    is_env = all(k in raw_body for k in ("nonce_b64", "ciphertext_b64"))
                    if srv.require_e2ee and not is_env:
                        self._json(400, {"error": "e2ee_required", "message": "Encrypted AEAD envelope required after pairing."})
                        return None, False
                    if is_env:
                        try:
                            env = dict(raw_body)
                            env.setdefault("device_id", dev.device_id)
                            env_dev, dec = srv.pairing.decrypt_envelope(env)
                            if env_dev.device_id != dev.device_id:
                                raise PermissionError("Envelope device_id mismatch")
                            return dec, True
                        except Exception as exc:
                            self._json(403, {"error": f"e2ee_decrypt_failed: {exc}"})
                            return None, False
                    return raw_body, False

                if path == "/api/chat":
                    inner, was_enc = _unwrap_e2ee(body)
                    if inner is None:
                        return
                    reply = srv._run_chat(str(inner.get("text") or ""))
                    out = {"ok": True, "reply": reply}
                    self._json(200, srv.pairing.encrypt_envelope(dev.device_id, out) if was_enc else out)
                    return
                if path == "/api/files/upload":
                    inner, was_enc = _unwrap_e2ee(body)
                    if inner is None:
                        return
                    name = _safe_filename(str(inner.get("name") or "upload.bin"))
                    try:
                        raw = base64.urlsafe_b64decode(str(inner.get("data_b64") or "") + "===")
                    except (ValueError, TypeError):
                        self._json(400, {"error": "invalid_base64"})
                        return
                    if len(raw) > MAX_UPLOAD_BYTES:
                        self._json(413, {"error": "file_too_large"})
                        return
                    (srv.inbox_dir / name).write_bytes(raw)
                    out = {"ok": True, "name": name, "bytes": len(raw)}
                    self._json(200, srv.pairing.encrypt_envelope(dev.device_id, out) if was_enc else out)
                    return
                if path == "/api/approvals/decide":
                    inner, was_enc = _unwrap_e2ee(body)
                    if inner is None:
                        return
                    try:
                        item = srv.approvals.decide(
                            str(inner.get("id") or ""),
                            approve=bool(inner.get("approve")),
                            device_id=dev.device_id,
                        )
                    except (KeyError, ValueError) as exc:
                        self._json(400, {"error": str(exc)})
                        return
                    out = {"ok": True, "item": item}
                    self._json(200, srv.pairing.encrypt_envelope(dev.device_id, out) if was_enc else out)
                    return
                if path == "/api/e2ee":
                    try:
                        resp_env = srv.dispatch_e2ee_envelope(body)
                    except PermissionError as exc:
                        self._json(403, {"error": str(exc)})
                        return
                    self._json(200, resp_env)
                    return

                self._json(404, {"error": "not_found"})

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        if self.tls_certfile and self.tls_keyfile:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=self.tls_certfile, keyfile=self.tls_keyfile)
            self._httpd.socket = ctx.wrap_socket(self._httpd.socket, server_side=True)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self.url

    def stop(self) -> None:
        if self._relay_client is not None:
            self._relay_client.stop()
            self._relay_client = None
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
