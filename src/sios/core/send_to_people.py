"""Send files to people, local-first (Upgrade 121, ADR 0194).

Local contacts (user-added only, private 0600 file under SIOS_HOME, no cloud sync),
and three channels chosen in this order, always after an explicit yes:

1. a nearby SiOS device on the LAN, when the contact has a paired device;
2. the user's desktop mail app (xdg-email) with the file attached, when the
   contact has an email address and a mail app is configured;
3. a one-time, expiring share link served by this PC on the local network.

Only regular files inside the six standard user folders can be sent; secret,
hidden and symlinked paths are refused with the Safe Share checks. Every send
attempt is written to a private local log that the weekly privacy receipt reads.
Programs are launched as argument lists, never through a shell.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

CONTACTS_NAME = "contacts.json"
LOG_NAME = "send_to_people_log.json"
LINKS_NAME = "share_links.json"
INBOX_CONFIG_NAME = "send_inbox.json"
MAX_CONTACTS = 200
MAX_LOG = 200
MAX_SEND_BYTES = 200 * 1024 * 1024
LINK_TTL_S = 30 * 60.0
DEFAULT_INBOX_PORT = 47821
DEVICE_TIMEOUT_S = 8.0

MailLauncher = Callable[[list[str]], tuple[int, str]]
DeviceSender = Callable[[dict[str, Any], str], tuple[bool, str]]

_MAIL_LAUNCHER: MailLauncher | None = None
_DEVICE_SENDER: DeviceSender | None = None
_LOCK = threading.RLock()
_LINK_SERVER: "_LinkServer | None" = None
_INBOX_SERVER: Any = None

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
_NAME_RE = re.compile(r"^[\w][\w .'-]{0,59}$")


def set_mail_launcher(fn: MailLauncher | None) -> None:
    """Inject a mail-app launcher (tests and probes)."""
    global _MAIL_LAUNCHER
    _MAIL_LAUNCHER = fn


def set_device_sender(fn: DeviceSender | None) -> None:
    """Inject a nearby-device sender (tests and probes)."""
    global _DEVICE_SENDER
    _DEVICE_SENDER = fn


def _base(base_dir: Path | str | None) -> Path:
    if base_dir is not None:
        return Path(base_dir)
    from sios.paths import sios_home

    return Path(sios_home())


def _home(home_dir: Path | str | None) -> Path:
    return Path(home_dir) if home_dir is not None else Path.home()


def _write_private_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False, indent=1))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_json(path: Path, default: Any) -> Any:
    try:
        if path.is_symlink() or not path.is_file():
            return default
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# --- contacts ----------------------------------------------------------------


def _contacts_path(base: Path) -> Path:
    return base / CONTACTS_NAME


def load_contacts(base_dir: Path | str | None = None) -> list[dict[str, Any]]:
    raw = _read_json(_contacts_path(_base(base_dir)), {})
    items = raw.get("contacts") if isinstance(raw, dict) else None
    return [dict(c) for c in items if isinstance(c, dict) and c.get("name")] if isinstance(items, list) else []


def _save_contacts(base: Path, contacts: list[dict[str, Any]]) -> None:
    _write_private_json(_contacts_path(base), {"version": 1, "cloud_sync": False, "contacts": contacts[:MAX_CONTACTS]})


def _norm_name(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().strip(".,!?'\"")).lower()


def find_contact(name: str, base_dir: Path | str | None = None) -> dict[str, Any] | None:
    want = _norm_name(name)
    if not want:
        return None
    contacts = load_contacts(base_dir)
    for c in contacts:
        if _norm_name(str(c.get("name"))) == want:
            return c
    first = [c for c in contacts if _norm_name(str(c.get("name"))).split(" ")[0] == want]
    return first[0] if len(first) == 1 else None


def valid_email(email: str) -> bool:
    return bool(_EMAIL_RE.match((email or "").strip()))


def _valid_lan_host(host: str) -> bool:
    try:
        ip = ipaddress.ip_address((host or "").strip())
    except ValueError:
        return bool(re.match(r"^[A-Za-z0-9-]{1,63}(?:\.local)?$", (host or "").strip()))
    return ip.is_private or ip.is_loopback or ip.is_link_local


def add_contact(
    name: str,
    email: str = "",
    *,
    device_host: str = "",
    device_port: int = DEFAULT_INBOX_PORT,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    name = re.sub(r"\s+", " ", (name or "").strip())
    if not _NAME_RE.match(name):
        return {"ok": False, "message": "Please give the contact a simple name, like Alex."}
    if email and not valid_email(email):
        return {"ok": False, "message": f"'{email}' doesn't look like an email address, so I didn't save it."}
    if device_host and not _valid_lan_host(device_host):
        return {"ok": False, "message": "A nearby device must be on your local network."}
    base = _base(base_dir)
    with _LOCK:
        contacts = load_contacts(base)
        existing = next((c for c in contacts if _norm_name(str(c.get("name"))) == _norm_name(name)), None)
        if existing is None and len(contacts) >= MAX_CONTACTS:
            return {"ok": False, "message": "Your contact list is full."}
        entry = existing if existing is not None else {"name": name, "created": time.time()}
        if email:
            entry["email"] = email.strip()
        if device_host:
            entry["device"] = {"host": device_host.strip(), "port": int(device_port or DEFAULT_INBOX_PORT)}
        entry["updated"] = time.time()
        if existing is None:
            contacts.append(entry)
        _save_contacts(base, contacts)
    bits = []
    if entry.get("email"):
        bits.append(f"email {entry['email']}")
    if entry.get("device"):
        bits.append("a paired nearby SiOS device")
    detail = (" with " + " and ".join(bits)) if bits else ""
    verb = "Updated" if existing is not None else "Saved"
    return {"ok": True, "contact": entry, "message": f"{verb} {name} as a contact{detail}. It stays on this PC only."}


def update_contact_email(name: str, email: str, base_dir: Path | str | None = None) -> dict[str, Any]:
    if not valid_email(email):
        return {"ok": False, "message": f"'{email}' doesn't look like an email address, so I didn't change anything."}
    base = _base(base_dir)
    with _LOCK:
        contacts = load_contacts(base)
        target = find_contact(name, base)
        if target is None:
            return {"ok": False, "message": f"I don't have a contact called {name}."}
        for c in contacts:
            if c.get("name") == target.get("name"):
                c["email"] = email.strip()
                c["updated"] = time.time()
        _save_contacts(base, contacts)
    return {"ok": True, "message": f"Okay, {target['name']}'s email is now {email.strip()}."}


def pair_contact_device(name: str, host: str, port: int = DEFAULT_INBOX_PORT, base_dir: Path | str | None = None) -> dict[str, Any]:
    if not _valid_lan_host(host):
        return {"ok": False, "message": "A nearby device must be on your local network."}
    base = _base(base_dir)
    with _LOCK:
        contacts = load_contacts(base)
        target = find_contact(name, base)
        if target is None:
            return {"ok": False, "message": f"I don't have a contact called {name}. Add them first."}
        for c in contacts:
            if c.get("name") == target.get("name"):
                c["device"] = {"host": host.strip(), "port": int(port or DEFAULT_INBOX_PORT)}
                c["updated"] = time.time()
        _save_contacts(base, contacts)
    return {"ok": True, "message": f"Okay, {target['name']} is paired with the nearby SiOS device at {host.strip()}."}


def remove_contact(name: str, base_dir: Path | str | None = None) -> dict[str, Any]:
    base = _base(base_dir)
    with _LOCK:
        contacts = load_contacts(base)
        target = find_contact(name, base)
        if target is None:
            return {"ok": False, "message": f"I don't have a contact called {name}."}
        kept = [c for c in contacts if c.get("name") != target.get("name")]
        _save_contacts(base, kept)
    return {"ok": True, "message": f"Removed {target['name']} from your contacts."}


def describe_contacts(base_dir: Path | str | None = None) -> str:
    contacts = load_contacts(base_dir)
    if not contacts:
        return "You have no contacts yet. Say 'add Alex as a contact, email alex@example.com' to add one."
    lines = []
    for c in contacts[:50]:
        bits = []
        if c.get("email"):
            bits.append(str(c["email"]))
        if c.get("device"):
            bits.append("paired nearby device")
        lines.append(f"- {c.get('name')}" + (f" ({', '.join(bits)})" if bits else ""))
    return "Your contacts (stored only on this PC):\n" + "\n".join(lines)


# --- file checks -------------------------------------------------------------


def check_sendable(path: str, home_dir: Path | str | None = None) -> tuple[bool, str, str]:
    """Reuse the Safe Share checks: regular file in the six user folders, no secrets, hidden files or symlinks."""
    from sios.core.safe_share import _validate_allowlisted_path

    ok, why, real = _validate_allowlisted_path(str(path or ""), home_dir=_home(home_dir), require_existing_file=True)
    if not ok or real is None:
        return False, why.replace("Safe Share", "Sending"), ""
    try:
        if real.stat().st_size > MAX_SEND_BYTES:
            return False, "Refused: that file is too large to send.", ""
    except OSError:
        return False, "Refused: could not inspect that file safely.", ""
    return True, "ok", str(real)


# --- channels ----------------------------------------------------------------


def mail_app_available() -> bool:
    if _MAIL_LAUNCHER is not None:
        probe = getattr(_MAIL_LAUNCHER, "mail_available", None)
        if callable(probe):
            return bool(probe())
        return True
    return shutil.which("xdg-email") is not None


def choose_channel(recipient: str, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Pick the first usable channel: nearby device, then desktop mail app, then one-time link."""
    contact = find_contact(recipient, base_dir)
    if contact and isinstance(contact.get("device"), dict) and contact["device"].get("host"):
        return {"channel": "device", "label": "to their nearby SiOS device", "contact": contact, "known": True}
    if contact and contact.get("email") and mail_app_available():
        return {"channel": "email", "label": "by email", "contact": contact, "known": True}
    why = ""
    if contact and contact.get("email"):
        why = "no desktop mail app is set up"
    elif contact:
        why = f"{contact.get('name')} has no email address and no paired device"
    else:
        why = f"{recipient} is not in your contacts"
    return {"channel": "link", "label": "with a one-time share link", "contact": contact, "known": contact is not None, "why": why}


