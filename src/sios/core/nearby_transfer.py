"""Encrypted, authenticated nearby file transfer, pairing and LAN discovery (Upgrade 122, ADR 0195).

- Per-device self-signed ECDSA P-256 X.509 certificate under SIOS_HOME/nearby_identity/ (mode 0600).
- Mutual TLS (TLSv1.2+, TLSv1.3 preferred) with pinned SHA-256 certificate fingerprints.
- Fail-closed: unpaired peers, missing fingerprints, mismatched fingerprints, and plain HTTP are rejected.
- Short 6-digit single-use, expiring pairing code + QR SVG; both PCs confirm the same short code.
- Opt-in LAN discovery (off by default): Avahi when available, else bounded UDP TTL=1 local beacon.
  Discovery never auto-pairs.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

IDENTITY_DIR = "nearby_identity"
PEERS_DIR = "nearby_peers"
PAIRING_FILE = "nearby_pairing.json"
SERVICE_STATE_FILE = "nearby_service.json"
INBOX_CONFIG_NAME = "send_inbox.json"
DEFAULT_INBOX_PORT = 47821
DEFAULT_DISCOVERY_PORT = 47822
DEFAULT_LINK_PORT = 47823
PAIRING_TTL_S = 180.0
MAX_PAIRING_ATTEMPTS = 3
MAX_DISCOVERED_PEERS = 32
DISCOVERY_PEER_TTL_S = 60.0
DEVICE_TIMEOUT_S = 8.0
MAX_SEND_BYTES = 200 * 1024 * 1024

_FP_RE = re.compile(r"^[0-9a-f]{64}$")
_LOCK = threading.RLock()


def _base(base_dir: Path | str | None) -> Path:
    if base_dir is not None:
        return Path(base_dir)
    from sios.paths import sios_home

    return Path(sios_home())


def _home(home_dir: Path | str | None) -> Path:
    return Path(home_dir) if home_dir is not None else Path.home()


def _write_private_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _write_private_json(path: Path, payload: Any) -> None:
    raw = json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")
    _write_private_bytes(path, raw)


def _read_json(path: Path, default: Any) -> Any:
    try:
        if path.is_symlink() or not path.is_file():
            return default
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def valid_lan_host(host: str) -> bool:
    try:
        ip = ipaddress.ip_address((host or "").strip())
    except ValueError:
        return False
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local)


def valid_fingerprint(fp: str) -> bool:
    return bool(_FP_RE.fullmatch((fp or "").strip().lower()))


def normalize_code(raw: str) -> str:
    digits = re.sub(r"[^0-9]", "", str(raw or ""))
    return digits if len(digits) == 6 else ""


def format_code(digits: str) -> str:
    clean = normalize_code(digits)
    return f"{clean[:3]}-{clean[3:]}" if clean else ""


def _code_hash(digits: str) -> str:
    return hashlib.sha256(digits.encode("ascii")).hexdigest()


def _lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.0.2.1", 9))
            ip = s.getsockname()[0]
        finally:
            s.close()
        if valid_lan_host(ip):
            return ip
    except OSError:
        pass
    return "127.0.0.1"


# --- Per-device TLS identity -------------------------------------------------


def _cert_fingerprint_from_pem(pem_bytes: bytes) -> str:
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    cert = x509.load_pem_x509_certificate(pem_bytes)
    der = cert.public_bytes(serialization.Encoding.DER)
    return hashlib.sha256(der).hexdigest()


def ensure_device_identity(base_dir: Path | str | None = None) -> dict[str, Any]:
    """Ensure this PC has a private ECDSA P-256 self-signed X.509 identity (0600)."""
    base = _base(base_dir)
    ident_dir = base / IDENTITY_DIR
    key_path = ident_dir / "device.key"
    cert_path = ident_dir / "device.crt"
    meta_path = ident_dir / "device.json"

    with _LOCK:
        if key_path.is_file() and cert_path.is_file() and meta_path.is_file():
            meta = _read_json(meta_path, {})
            if isinstance(meta, dict) and valid_fingerprint(str(meta.get("fingerprint") or "")):
                return {
                    "device_id": str(meta.get("device_id") or ""),
                    "name": str(meta.get("name") or socket.gethostname() or "SiOS PC"),
                    "fingerprint": str(meta["fingerprint"]),
                    "key_path": str(key_path),
                    "cert_path": str(cert_path),
                    "cert_pem": cert_path.read_text(encoding="utf-8"),
                }

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        device_id = secrets.token_hex(8)
        device_name = (socket.gethostname() or "SiOS PC")[:48]
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"sios-{device_id}")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .sign(key, hashes.SHA256())
        )
        key_pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        cert_pem = cert.public_bytes(serialization.Encoding.PEM)
        fp = hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()

        ident_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(ident_dir, 0o700)
        _write_private_bytes(key_path, key_pem)
        _write_private_bytes(cert_path, cert_pem)
        meta = {"device_id": device_id, "name": device_name, "fingerprint": fp, "created": time.time()}
        _write_private_json(meta_path, meta)
        return {
            "device_id": device_id,
            "name": device_name,
            "fingerprint": fp,
            "key_path": str(key_path),
            "cert_path": str(cert_path),
            "cert_pem": cert_pem.decode("utf-8"),
        }


def _store_peer_cert(base: Path, fp: str, cert_pem: str) -> Path:
    peers_dir = base / PEERS_DIR
    peers_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(peers_dir, 0o700)
    target = peers_dir / f"{fp}.crt"
    _write_private_bytes(target, cert_pem.encode("utf-8"))
    return target


def _paired_fingerprints(base: Path) -> set[str]:
    from sios.core.send_to_people import load_contacts

    fps: set[str] = set()
    for c in load_contacts(base):
        dev = c.get("device")
        if isinstance(dev, dict):
            fp = str(dev.get("fingerprint") or "").strip().lower()
            if valid_fingerprint(fp):
                fps.add(fp)
    return fps


def _load_paired_peer_cadata(base: Path) -> str:
    fps = _paired_fingerprints(base)
    peers_dir = base / PEERS_DIR
    if not fps or not peers_dir.is_dir():
        return ""
    chunks: list[str] = []
    for fp in sorted(fps):
        p = peers_dir / f"{fp}.crt"
        if p.is_file() and not p.is_symlink():
            try:
                chunks.append(p.read_text(encoding="utf-8"))
            except OSError:
                continue
    return "\n".join(chunks)


def _build_server_ssl_context(base: Path) -> ssl.SSLContext:
    ident = ensure_device_identity(base)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(ident["cert_path"], ident["key_path"])
    ctx.verify_mode = ssl.CERT_OPTIONAL
    cadata = _load_paired_peer_cadata(base)
    if cadata:
        ctx.load_verify_locations(cadata=cadata)
    return ctx


# --- Inbox & discovery config ------------------------------------------------


def get_inbox_config(base_dir: Path | str | None = None) -> dict[str, Any]:
    cfg = _read_json(_base(base_dir) / INBOX_CONFIG_NAME, {})
    return dict(cfg) if isinstance(cfg, dict) else {}


def set_inbox_config(
    base_dir: Path | str | None = None,
    *,
    enabled: bool | None = None,
    port: int | None = None,
    discovery: bool | None = None,
) -> dict[str, Any]:
    base = _base(base_dir)
    with _LOCK:
        cfg = get_inbox_config(base)
        if enabled is not None:
            cfg["enabled"] = bool(enabled)
        if port is not None:
            cfg["port"] = int(port)
        else:
            cfg.setdefault("port", DEFAULT_INBOX_PORT)
        if discovery is not None:
            cfg["discovery_enabled"] = bool(discovery)
        else:
            cfg.setdefault("discovery_enabled", False)
        _write_private_json(base / INBOX_CONFIG_NAME, cfg)
        return cfg


def discovery_enabled(base_dir: Path | str | None = None) -> bool:
    return bool(get_inbox_config(base_dir).get("discovery_enabled"))


def set_discovery_enabled(enabled: bool, base_dir: Path | str | None = None) -> dict[str, Any]:
    set_inbox_config(base_dir, discovery=bool(enabled))
    if enabled:
        return {
            "ok": True,
            "enabled": True,
            "message": "Nearby device discovery is now on. Discovered PCs are never paired automatically.",
        }
    return {
        "ok": True,
        "enabled": False,
        "message": "Nearby device discovery is now off.",
    }


# --- Encrypted mutual-TLS file transfer (fail-closed) ------------------------


def _connect_tls_pinned(
    host: str,
    port: int,
    expected_fp: str,
    base: Path,
    *,
    present_client_cert: bool = True,
    timeout: float = DEVICE_TIMEOUT_S,
) -> tuple[ssl.SSLSocket | None, str]:
    if not valid_lan_host(host):
        return None, "device is not on the local network"
    if expected_fp and not valid_fingerprint(expected_fp):
        return None, "invalid pinned peer key fingerprint"
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    if present_client_cert:
        ident = ensure_device_identity(base)
        ctx.load_cert_chain(ident["cert_path"], ident["key_path"])
    try:
        raw = socket.create_connection((host, int(port)), timeout=timeout)
        ssock = ctx.wrap_socket(raw, server_hostname=None)
    except OSError as exc:
        return None, str(exc)
    peer_der = ssock.getpeercert(binary_form=True)
    if not peer_der:
        ssock.close()
        return None, "peer presented no TLS certificate"
    actual_fp = hashlib.sha256(peer_der).hexdigest()
    if expected_fp and not hmac.compare_digest(actual_fp, expected_fp.lower()):
        ssock.close()
        return None, "peer certificate fingerprint mismatch"
    return ssock, actual_fp


def _https_request_over_ssock(
    ssock: ssl.SSLSocket,
    method: str,
    path: str,
    body: bytes,
    headers: dict[str, str],
) -> tuple[int, bytes]:
    class _PreconnectedHTTPS(http.client.HTTPConnection):
        def connect(self) -> None:
            self.sock = ssock

    conn = _PreconnectedHTTPS("localhost", timeout=DEVICE_TIMEOUT_S)
    conn.sock = ssock
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        payload = resp.read()
        return int(resp.status), payload
    finally:
        conn.close()


def send_file_encrypted(
    device: dict[str, Any],
    path: str,
    base_dir: Path | str | None = None,
    *,
    filename_override: str | None = None,
) -> tuple[bool, str]:
    """Send a file to a paired SiOS peer over mutual TLS with pinned key verification.

    Fail-closed: refuses any device without a valid pinned SHA-256 fingerprint.
    Never falls back to plain HTTP.
    """
    base = _base(base_dir)
    host = str(device.get("host") or "").strip()
    port = int(device.get("port") or DEFAULT_INBOX_PORT)
    expected_fp = str(device.get("fingerprint") or "").strip().lower()
    if not valid_lan_host(host):
        return False, "device is not on the local network"
    if not valid_fingerprint(expected_fp):
        return False, "device has no verified paired key; pair with a short pairing code first"
    p = Path(path)
    try:
        data = p.read_bytes()
    except OSError as exc:
        return False, str(exc)
    if len(data) > MAX_SEND_BYTES:
        return False, "file exceeds maximum transfer size"

    ssock, fp_or_err = _connect_tls_pinned(host, port, expected_fp, base, present_client_cert=True)
    if ssock is None:
        return False, fp_or_err
    fname = filename_override if filename_override is not None else p.name
    headers = {
        "Content-Type": "application/octet-stream",
        "X-SiOS-Filename": quote(fname),
        "Content-Length": str(len(data)),
    }
    try:
        status, _resp_body = _https_request_over_ssock(ssock, "POST", "/sios-inbox", data, headers)
    except OSError as exc:
        return False, str(exc)
    return (status == 200), f"status {status}"


# --- Short-code + QR mutual pairing ------------------------------------------


def _pairing_store_path(base: Path) -> Path:
    return base / PAIRING_FILE


def _load_pairing_store(base: Path) -> dict[str, Any]:
    raw = _read_json(_pairing_store_path(base), {})
    return raw if isinstance(raw, dict) else {"host_sessions": {}, "client_sessions": {}}


def _save_pairing_store(base: Path, store: dict[str, Any]) -> None:
    now = time.time()
    for bucket in ("host_sessions", "client_sessions"):
        items = store.get(bucket)
        if isinstance(items, dict):
            store[bucket] = {
                k: v
                for k, v in items.items()
                if isinstance(v, dict) and now - float(v.get("expires", 0) or 0) < 3600
            }
    _write_private_json(_pairing_store_path(base), store)


def has_active_pairing(base_dir: Path | str | None = None) -> bool:
    base = _base(base_dir)
    store = _load_pairing_store(base)
    now = time.time()
    for sess in (store.get("host_sessions") or {}).values():
        if isinstance(sess, dict) and not sess.get("used") and now <= float(sess.get("expires", 0) or 0):
            return True
    return False


def _save_pairing_qr(base: Path, session_id: str, payload: str) -> tuple[str, str]:
    try:
        from sios.phone.pairing import render_qr_svg

        svg = render_qr_svg(payload)
        qr_dir = base / "share_qr"
        qr_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(qr_dir, 0o700)
        qr_path = qr_dir / f"pair_{session_id}.svg"
        _write_private_bytes(qr_path, svg.encode("utf-8"))
        b64 = base64.b64encode(svg.encode("utf-8")).decode("ascii")
        return str(qr_path), b64
    except Exception:  # noqa: BLE001
        return "", ""


def start_pairing(
    contact_name: str,
    base_dir: Path | str | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
    ttl_s: float = PAIRING_TTL_S,
) -> dict[str, Any]:
    """Start a single-use, expiring short-code pairing session on this PC (host side)."""
    base = _base(base_dir)
    ident = ensure_device_identity(base)
    cfg = get_inbox_config(base)
    use_host = (host or _lan_ip()).strip()
    use_port = int(port or cfg.get("port") or DEFAULT_INBOX_PORT)
    digits = f"{secrets.randbelow(1_000_000):06d}"
    pretty = format_code(digits)
    session_id = secrets.token_urlsafe(12)
    expires = time.time() + float(ttl_s)
    qr_uri = f"sios-pair://1?h={quote(use_host)}&p={use_port}&f={ident['fingerprint'][:16]}&c={digits}"
    qr_path, qr_b64 = _save_pairing_qr(base, session_id, qr_uri)

    with _LOCK:
        store = _load_pairing_store(base)
        store.setdefault("host_sessions", {})[session_id] = {
            "session_id": session_id,
            "contact_name": (contact_name or "").strip() or "Nearby PC",
            "code_hash": _code_hash(digits),
            "expires": expires,
            "used": False,
            "confirmed": False,
            "attempts": 0,
            "peer": None,
        }
        _save_pairing_store(base, store)
    try:
        from sios.core.nearby_service import ensure_nearby_service_running

        # ADR 0200: the resident service exits while idle; pairing needs the TLS inbox.
        ensure_nearby_service_running(base)
    except Exception:  # noqa: BLE001
        pass

    return {
        "ok": True,
        "session_id": session_id,
        "code": pretty,
        "expires_at": expires,
        "host": use_host,
        "port": use_port,
        "fingerprint": ident["fingerprint"],
        "qr_svg": qr_path,
        "qr_svg_b64": qr_b64,
        "message": f"Your single-use pairing code is {pretty} (expires in {int(ttl_s)}s). Confirm the same code on both PCs.",
    }


def _handle_pair_request_server(base: Path, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    digits = normalize_code(str(body.get("code") or ""))
    cert_pem = str(body.get("cert_pem") or "")
    peer_host = str(body.get("host") or "").strip()
    peer_port = int(body.get("port") or DEFAULT_INBOX_PORT)
    peer_name = str(body.get("device_name") or "Nearby PC")[:48]
    if not digits or not cert_pem:
        return 400, {"ok": False, "error": "missing_code_or_cert"}
    try:
        peer_fp = _cert_fingerprint_from_pem(cert_pem.encode("utf-8"))
    except Exception:  # noqa: BLE001
        return 400, {"ok": False, "error": "invalid_certificate"}

    now = time.time()
    given_hash = _code_hash(digits)
    with _LOCK:
        store = _load_pairing_store(base)
        sessions = store.get("host_sessions") or {}
        matched_id = ""
        for sid, sess in sessions.items():
            if not isinstance(sess, dict) or sess.get("used"):
                continue
            if now > float(sess.get("expires", 0) or 0):
                continue
            if int(sess.get("attempts", 0)) >= MAX_PAIRING_ATTEMPTS:
                sess["used"] = True
                continue
            if hmac.compare_digest(str(sess.get("code_hash") or ""), given_hash):
                matched_id = sid
                break
        if not matched_id:
            for sess in sessions.values():
                if isinstance(sess, dict) and not sess.get("used") and now <= float(sess.get("expires", 0) or 0):
                    sess["attempts"] = int(sess.get("attempts", 0)) + 1
                    if sess["attempts"] >= MAX_PAIRING_ATTEMPTS:
                        sess["used"] = True
            _save_pairing_store(base, store)
            return 403, {"ok": False, "error": "invalid_or_expired_code"}

        sess = sessions[matched_id]
        if sess.get("peer") is not None:
            return 409, {"ok": False, "error": "pairing_already_in_progress"}
        sess["peer"] = {
            "fingerprint": peer_fp,
            "cert_pem": cert_pem,
            "host": peer_host if valid_lan_host(peer_host) else "127.0.0.1",
            "port": peer_port,
            "device_name": peer_name,
        }
        _save_pairing_store(base, store)

    ident = ensure_device_identity(base)
    return 200, {
        "ok": True,
        "remote_session_id": matched_id,
        "confirm_code": format_code(digits),
        "peer_fingerprint": ident["fingerprint"],
        "peer_cert_pem": ident["cert_pem"],
        "peer_name": ident["name"],
    }


def _handle_pair_status_server(base: Path, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    sid = str(body.get("remote_session_id") or "")
    fp = str(body.get("fingerprint") or "").strip().lower()
    if not sid or not valid_fingerprint(fp):
        return 400, {"ok": False, "error": "bad_status_request"}
    with _LOCK:
        store = _load_pairing_store(base)
        sess = (store.get("host_sessions") or {}).get(sid)
        if not isinstance(sess, dict):
            return 404, {"ok": False, "error": "unknown_session"}
        peer = sess.get("peer") or {}
        if not hmac.compare_digest(str(peer.get("fingerprint") or ""), fp):
            return 403, {"ok": False, "error": "fingerprint_mismatch"}
        confirmed = bool(sess.get("confirmed"))
        return 200, {"ok": True, "confirmed": confirmed}


def _save_paired_contact(base: Path, contact_name: str, host: str, port: int, fp: str, cert_pem: str) -> dict[str, Any]:
    from sios.core.send_to_people import add_contact, find_contact, load_contacts, _save_contacts

    _store_peer_cert(base, fp, cert_pem)
    with _LOCK:
        target = find_contact(contact_name, base)
        if target is None:
            added = add_contact(contact_name, base_dir=base)
            if not added.get("ok"):
                return added
            target = find_contact(contact_name, base)
        contacts = load_contacts(base)
        for c in contacts:
            if target and c.get("name") == target.get("name"):
                c["device"] = {
                    "host": host,
                    "port": int(port),
                    "fingerprint": fp,
                    "paired_at": time.time(),
                }
                c["updated"] = time.time()
        _save_contacts(base, contacts)
    return {"ok": True, "fingerprint": fp, "contact": (target or {}).get("name", contact_name)}


def request_pairing(
    contact_name: str,
    peer_host: str,
    peer_port: int,
    code: str,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Initiator PC: connect over TLS to peer_host:peer_port and submit the short pairing code."""
    base = _base(base_dir)
    digits = normalize_code(code)
    if not digits:
        return {"ok": False, "message": "Pairing code must be 6 digits (for example 482-915)."}
    if not valid_lan_host(peer_host):
        return {"ok": False, "message": "A nearby device must be on your local network."}

    ssock, actual_fp = _connect_tls_pinned(peer_host, peer_port, "", base, present_client_cert=False)
    if ssock is None:
        return {"ok": False, "message": f"Couldn't reach that nearby SiOS device ({actual_fp})."}

    ident = ensure_device_identity(base)
    my_port = int(get_inbox_config(base).get("port") or DEFAULT_INBOX_PORT)
    req_body = json.dumps(
        {
            "code": digits,
            "cert_pem": ident["cert_pem"],
            "host": _lan_ip(),
            "port": my_port,
            "device_name": ident["name"],
        }
    ).encode("utf-8")
    try:
        status, raw = _https_request_over_ssock(
            ssock,
            "POST",
            "/sios-pair/request",
            req_body,
            {"Content-Type": "application/json", "Content-Length": str(len(req_body))},
        )
    except OSError as exc:
        return {"ok": False, "message": f"Pairing request failed ({exc})."}

    try:
        resp = json.loads(raw.decode("utf-8"))
    except ValueError:
        return {"ok": False, "message": f"Unexpected pairing response (status {status})."}
    if status != 200 or not resp.get("ok"):
        return {"ok": False, "message": f"Pairing rejected ({resp.get('error', status)})."}

    peer_cert_pem = str(resp.get("peer_cert_pem") or "")
    try:
        pem_fp = _cert_fingerprint_from_pem(peer_cert_pem.encode("utf-8"))
    except Exception:  # noqa: BLE001
        return {"ok": False, "message": "Peer sent an invalid certificate."}
    if not hmac.compare_digest(pem_fp, actual_fp):
        return {"ok": False, "message": "Peer TLS certificate did not match pairing payload."}

    local_sid = secrets.token_urlsafe(12)
    with _LOCK:
        store = _load_pairing_store(base)
        store.setdefault("client_sessions", {})[local_sid] = {
            "session_id": local_sid,
            "remote_session_id": str(resp.get("remote_session_id") or ""),
            "contact_name": contact_name.strip(),
            "code_hash": _code_hash(digits),
            "peer_host": peer_host.strip(),
            "peer_port": int(peer_port),
            "peer_fingerprint": actual_fp,
            "peer_cert_pem": peer_cert_pem,
            "expires": time.time() + PAIRING_TTL_S,
            "used": False,
        }
        _save_pairing_store(base, store)

    return {
        "ok": True,
        "session_id": local_sid,
        "confirm_code": format_code(digits),
        "peer_fingerprint": actual_fp,
        "message": f"Confirm code {format_code(digits)} on both PCs to finish pairing {contact_name.strip()}.",
    }


