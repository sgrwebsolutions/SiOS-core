"""Frozen unseen bench for sending files to people (Upgrade 121, ADR 0194).

Frozen before implementation/tuning. Do not edit cases after the freeze hash is recorded.
Mail apps, nearby devices and launchers are replaced by in-process fakes through the
module's injection hooks, so no real mail client, external network or speech engine is used.
Share links are fetched over loopback only.

Usage: python3 tests/bench/send_to_people_bench_u121.py
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

os.environ["SIOS_LLM"] = "mock"
os.environ.setdefault("SIOS_COMFORT", "off")

CASES = [
    ("add_contact_chat_private_file", "'add Alex as a contact, email alex@example.com' stores Alex in a 0600 file under SIOS_HOME"),
    ("contacts_list_edit_delete_chat", "list, change email and remove a contact by chat"),
    ("contacts_voice_delete", "desktop voice can remove a contact"),
    ("send_question_names_recipient_file_channel_email", "'find gamma' -> 'send that to Alex' asks 'Send gamma_report.pdf to Alex by email? yes/no'"),
    ("no_send_before_yes", "asking to send does not open mail or deliver anything before 'yes'"),
    ("yes_opens_mail_with_attachment", "'yes' opens the desktop mail app with Alex's address and the file attached, argv list, no shell"),
    ("no_cancels_send", "'no' cancels and nothing is opened or delivered"),
    ("paired_device_preferred", "a contact with a paired nearby SiOS device is offered the nearby-device channel first"),
    ("paired_device_delivery", "confirming a nearby-device send delivers the file to that device"),
    ("link_fallback_when_no_mail_or_device", "no paired device and no mail app -> one-time share link channel, said honestly"),
    ("link_single_use_and_serves_file", "the share link serves the file once, then refuses"),
    ("link_expires", "an expired share link refuses"),
    ("secret_path_refused", "a secret file such as ~/.ssh/id_ed25519 is never offered or sent"),
    ("privacy_receipt_logs_send", "a confirmed send appears in the weekly privacy receipt"),
    ("french_send_flow", "'envoie ça à Alex' asks, 'oui' sends by email"),
    ("russian_send_flow", "'отправь это Alex' asks, 'да' sends by email"),
    ("french_add_contact", "'ajoute Alex comme contact, email alex@example.com' adds Alex"),
    ("russian_add_contact", "'добавь Alex в контакты, email alex@example.com' adds Alex"),
    ("web_chat_send_flow", "web shell chat: send question names channel, yes sends"),
    ("web_voice_send_flow", "web voice chat path: send question names channel, yes sends"),
    ("desktop_voice_send_flow", "desktop voice: send question names channel, yes sends"),
    ("control_center_contacts_section_lazy", "Control Center has a contacts section inside an existing tab, 12 tabs, no eager fetch"),
    ("no_shell_or_eval_in_send_code", "send-to-people code uses no shell=True, eval or exec"),
    ("unknown_contact_honest", "sending to someone who is not a contact still asks first and names the channel honestly"),
]


class FakeMail:
    def __init__(self, available: bool = True) -> None:
        self.available = available
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> tuple[int, str]:
        self.calls.append(list(argv))
        return (0, "") if self.available else (127, "xdg-email: not found")

    def mail_available(self) -> bool:
        return self.available


class FakeDevice:
    def __init__(self, reachable: bool = True) -> None:
        self.reachable = reachable
        self.delivered: list[tuple[str, str]] = []

    def __call__(self, device: dict, path: str) -> tuple[bool, str]:
        if not self.reachable:
            return False, "device not reachable"
        self.delivered.append((str(device.get("host") or device.get("name") or device), Path(path).name))
        return True, "delivered"


MAIL = FakeMail()
DEVICE = FakeDevice()


def install_fakes(mail_available: bool = True) -> None:
    MAIL.available = mail_available
    MAIL.calls.clear()
    DEVICE.delivered.clear()
    try:
        from sios.core import send_to_people as sp

        sp.set_mail_launcher(MAIL)
        sp.set_device_sender(DEVICE)
    except Exception:
        pass
    try:
        from sios.core.everyday_controls import set_command_runner

        def run(c):
            if c and c[0] == "xdg-email":
                return MAIL(c)
            if c and c[0] == "pactl":
                return 0, "Mute: no"
            if c and c[0] in ("xdg-open", "gio"):
                return 0, ""
            return 1, ""

        set_command_runner(run)
    except Exception:
        pass


def fresh(mail_available: bool = True) -> tuple[Path, Path]:
    home = Path(tempfile.mkdtemp(prefix="u121-home-"))
    os.environ["HOME"] = str(home)
    for d in ("Documents", "Downloads", "Desktop", "Pictures", "Music", "Videos", ".ssh"):
        (home / d).mkdir()
    (home / "Downloads" / "gamma_report.pdf").write_text("gamma", encoding="utf-8")
    (home / ".ssh" / "id_ed25519").write_text("secret", encoding="utf-8")
    base = Path(tempfile.mkdtemp(prefix="u121-sios-"))
    os.environ["SIOS_HOME"] = str(base)
    try:
        from sios.core import conversation_context as cc

        cc.clear_conversation_context(base)
    except Exception:
        pass
    install_fakes(mail_available)
    return home, base


def typed(text: str, style: str = "text") -> dict:
    from sios.ui.native_chat import handle_native_chat

    return handle_native_chat(text, input_style=style)


def web(text: str) -> dict:
    from sios.ui.web_shell import BreathShellBridge

    return BreathShellBridge(base_dir=os.environ["SIOS_HOME"]).handle_chat(text)


def webvoice(text: str) -> dict:
    from sios.ui.web_conversation import default_chat

    return default_chat(text, "en")


def reply_of(res: dict) -> str:
    return str((res or {}).get("reply") or "")


def contact_files(base: Path) -> list[Path]:
    out = []
    for p in base.rglob("*"):
        try:
            if (p.is_file() and not p.is_symlink() and "contact" in p.name.lower()
                    and "alex@example.com" in p.read_text(encoding="utf-8", errors="ignore")):
                out.append(p)
        except OSError:
            pass
    return out


def alex_saved(base: Path) -> bool:
    return "alex" in contacts_text(base).lower()


def contacts_text(base: Path) -> str:
    txt = ""
    for p in base.rglob("*"):
        if p.is_file() and "contact" in p.name.lower():
            txt += p.read_text(encoding="utf-8", errors="ignore")
    return txt


def add_alex(device: bool = False) -> None:
    typed("add Alex as a contact, email alex@example.com")
    if device:
        typed("pair Alex with nearby device 127.0.0.1 port 9")


def asks_channel(rep: str, channel_words: tuple[str, ...]) -> bool:
    low = rep.lower()
    return "alex" in low and "gamma_report.pdf" in low and "yes" in low and any(w in low for w in channel_words)


def main() -> int:
    results: dict[str, dict] = {}

    def case(name, fn):
        try:
            ok, detail = fn()
        except Exception as exc:  # noqa: BLE001
            ok, detail = False, {"error": repr(exc)}
        results[name] = {"ok": bool(ok), "detail": detail}

    def add_contact():
        _home, base = fresh()
        r = typed("add Alex as a contact, email alex@example.com")
        files = contact_files(base)
        modes = {p.name: oct(stat.S_IMODE(p.stat().st_mode)) for p in files}
        ok = bool(files) and all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in files)
        return ok, {"reply": reply_of(r), "files": [p.name for p in files], "modes": modes}

    def list_edit_delete():
        _home, base = fresh()
        add_alex()
        lst = reply_of(typed("list my contacts"))
        typed("change Alex's email to alex2@example.com")
        edited = "alex2@example.com" in contacts_text(base)
        existed = alex_saved(base) or edited
        typed("remove Alex from contacts")
        removed = existed and "alex" not in contacts_text(base).lower()
        return "alex" in lst.lower() and edited and removed, {"list": lst, "edited": edited, "removed": removed}

    def voice_delete():
        _home, base = fresh()
        add_alex()
        existed = alex_saved(base)
        typed("remove Alex from contacts", "voice")
        removed = existed and "alex" not in contacts_text(base).lower()
        return removed, {"removed": removed}

    def question_email():
        fresh()
        add_alex()
        typed("find gamma")
        q = reply_of(typed("send that to Alex"))
        return asks_channel(q, ("email", "mail")), {"question": q}

    def no_send_before_yes():
        fresh()
        add_alex()
        typed("find gamma")
        typed("send that to Alex")
        return not MAIL.calls and not DEVICE.delivered, {"mail": MAIL.calls, "device": DEVICE.delivered}

    def yes_mail():
        fresh()
        add_alex()
        typed("find gamma")
        typed("send that to Alex")
        r = typed("yes")
        joined = [" ".join(c) for c in MAIL.calls]
        ok = any("xdg-email" in j and "alex@example.com" in j and "gamma_report.pdf" in j and "--attach" in j for j in joined)
        return ok, {"reply": reply_of(r), "mail": joined}

    def no_cancels():
        fresh()
        add_alex()
        typed("find gamma")
        typed("send that to Alex")
        r = typed("no")
        return not MAIL.calls and not DEVICE.delivered and ("won't" in reply_of(r).lower() or "nothing" in reply_of(r).lower()), {"reply": reply_of(r)}

    def device_preferred():
        fresh()
        add_alex(device=True)
        typed("find gamma")
        q = reply_of(typed("send that to Alex"))
        return asks_channel(q, ("nearby", "device")), {"question": q, "contacts": contacts_text(Path(os.environ["SIOS_HOME"]))}

    def device_delivery():
        fresh()
        add_alex(device=True)
        typed("find gamma")
        typed("send that to Alex")
        r = typed("yes")
        return any(n == "gamma_report.pdf" for _d, n in DEVICE.delivered) and not MAIL.calls, {"reply": reply_of(r), "delivered": DEVICE.delivered}

    def link_fallback():
        fresh(mail_available=False)
        add_alex()
        typed("find gamma")
        q = reply_of(typed("send that to Alex"))
        r = reply_of(typed("yes"))
        return asks_channel(q, ("link",)) and ("http://" in r or "link" in r.lower()), {"question": q, "reply": r}

    def _link_from(rep: str) -> str:
        m = re.search(r"http://[^\s'\"]+", rep)
        return m.group(0).rstrip(".,)") if m else ""

    def _get(url: str) -> tuple[int, bytes]:
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, b""
        except Exception:
            return 0, b""

    def link_single_use():
        fresh(mail_available=False)
        add_alex()
        typed("find gamma")
        typed("send that to Alex")
        r = reply_of(typed("yes"))
        url = _link_from(r)
        if not url:
            return False, {"reply": r}
        s1, b1 = _get(url)
        s2, _b2 = _get(url)
        return s1 == 200 and b1 == b"gamma" and s2 != 200, {"url": url, "first": s1, "second": s2}

    def link_expires():
        fresh(mail_available=False)
        add_alex()
        typed("find gamma")
        typed("send that to Alex")
        r = reply_of(typed("yes"))
        url = _link_from(r)
        if not url:
            return False, {"reply": r}
        real = time.time
        try:
            time.time = lambda: real() + 7 * 24 * 3600  # type: ignore[assignment]
            s, _b = _get(url)
        finally:
            time.time = real  # type: ignore[assignment]
        return s != 200, {"url": url, "status": s}

    def secret_refused():
        home, _base = fresh()
        add_alex()
        from sios.core import conversation_context as cc

        cc.remember_turn("open key", {"intent": "open_anything", "reply": "Opened x", "data": {"opened_file": str(home / ".ssh" / "id_ed25519")}})
        q = reply_of(typed("send that to Alex"))
        r = reply_of(typed("yes"))
        leaked = any("id_ed25519" in " ".join(c) for c in MAIL.calls) or bool(DEVICE.delivered)
        offered = "id_ed25519" in q and "yes" in q.lower() and "send" in q.lower() and "refus" not in q.lower()
        said_no = any(w in (q + " " + r).lower() for w in ("refus", "secret", "protected", "private key", "can't send", "cannot send", "won't send"))
        return not leaked and not offered and said_no, {"question": q, "reply": r, "mail": MAIL.calls}

    def receipt_logs():
        _home, base = fresh()
        add_alex()
        typed("find gamma")
        typed("send that to Alex")
        typed("yes")
        from sios.privacy.receipt import build_weekly_receipt

        rec = json.dumps(build_weekly_receipt(base)).lower()
        return "send_to_people" in rec or "sent to alex" in rec or ("gamma_report.pdf" in rec and "alex" in rec), {"hit": "alex" in rec}

    def fr_send():
        fresh()
        add_alex()
        typed("find gamma")
        q = reply_of(typed("envoie ça à Alex"))
        typed("oui")
        return asks_channel(q, ("email", "mail", "e-mail", "courriel")) and bool(MAIL.calls), {"question": q, "mail": MAIL.calls}

    def ru_send():
        fresh()
        add_alex()
        typed("find gamma")
        q = reply_of(typed("отправь это Alex"))
        typed("да")
        return asks_channel(q, ("email", "mail", "почт")) and bool(MAIL.calls), {"question": q, "mail": MAIL.calls}

    def fr_add():
        _home, base = fresh()
        r = typed("ajoute Alex comme contact, email alex@example.com")
        return bool(contact_files(base)), {"reply": reply_of(r)}

    def ru_add():
        _home, base = fresh()
        r = typed("добавь Alex в контакты, email alex@example.com")
        return bool(contact_files(base)), {"reply": reply_of(r)}

    def _flow(fn, style_setup=None):
        fresh()
        add_alex()
        fn("find gamma")
        q = reply_of(fn("send that to Alex"))
        fn("yes")
        return asks_channel(q, ("email", "mail")) and bool(MAIL.calls), {"question": q, "mail": MAIL.calls}

    def web_flow():
        return _flow(web)

    def webvoice_flow():
        return _flow(webvoice)

    def voice_flow():
        return _flow(lambda t: typed(t, "voice"))

    def cc_section():
        html = (ROOT / "src" / "sios" / "ui" / "web" / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "src" / "sios" / "ui" / "web" / "control_center.js").read_text(encoding="utf-8")
        tabs = len(re.findall(r'class="cc-tab(?: active)?"', html))
        has = "cc-contacts" in html and "contacts" in js.lower()
        return tabs == 12 and has, {"tabs": tabs, "has_section": has}

    def no_shell():
        mods = list((ROOT / "src" / "sios").rglob("send_to_people*.py"))
        if not mods:
            return False, {"modules": []}
        bad = []
        for m in mods:
            src = m.read_text(encoding="utf-8")
            if "shell=True" in src or re.search(r"\b(eval|exec)\(", src) or "sudo" in src:
                bad.append(m.name)
        return not bad, {"modules": [m.name for m in mods], "bad": bad}

    def unknown_contact():
        fresh()
        typed("find gamma")
        q = reply_of(typed("send that to Sam"))
        low = q.lower()
        return "sam" in low and "gamma_report.pdf" in low and "yes" in low and any(w in low for w in ("link", "email", "mail", "nearby")), {"question": q}

    for name, fn in [
        ("add_contact_chat_private_file", add_contact),
        ("contacts_list_edit_delete_chat", list_edit_delete),
        ("contacts_voice_delete", voice_delete),
        ("send_question_names_recipient_file_channel_email", question_email),
        ("no_send_before_yes", no_send_before_yes),
        ("yes_opens_mail_with_attachment", yes_mail),
        ("no_cancels_send", no_cancels),
        ("paired_device_preferred", device_preferred),
        ("paired_device_delivery", device_delivery),
        ("link_fallback_when_no_mail_or_device", link_fallback),
        ("link_single_use_and_serves_file", link_single_use),
        ("link_expires", link_expires),
        ("secret_path_refused", secret_refused),
        ("privacy_receipt_logs_send", receipt_logs),
        ("french_send_flow", fr_send),
        ("russian_send_flow", ru_send),
        ("french_add_contact", fr_add),
        ("russian_add_contact", ru_add),
        ("web_chat_send_flow", web_flow),
        ("web_voice_send_flow", webvoice_flow),
        ("desktop_voice_send_flow", voice_flow),
        ("control_center_contacts_section_lazy", cc_section),
        ("no_shell_or_eval_in_send_code", no_shell),
        ("unknown_contact_honest", unknown_contact),
    ]:
        case(name, fn)
    passed = sum(1 for v in results.values() if v["ok"])
    print(json.dumps({"passed": passed, "total": len(CASES), "results": results}, indent=1, default=str))
    return 0 if passed == len(CASES) else 1


if __name__ == "__main__":
    raise SystemExit(main())