def confirmation_question(path: str, recipient: str, choice: dict[str, Any]) -> str:
    name = Path(path).name
    ch = choice.get("channel")
    if ch == "device":
        how = "to their nearby SiOS device on your local network"
    elif ch == "email":
        email = str((choice.get("contact") or {}).get("email") or "")
        how = f"by email to {email}, using your mail app"
    else:
        how = "with a one-time share link on your local network"
        if choice.get("why"):
            how += f" (because {choice['why']})"
    return f"Send {name} to {recipient} {how}? yes/no"


def _launch_mail(argv: list[str]) -> tuple[int, str]:
    if _MAIL_LAUNCHER is not None:
        return _MAIL_LAUNCHER(list(argv))
    import subprocess

    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        return 126, str(exc)
    try:
        code = proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        return 0, "started"
    return int(code), ""


def _send_by_email(path: str, contact: dict[str, Any], recipient: str) -> dict[str, Any]:
    email = str(contact.get("email") or "")
    name = Path(path).name
    argv = ["xdg-email", "--attach", str(path), "--subject", name, email]
    code, out = _launch_mail(argv)
    if code != 0:
        return {"ok": False, "sent": False, "message": f"I couldn't open your mail app ({out or 'error ' + str(code)}). Nothing was sent."}
    return {
        "ok": True,
        "sent": False,
        "handed_off": True,
        "message": f"I opened your mail app with {name} attached, addressed to {recipient} <{email}>. Check it and press Send there.",
    }