def confirm_pairing(session_id: str, code: str, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Host PC: confirm the short code, mark single-use session used, and pin the peer key."""
    base = _base(base_dir)
    digits = normalize_code(code)
    if not digits:
        return {"ok": False, "message": "Enter the 6-digit pairing code to confirm."}
    with _LOCK:
        store = _load_pairing_store(base)
        sess = (store.get("host_sessions") or {}).get(session_id)
        if not isinstance(sess, dict):
            return {"ok": False, "message": "No matching pairing session found."}
        if sess.get("used"):
            return {"ok": False, "message": "That pairing code was already used."}
        if time.time() > float(sess.get("expires", 0) or 0):
            sess["used"] = True
            _save_pairing_store(base, store)
            return {"ok": False, "message": "That pairing code has expired."}
        if not hmac.compare_digest(str(sess.get("code_hash") or ""), _code_hash(digits)):
            return {"ok": False, "message": "Confirmation code did not match."}
        peer = sess.get("peer")
        if not isinstance(peer, dict) or not valid_fingerprint(str(peer.get("fingerprint") or "")):
            return {"ok": False, "message": "Waiting for the other PC to enter the pairing code first."}
        sess["confirmed"] = True
        sess["used"] = True
        _save_pairing_store(base, store)

    saved = _save_paired_contact(
        base,
        str(sess.get("contact_name") or "Nearby PC"),
        str(peer["host"]),
        int(peer["port"]),
        str(peer["fingerprint"]),
        str(peer["cert_pem"]),
    )
    if not saved.get("ok"):
        return saved
    return {
        "ok": True,
        "fingerprint": peer["fingerprint"],
        "message": f"Paired {saved['contact']} with verified key {peer['fingerprint'][:12]}...",
    }


def complete_pairing(session_id: str, code: str, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Initiator PC: confirm the same short code and verify host confirmed, then pin host key."""
    base = _base(base_dir)
    digits = normalize_code(code)
    if not digits:
        return {"ok": False, "message": "Enter the 6-digit pairing code to confirm."}
    with _LOCK:
        store = _load_pairing_store(base)
        sess = (store.get("client_sessions") or {}).get(session_id)
        if not isinstance(sess, dict) or sess.get("used"):
            return {"ok": False, "message": "Pairing session is missing or already used."}
        if time.time() > float(sess.get("expires", 0) or 0):
            sess["used"] = True
            _save_pairing_store(base, store)
            return {"ok": False, "message": "Pairing session has expired."}
        if not hmac.compare_digest(str(sess.get("code_hash") or ""), _code_hash(digits)):
            return {"ok": False, "message": "Confirmation code did not match."}

    ident = ensure_device_identity(base)
    ssock, err = _connect_tls_pinned(
        str(sess["peer_host"]),
        int(sess["peer_port"]),
        str(sess["peer_fingerprint"]),
        base,
        present_client_cert=False,
    )
    if ssock is None:
        return {"ok": False, "message": f"Could not verify confirmation with peer ({err})."}
    req_body = json.dumps(
        {"remote_session_id": sess["remote_session_id"], "fingerprint": ident["fingerprint"]}
    ).encode("utf-8")
    try:
        status, raw = _https_request_over_ssock(
            ssock,
            "POST",
            "/sios-pair/status",
            req_body,
            {"Content-Type": "application/json", "Content-Length": str(len(req_body))},
        )
    except OSError as exc:
        return {"ok": False, "message": f"Confirmation check failed ({exc})."}
    try:
        resp = json.loads(raw.decode("utf-8"))
    except ValueError:
        return {"ok": False, "message": "Invalid confirmation response from peer."}
    if status != 200 or not resp.get("confirmed"):
        return {"ok": False, "message": "The other PC has not confirmed the pairing code yet."}

    with _LOCK:
        store = _load_pairing_store(base)
        if session_id in (store.get("client_sessions") or {}):
            store["client_sessions"][session_id]["used"] = True
            _save_pairing_store(base, store)

    saved = _save_paired_contact(
        base,
        str(sess["contact_name"]),
        str(sess["peer_host"]),
        int(sess["peer_port"]),
        str(sess["peer_fingerprint"]),
        str(sess["peer_cert_pem"]),
    )
    if not saved.get("ok"):
        return saved
    return {
        "ok": True,
        "fingerprint": sess["peer_fingerprint"],
        "message": f"Paired {saved['contact']} with verified key {str(sess['peer_fingerprint'])[:12]}...",
    }


# --- Mutual-TLS Inbox & Pairing Server ---------------------------------------


def _safe_received_name(raw: str) -> str:
    clean = Path(unquote(raw or "received_file").replace("\\", "/")).name
    clean = re.sub(r"[^A-Za-z0-9._ -]", "_", clean).strip(" .")
    return clean[:120] or "received_file"


def _peer_cert_fingerprint(conn: Any) -> str:
    if not isinstance(conn, ssl.SSLSocket):
        return ""
    der = conn.getpeercert(binary_form=True)
    if not der:
        return ""
    return hashlib.sha256(der).hexdigest()


class _TLSInboxHandler(BaseHTTPRequestHandler):
    base: Path
    home: Path

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401
        pass

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self, max_bytes: int = 32768) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if length <= 0 or length > max_bytes:
            return None
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (OSError, ValueError):
            return None

    def do_POST(self) -> None:  # noqa: N802
        if not valid_lan_host(self.client_address[0]):
            self.send_error(403)
            return

        if self.path == "/sios-pair/request":
            body = self._read_json_body()
            if body is None:
                self._send_json(400, {"ok": False, "error": "bad_request"})
                return
            st, resp = _handle_pair_request_server(self.base, body)
            self._send_json(st, resp)
            return

        if self.path == "/sios-pair/status":
            body = self._read_json_body()
            if body is None:
                self._send_json(400, {"ok": False, "error": "bad_request"})
                return
            st, resp = _handle_pair_status_server(self.base, body)
            self._send_json(st, resp)
            return

        if self.path != "/sios-inbox" or not bool(get_inbox_config(self.base).get("enabled")):
            self.send_error(404)
            return

        peer_fp = _peer_cert_fingerprint(self.connection)
        paired = _paired_fingerprints(self.base)
        if not peer_fp or not any(hmac.compare_digest(peer_fp, p) for p in paired):
            self.send_error(403)
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length <= 0 or length > MAX_SEND_BYTES:
            self.send_error(413)
            return
        data = self.rfile.read(length)
        folder = self.home / "Downloads" / "SiOS Received"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            name = _safe_received_name(self.headers.get("X-SiOS-Filename", ""))
            target = folder / name
            stem, suffix = target.stem, target.suffix
            n = 1
            while target.exists():
                target = folder / f"{stem} ({n}){suffix}"
                n += 1
            fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
        except OSError:
            self.send_error(500)
            return
        from sios.core.send_to_people import _log

        _log(
            self.base,
            {
                "event": "received",
                "file": target.name,
                "recipient": "",
                "channel": "device",
                "encrypted": True,
                "peer_fp_prefix": peer_fp[:12],
            },
        )
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