def _default_device_sender(device: dict[str, Any], path: str, base_dir: Path | str | None = None) -> tuple[bool, str]:
    from sios.core.nearby_transfer import send_file_encrypted

    return send_file_encrypted(device, path, base_dir=base_dir)


def _send_to_device(path: str, contact: dict[str, Any], recipient: str, base_dir: Path | str | None = None) -> dict[str, Any]:
    device = dict(contact.get("device") or {})
    try:
        if _DEVICE_SENDER is not None:
            ok, why = _DEVICE_SENDER(device, path)
        else:
            ok, why = _default_device_sender(device, path, base_dir=base_dir)
    except Exception as exc:  # noqa: BLE001
        ok, why = False, str(exc)
    name = Path(path).name
    if not ok:
        return {"ok": False, "sent": False, "message": f"I couldn't reach {recipient}'s nearby SiOS device ({why}). Nothing was sent."}
    return {"ok": True, "sent": True, "message": f"Sent {name} to {recipient}'s nearby SiOS device on your local network."}


# --- one-time share links ----------------------------------------------------


def _lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.0.2.1", 9))
            ip = s.getsockname()[0]
        finally:
            s.close()
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    return "127.0.0.1"


def _links_path(base: Path) -> Path:
    return base / LINKS_NAME


class _ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