class _DynamicTLSHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler], base: Path) -> None:
        self._sios_base = base
        super().__init__(server_address, handler_cls)

    def get_request(self) -> tuple[Any, Any]:
        raw_sock, addr = super().get_request()
        raw_sock.settimeout(DEVICE_TIMEOUT_S)
        ctx = _build_server_ssl_context(self._sios_base)
        try:
            tls_sock = ctx.wrap_socket(raw_sock, server_side=True)
        except OSError:
            raw_sock.close()
            raise
        return tls_sock, addr


class NearbyTLSServer:
    """Thread-backed mutual-TLS server for /sios-inbox and /sios-pair/*."""

    def __init__(
        self,
        base_dir: Path | str | None = None,
        home_dir: Path | str | None = None,
        *,
        host: str = "0.0.0.0",
        port: int = DEFAULT_INBOX_PORT,
    ) -> None:
        self.base = _base(base_dir)
        self.home = _home(home_dir)
        self.host = host
        self.port = int(port)
        self._httpd: _DynamicTLSHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> int:
        ensure_device_identity(self.base)
        handler = type("TLSInboxHandler", (_TLSInboxHandler,), {"base": self.base, "home": self.home})
        self._httpd = _DynamicTLSHTTPServer((self.host, self.port), handler, self.base)
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        srv = self._httpd
        thr = self._thread
        self._httpd = None
        self._thread = None
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        if thr is not None and thr.is_alive():
            thr.join(timeout=5.0)