class _LinkServer:
    def __init__(self, base: Path, host: str = "0.0.0.0", port: int = 0) -> None:
        self.base = base
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                m = re.match(r"^/s/([A-Za-z0-9_-]{16,80})$", self.path.split("?", 1)[0])
                if not m:
                    self.send_error(404)
                    return
                status, data, fname = outer.serve_token(m.group(1))
                if status != 200:
                    self.send_response(status)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f"attachment; filename=\"{fname}\"")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = _ReusableHTTPServer((host, int(port)), Handler)
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def serve_token(self, token: str) -> tuple[int, bytes, str]:
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        with _LOCK:
            links = _read_json(_links_path(self.base), {})
            if not isinstance(links, dict):
                return 404, b"", ""
            key = next((k for k in links if hmac.compare_digest(k, digest)), None)
            if key is None:
                return 404, b"", ""
            item = links[key]
            if item.get("used"):
                return 410, b"", ""
            if time.time() > float(item.get("expires", 0) or 0):
                return 410, b"", ""
            ok, _why, real = check_sendable(str(item.get("path") or ""))
            if not ok:
                return 403, b"", ""
            try:
                data = Path(real).read_bytes()
            except OSError:
                return 404, b"", ""
            item["used"] = True
            item["used_at"] = time.time()
            _write_private_json(_links_path(self.base), links)
        _log(self.base, {"event": "link_downloaded", "file": Path(real).name, "recipient": item.get("recipient", ""), "channel": "link"})
        return 200, data, Path(real).name


def _ensure_link_server(base: Path) -> _LinkServer:
    global _LINK_SERVER
    with _LOCK:
        if _LINK_SERVER is None or _LINK_SERVER.base != base:
            if _LINK_SERVER is not None:
                try:
                    _LINK_SERVER.httpd.shutdown()
                except Exception:  # noqa: BLE001
                    pass
            _LINK_SERVER = _LinkServer(base)
        return _LINK_SERVER


def create_share_link(path: str, recipient: str, base_dir: Path | str | None = None, ttl_s: float = LINK_TTL_S) -> dict[str, Any]:
    base = _base(base_dir)
    from sios.core.nearby_transfer import read_service_state

    svc_state = read_service_state(base)
    if svc_state and int(svc_state.get("link_port") or 0) > 0:
        port = int(svc_state["link_port"])
    else:
        port = 0
    token = secrets.token_urlsafe(24)
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    with _LOCK:
        links = _read_json(_links_path(base), {})
        if not isinstance(links, dict):
            links = {}
        now = time.time()
        links = {k: v for k, v in links.items() if isinstance(v, dict) and now - float(v.get("created", 0) or 0) < 7 * 86400}
        links[digest] = {"path": str(path), "recipient": recipient, "created": now, "expires": now + float(ttl_s), "used": False}
        _write_private_json(_links_path(base), links)
    if not (svc_state and int(svc_state.get("link_port") or 0) > 0):
        # ADR 0200: the resident service exits while idle; bring it back for this link.
        try:
            from sios.core.nearby_service import ensure_nearby_service_running

            if ensure_nearby_service_running(base):
                svc_state = read_service_state(base)
        except Exception:  # noqa: BLE001
            svc_state = None
    if svc_state and int(svc_state.get("link_port") or 0) > 0:
        port = int(svc_state["link_port"])
    elif not port:
        port = _ensure_link_server(base).port
    url = f"http://{_lan_ip()}:{port}/s/{token}"
    qr = ""
    try:
        from sios.phone.pairing import render_qr_svg

        qr_dir = base / "share_qr"
        qr_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(qr_dir, 0o700)
        qr_path = qr_dir / f"{digest[:16]}.svg"
        qr_path.write_text(render_qr_svg(url), encoding="utf-8")
        os.chmod(qr_path, 0o600)
        qr = str(qr_path)
    except Exception:  # noqa: BLE001
        qr = ""
    return {"url": url, "qr_svg": qr, "expires_in_s": float(ttl_s)}