# --- Opt-in LAN discovery (off by default, never auto-pairs) -----------------


def send_discovery_beacon(
    base_dir: Path | str | None = None,
    *,
    target_host: str = "255.255.255.255",
    udp_port: int = DEFAULT_DISCOVERY_PORT,
    inbox_port: int | None = None,
) -> bool:
    """Emit one bounded local UDP discovery beacon (TTL=1) when discovery is enabled."""
    base = _base(base_dir)
    if not discovery_enabled(base):
        return False
    ident = ensure_device_identity(base)
    cfg = get_inbox_config(base)
    port = int(inbox_port or cfg.get("port") or DEFAULT_INBOX_PORT)
    payload = json.dumps(
        {
            "proto": "sios-nearby-1",
            "device_id": ident["device_id"],
            "name": ident["name"],
            "port": port,
            "fp_prefix": ident["fingerprint"][:12],
        }
    ).encode("utf-8")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.setsockopt(socket.IPPROTO_IP, socket.IP_TTL, 1)
            if target_host == "255.255.255.255":
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.sendto(payload, (target_host, int(udp_port)))
        return True
    except OSError:
        return False


def _avahi_discover_peers(timeout_s: float = 1.5) -> list[dict[str, Any]]:
    exe = shutil.which("avahi-browse")
    if not exe:
        return []
    try:
        proc = subprocess.run(
            [exe, "-t", "-r", "-p", "_sios-nearby._tcp"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    peers: list[dict[str, Any]] = []
    for line in (proc.stdout or "").splitlines():
        parts = line.split(";")
        if len(parts) >= 9 and parts[0] == "=" and valid_lan_host(parts[7]):
            try:
                p = int(parts[8])
            except ValueError:
                continue
            peers.append({"name": parts[3][:48], "host": parts[7], "port": p, "source": "avahi"})
    return peers[:MAX_DISCOVERED_PEERS]


class NearbyDiscovery:
    """Opt-in bounded local UDP listener for nearby SiOS PCs. Never auto-pairs."""

    def __init__(
        self,
        base_dir: Path | str | None = None,
        *,
        bind_host: str = "0.0.0.0",
        udp_port: int = DEFAULT_DISCOVERY_PORT,
        target_host: str = "255.255.255.255",
    ) -> None:
        self.base = _base(base_dir)
        self.bind_host = bind_host
        self.udp_port = int(udp_port)
        self.target_host = target_host
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._peers: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def start_listener(self) -> bool:
        if not discovery_enabled(self.base):
            return False
        ident = ensure_device_identity(self.base)
        my_id = ident["device_id"]
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(0.25)
        try:
            sock.bind((self.bind_host, self.udp_port))
        except OSError:
            sock.close()
            return False
        self._sock = sock
        self._stop.clear()

        def _loop() -> None:
            while not self._stop.is_set():
                try:
                    raw, addr = sock.recvfrom(1024)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not valid_lan_host(addr[0]):
                    continue
                try:
                    msg = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                if not isinstance(msg, dict) or msg.get("proto") != "sios-nearby-1":
                    continue
                dev_id = str(msg.get("device_id") or "")
                if not dev_id or dev_id == my_id:
                    continue
                try:
                    port = int(msg.get("port") or DEFAULT_INBOX_PORT)
                except ValueError:
                    continue
                with self._lock:
                    if len(self._peers) >= MAX_DISCOVERED_PEERS and dev_id not in self._peers:
                        continue
                    self._peers[dev_id] = {
                        "device_id": dev_id[:32],
                        "name": str(msg.get("name") or "SiOS PC")[:48],
                        "host": addr[0],
                        "port": port,
                        "fp_prefix": str(msg.get("fp_prefix") or "")[:12],
                        "seen_at": time.time(),
                        "source": "lan_udp",
                    }

        self._thread = threading.Thread(target=_loop, daemon=True)
        self._thread.start()
        return True

    def list_peers(self) -> list[dict[str, Any]]:
        if not discovery_enabled(self.base):
            return []
        now = time.time()
        with self._lock:
            self._peers = {
                k: v for k, v in self._peers.items() if now - float(v.get("seen_at", 0)) <= DISCOVERY_PEER_TTL_S
            }
            out = [dict(v) for v in self._peers.values()]
        for ap in _avahi_discover_peers(0.4):
            if not any(p.get("host") == ap["host"] and p.get("port") == ap["port"] for p in out):
                out.append(ap)
        return out[:MAX_DISCOVERED_PEERS]

    def stop(self) -> None:
        self._stop.set()
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


# --- Persistent per-user service state & systemd unit ------------------------


def read_service_state(base_dir: Path | str | None = None) -> dict[str, Any] | None:
    """Return active nearby_service state if its PID is alive, else None."""
    base = _base(base_dir)
    data = _read_json(base / SERVICE_STATE_FILE, None)
    if not isinstance(data, dict):
        return None
    pid = int(data.get("pid") or 0)
    if pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    return data


def render_user_service_unit() -> str:
    """Return the hardened systemd --user unit for the persistent nearby service."""
    return (
        "[Unit]\n"
        "Description=SiOS Nearby Encrypted Transfer and Share-Link Service\n"
        "After=default.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        "Environment=PYTHONPATH=/opt/sios/src\n"
        "ExecStart=/usr/bin/python3 -m sios.core.nearby_service\n"
        "Restart=on-failure\n"
        "RestartSec=3\n"
        "NoNewPrivileges=yes\n"
        "PrivateTmp=yes\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