def _send_by_link(path: str, recipient: str, base: Path) -> dict[str, Any]:
    link = create_share_link(path, recipient, base)
    name = Path(path).name
    mins = int(link["expires_in_s"] // 60)
    msg = (
        f"I prepared a one-time share link for {name} for {recipient}: {link['url']} . "
        f"It works once, expires in {mins} minutes, and only works on your local network. "
        f"Give it to {recipient} yourself; nothing has been sent to them yet."
    )
    if link.get("qr_svg"):
        msg += f" A QR code for it is saved at {link['qr_svg']}."
    return {"ok": True, "sent": False, "link": link["url"], "qr_svg": link.get("qr_svg", ""), "message": msg}


# --- log and receipt ---------------------------------------------------------


def _log(base: Path, entry: dict[str, Any]) -> None:
    with _LOCK:
        p = base / LOG_NAME
        items = _read_json(p, [])
        if not isinstance(items, list):
            items = []
        rec = dict(entry)
        rec["ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        items.append(rec)
        _write_private_json(p, items[-MAX_LOG:])


def send_to_people_receipt_section(base_dir: Path | str | None = None) -> dict[str, Any]:
    base = _base(base_dir)
    items = _read_json(base / LOG_NAME, [])
    items = [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []
    by_channel: dict[str, int] = {}
    sends = []
    for i in items:
        if i.get("event") in ("sent", "handed_off", "link_created"):
            ch = str(i.get("channel") or "")
            by_channel[ch] = by_channel.get(ch, 0) + 1
            sends.append({"file": i.get("file", ""), "recipient": i.get("recipient", ""), "channel": ch, "ts": i.get("ts", "")})
    return {
        "contacts_local_only": True,
        "cloud_sync": False,
        "contacts_count": len(load_contacts(base)),
        "sends_by_channel": by_channel,
        "sends": sends[-20:],
        "refused": sum(1 for i in items if i.get("event") == "refused"),
        "failed": sum(1 for i in items if i.get("event") == "failed"),
    }


# --- confirmed send ----------------------------------------------------------


def execute_confirmed_send(item: dict[str, Any], base_dir: Path | str | None = None, home_dir: Path | str | None = None) -> dict[str, Any]:
    """Run the channel that was confirmed. Re-checks the file; never switches channel silently."""
    base = _base(base_dir)
    recipient = str(item.get("recipient") or "them")
    channel = str(item.get("channel") or "link")
    ok, why, real = check_sendable(str(item.get("path") or ""), home_dir)
    name = Path(str(item.get("path") or "")).name or "that file"
    if not ok:
        _log(base, {"event": "refused", "file": name, "recipient": recipient, "channel": channel, "reason": why})
        return {"ok": False, "sent": False, "channel": channel, "message": f"I won't send {name} to {recipient}. {why} Nothing was sent."}
    if channel == "device":
        contact = find_contact(recipient, base) or {}
        res = _send_to_device(real, contact, recipient) if contact.get("device") else {
            "ok": False, "sent": False, "message": f"{recipient} no longer has a paired nearby device. Nothing was sent."}
    elif channel == "email":
        contact = find_contact(recipient, base) or {}
        res = _send_by_email(real, contact, recipient) if contact.get("email") else {
            "ok": False, "sent": False, "message": f"{recipient} no longer has an email address saved. Nothing was sent."}
    else:
        res = _send_by_link(real, recipient, base)
    event = "failed"
    if res.get("ok"):
        event = {"device": "sent", "email": "handed_off"}.get(channel, "link_created")
    _log(base, {"event": event, "file": Path(real).name, "recipient": recipient, "channel": channel})
    try:
        from sios.privacy.ledger import record_egress

        if channel == "device" and res.get("sent"):
            record_egress("send_to_people", "nearby SiOS device (LAN)", Path(real).stat().st_size, encrypted=False,
                          reason=f"sent {Path(real).name} to {recipient} by nearby device", base_dir=base)
    except Exception:  # noqa: BLE001
        pass
    res["channel"] = channel
    return res


# --- chat commands for contacts ---------------------------------------------

_P = r"(?:please\s+|ok\s+|okay\s+)?"
_ADD_RES = [
    re.compile(r"^" + _P + r"(?:add|save)\s+([\w .'-]{1,60}?)\s+(?:as|to)\s+(?:a\s+|my\s+)?contacts?(?:\s*[,:]?\s*(?:with\s+)?(?:e-?mail|email\s+address)?\s*[:,]?\s*(\S+@\S+?))?\s*[.!?]*$", re.IGNORECASE),
    re.compile(r"^" + _P + r"(?:ajoute|ajoutez|ajouter|enregistre|enregistrez)\s+([\w .'-]{1,60}?)\s+(?:comme|aux|dans\s+(?:mes|les))\s+contacts?(?:\s*[,:]?\s*(?:avec\s+)?(?:e-?mail|courriel|adresse)?\s*[:,]?\s*(\S+@\S+?))?\s*[.!?]*$", re.IGNORECASE),
    re.compile(r"^" + _P + r"(?:добавь|добавьте|добавить|сохрани|сохраните)\s+([\w .'-]{1,60}?)\s+(?:как\s+контакт|в\s+контакты)(?:\s*[,:]?\s*(?:с\s+)?(?:email|e-mail|почта|почтой|адрес)?\s*[:,]?\s*(\S+@\S+?))?\s*[.!?]*$", re.IGNORECASE),
]
_LIST_RE = re.compile(
    r"^" + _P + r"(?:(?:list|show)(?:\s+me)?\s+(?:my\s+|all\s+)?contacts|my\s+contacts|"
    r"(?:liste|montre|affiche)(?:-moi)?\s+(?:mes\s+)?contacts|mes\s+contacts|"
    r"(?:покажи|покажите|список)\s+(?:мои\s+)?контакты|мои\s+контакты)\s*[.!?]*$",
    re.IGNORECASE,
)
_REMOVE_RES = [
    re.compile(r"^" + _P + r"(?:remove|delete)\s+(?:contact\s+)?([\w .'-]{1,60}?)\s+from\s+(?:my\s+|the\s+)?contacts\s*[.!?]*$", re.IGNORECASE),
    re.compile(r"^" + _P + r"(?:remove|delete)\s+contact\s+([\w .'-]{1,60}?)\s*[.!?]*$", re.IGNORECASE),
    re.compile(r"^" + _P + r"(?:supprime|supprimez|retire|enleve|enlève)\s+([\w .'-]{1,60}?)\s+(?:de\s+|des\s+)(?:mes\s+|les\s+)?contacts\s*[.!?]*$", re.IGNORECASE),
    re.compile(r"^" + _P + r"(?:удали|удалите|удалить|убери)\s+([\w .'-]{1,60}?)\s+из\s+(?:моих\s+)?контактов\s*[.!?]*$", re.IGNORECASE),
]
_EDIT_RES = [
    re.compile(r"^" + _P + r"(?:change|update|set)\s+([\w .'-]{1,60}?)(?:'s|’s)?\s+(?:e-?mail)(?:\s+address)?\s+to\s+(\S+?)\s*[.!?]*$", re.IGNORECASE),
    re.compile(r"^" + _P + r"(?:change|modifie|modifiez)\s+(?:l'e-?mail|l’e-mail|le\s+courriel|l'adresse)\s+(?:de\s+|d')([\w .'-]{1,60}?)\s+(?:en|à|a|pour)\s+(\S+?)\s*[.!?]*$", re.IGNORECASE),
    re.compile(r"^" + _P + r"(?:измени|измените|поменяй)\s+(?:email|почту|адрес)\s+([\w .'-]{1,60}?)\s+на\s+(\S+?)\s*[.!?]*$", re.IGNORECASE),
]
_PAIR_RE = re.compile(
    r"^" + _P + r"(?:pair|link)\s+([\w .'-]{1,60}?)\s+with\s+(?:a\s+|their\s+|the\s+)?nearby\s+(?:sios\s+)?device\s+([\w.:-]{1,80})(?:\s+port\s+(\d{1,5}))?\s*[.!?]*$",
    re.IGNORECASE,
)


def _clean_email(raw: str | None) -> str:
    return (raw or "").strip().rstrip(".,;")


def handle_contacts_command(text: str, base_dir: Path | str | None = None) -> dict[str, Any] | None:
    """Handle add/list/edit/remove/pair contact requests (EN/FR/RU). Returns None if unrelated."""
    raw = (text or "").strip()
    low = raw.lower()
    if not raw or len(raw) > 200 or not any(
        k in low
        for k in ("contact", "контакт", "email", "почт", "nearby", "receiving files", "recevoir", "принима", "pairing", "jumelage", "сопряж", "discovery")
    ):
        return None
    base = _base(base_dir)
    res: dict[str, Any] | None = None
    intent = "contacts"
    for pat in _ADD_RES:
        m = pat.match(raw)
        if m:
            res = add_contact(m.group(1), _clean_email(m.group(2)), base_dir=base)
            intent = "contacts_add"
            break
    if res is None and _LIST_RE.match(raw):
        res = {"ok": True, "message": describe_contacts(base)}
        intent = "contacts_list"
    if res is None:
        for pat in _REMOVE_RES:
            m = pat.match(raw)
            if m:
                res = remove_contact(m.group(1), base)
                intent = "contacts_remove"
                break
    if res is None:
        for pat in _EDIT_RES:
            m = pat.match(raw)
            if m:
                res = update_contact_email(m.group(1), _clean_email(m.group(2)), base)
                intent = "contacts_edit"
                break
    if res is None:
        m = _PAIR_RE.match(raw)
        if m:
            res = pair_contact_device(m.group(1), m.group(2), int(m.group(3) or DEFAULT_INBOX_PORT), base)
            intent = "contacts_pair"
    if res is None and _RECEIVE_ON_RE.match(raw):
        res = set_inbox_enabled(True, base)
        intent = "contacts_receive_on"
    if res is None and _RECEIVE_OFF_RE.match(raw):
        res = set_inbox_enabled(False, base)
        intent = "contacts_receive_off"
    if res is None and _PAIR_CODE_RE.match(raw):
        from sios.core.nearby_transfer import start_pairing

        res = start_pairing("Nearby PC", base_dir=base)
        intent = "contacts_pairing_code"
    if res is None and _DISC_ON_RE.match(raw):
        from sios.core.nearby_transfer import set_discovery_enabled

        res = set_discovery_enabled(True, base)
        intent = "contacts_discovery_on"
    if res is None and _DISC_OFF_RE.match(raw):
        from sios.core.nearby_transfer import set_discovery_enabled

        res = set_discovery_enabled(False, base)
        intent = "contacts_discovery_off"
    if res is None:
        return None
    return {
        "ok": True,
        "action": "reply",
        "intent": intent,
        "reply": str(res.get("message") or ""),
        "data": {"contacts_command": True, "ok": bool(res.get("ok")), "local_only": True},
        "handled_by": "send_to_people",
        "pending_proposal": False,
    }


def contacts_api(base_dir: Path | str | None, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Control Center contacts, pairing, discovery and inbox controls. Local only."""
    from sios.core.nearby_transfer import (
        complete_pairing,
        confirm_pairing,
        discovery_enabled,
        ensure_device_identity,
        request_pairing,
        set_discovery_enabled,
        start_pairing,
    )

    base = _base(base_dir)
    action = str((data or {}).get("action") or "list").strip().lower()
    name = str((data or {}).get("name") or "").strip()
    extra: dict[str, Any] = {}
    if action == "list":
        res: dict[str, Any] = {"ok": True, "message": "Contacts loaded. They stay on this PC only."}
    elif action == "save":
        email = _clean_email(str((data or {}).get("email") or ""))
        host = str((data or {}).get("device_host") or "").strip()
        res = add_contact(name, email, device_host=host, base_dir=base)
    elif action == "remove":
        res = remove_contact(name, base)
    elif action == "start_pairing":
        res = start_pairing(name or "Nearby PC", base_dir=base)
        extra = {k: res.get(k) for k in ("session_id", "code", "qr_svg_b64", "host", "port", "fingerprint")}
    elif action == "request_pairing":
        res = request_pairing(
            name or "Nearby PC",
            str((data or {}).get("peer_host") or ""),
            int((data or {}).get("peer_port") or DEFAULT_INBOX_PORT),
            str((data or {}).get("code") or ""),
            base_dir=base,
        )
        extra = {k: res.get(k) for k in ("session_id", "confirm_code", "peer_fingerprint")}
    elif action == "confirm_pairing":
        res = confirm_pairing(str((data or {}).get("session_id") or ""), str((data or {}).get("code") or ""), base_dir=base)
    elif action == "complete_pairing":
        res = complete_pairing(str((data or {}).get("session_id") or ""), str((data or {}).get("code") or ""), base_dir=base)
    elif action == "discovery_toggle":
        res = set_discovery_enabled(bool((data or {}).get("enabled")), base_dir=base)
    elif action == "inbox_toggle":
        res = set_inbox_enabled(bool((data or {}).get("enabled")), base_dir=base)
    else:
        return 400, {"ok": False, "error": "unknown_action", "contacts": load_contacts(base)}
    contacts = [
        {"name": c.get("name"), "email": c.get("email", ""), "device": c.get("device") or None}
        for c in load_contacts(base)
    ]
    ident = ensure_device_identity(base)
    payload: dict[str, Any] = {
        "ok": bool(res.get("ok")),
        "message": res.get("message", ""),
        "contacts": contacts,
        "local_only": True,
        "inbox_enabled": inbox_enabled(base),
        "discovery_enabled": discovery_enabled(base),
        "device_fingerprint": ident["fingerprint"][:16],
    }
    payload.update(extra)
    return (200 if res.get("ok") else 400), payload



# --- receiving from a nearby SiOS device ------------------------------------


def _inbox_config(base: Path) -> dict[str, Any]:
    cfg = _read_json(base / INBOX_CONFIG_NAME, {})
    return cfg if isinstance(cfg, dict) else {}


def inbox_enabled(base_dir: Path | str | None = None) -> bool:
    return bool(_inbox_config(_base(base_dir)).get("enabled"))


def set_inbox_enabled(enabled: bool, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Turn receiving files from nearby SiOS devices on or off (off by default)."""
    base = _base(base_dir)
    cfg = _inbox_config(base)
    cfg["enabled"] = bool(enabled)
    cfg.setdefault("port", DEFAULT_INBOX_PORT)
    _write_private_json(base / INBOX_CONFIG_NAME, cfg)
    if enabled:
        try:
            from sios.core.nearby_service import ensure_nearby_service_running

            ensure_nearby_service_running(base)
        except Exception:  # noqa: BLE001
            pass
        ok, msg = start_inbox_server(base)
        if not ok:
            return {"ok": False, "message": msg}
        return {"ok": True, "message": "Okay, this PC can now receive files from nearby SiOS devices on your local network, into Downloads/SiOS Received."}
    stop_inbox_server()
    return {"ok": True, "message": "Okay, this PC no longer receives files from nearby SiOS devices."}


def start_inbox_server(base_dir: Path | str | None = None, home_dir: Path | str | None = None) -> tuple[bool, str]:
    """Start the encrypted mutual-TLS nearby inbox server."""
    global _INBOX_SERVER
    from sios.core.nearby_transfer import NearbyTLSServer

    base = _base(base_dir)
    with _LOCK:
        if _INBOX_SERVER is not None:
            return True, "already running"
        raw_port = _inbox_config(base).get("port")
        port = DEFAULT_INBOX_PORT if raw_port is None else int(raw_port)
        srv = NearbyTLSServer(base, _home(home_dir), host="0.0.0.0", port=port)
        try:
            srv.start()
        except OSError as exc:
            return False, f"I couldn't start receiving files ({exc})."
        _INBOX_SERVER = srv
    return True, "started"


def get_inbox_server_port() -> int | None:
    with _LOCK:
        return _INBOX_SERVER.port if _INBOX_SERVER is not None else None


def stop_inbox_server() -> None:
    global _INBOX_SERVER
    with _LOCK:
        srv = _INBOX_SERVER
        _INBOX_SERVER = None
    if srv is not None:
        srv.stop()


def ensure_inbox_if_enabled(base_dir: Path | str | None = None) -> None:
    if inbox_enabled(base_dir) and _INBOX_SERVER is None:
        start_inbox_server(base_dir)


_PAIR_CODE_RE = re.compile(
    r"^(?:please\s+)?(?:show\s+(?:my\s+)?pairing\s+code|pair\s+a\s+nearby\s+(?:sios\s+)?device|"
    r"start\s+nearby\s+pairing|montre\s+mon\s+code\s+de\s+jumelage|покажи\s+код\s+сопряжения)\s*[.!?]*$",
    re.IGNORECASE,
)
_DISC_ON_RE = re.compile(
    r"^(?:please\s+)?(?:turn\s+on|enable|start)\s+nearby\s+(?:device\s+)?discovery\s*[.!?]*$",
    re.IGNORECASE,
)
_DISC_OFF_RE = re.compile(
    r"^(?:please\s+)?(?:turn\s+off|disable|stop)\s+nearby\s+(?:device\s+)?discovery\s*[.!?]*$",
    re.IGNORECASE,
)


_RECEIVE_ON_RE = re.compile(
    r"^(?:please\s+)?(?:start\s+receiving\s+files(?:\s+from\s+nearby\s+(?:sios\s+)?devices)?|"
    r"allow\s+(?:nearby\s+)?(?:sios\s+)?devices\s+to\s+send\s+me\s+files|"
    r"commence\s+à\s+recevoir\s+des\s+fichiers|принимай\s+файлы(?:\s+от\s+соседних\s+устройств)?)\s*[.!?]*$",
    re.IGNORECASE,
)
_RECEIVE_OFF_RE = re.compile(
    r"^(?:please\s+)?(?:stop\s+receiving\s+files(?:\s+from\s+nearby\s+(?:sios\s+)?devices)?|"
    r"arrête\s+de\s+recevoir\s+des\s+fichiers|перестань\s+принимать\s+файлы)\s*[.!?]*$",
    re.IGNORECASE,
)
