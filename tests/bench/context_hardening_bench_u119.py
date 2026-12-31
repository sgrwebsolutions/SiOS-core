"""Frozen unseen bench for conversation context hardening (Upgrade 119, ADR 0193).

Frozen before implementation/tuning. Do not edit cases after the freeze hash is recorded.
Audio tools are replaced by an in-process fake runner, so host volume is never touched.
No microphone or speech engine is needed. File listing order is never assumed.

Usage: python3 tests/bench/context_hardening_bench_u119.py
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

os.environ["SIOS_LLM"] = "mock"
os.environ.setdefault("SIOS_COMFORT", "off")

CASES = [
    ("no_direct_xdg_open_in_module", "conversation_context module contains no xdg-open and no subprocess launch"),
    ("router_refusal_not_bypassed", "when the normal opener refuses a referenced file, nothing is launched behind its back"),
    ("send_yes_is_real_confirmation", "'find gamma' -> 'send that to Alex' -> 'yes' is answered as the confirmation outcome"),
    ("send_voice_do_it_confirms", "spoken 'do it' after 'send that to Alex' confirms"),
    ("send_no_cancels", "'no' after 'send that to Alex' cancels and nothing is sent"),
    ("send_cancel_cancels", "'cancel' after 'send that to Alex' cancels"),
    ("send_pending_single_use", "after confirming once, a second 'yes' does not repeat the confirmation outcome"),
    ("send_pending_expires", "a 'yes' long after the question does not confirm the send"),
    ("send_duplicate_question_single_pending", "asking 'send that to Alex' twice still needs only one 'yes'"),
    ("send_honest_about_capability", "confirming a send says honestly whether SiOS can send the file"),
    ("risky_pending_keeps_priority", "'shut down' pending, then 'yes' still answers the shutdown question, not a send"),
    ("other_one_from_listing", "'list files in documents' (3 files), open one, 'no, the other one' uses the listing, not a Documents/Downloads pair"),
    ("second_one_from_listing", "'list files in documents' then 'the second one' opens the second listed file"),
    ("other_one_two_file_listing", "listing of exactly two files, open one, 'no, the other one' opens the other listed file"),
    ("shared_context_between_processes", "volume set in another process with the same SIOS_HOME, 'actually make it 30%' corrects it here"),
    ("shared_pending_between_processes", "'send that to Alex' in another process, 'yes' here answers the confirmation"),
    ("shared_file_private_mode", "any shared context file under SIOS_HOME is mode 0600"),
    ("clear_scoped_to_one_home", "clearing context for one SiOS home leaves another home's context intact"),
    ("french_correction", "'set volume to 50' then 'en fait mets 30%' -> 30"),
    ("french_undo", "'set volume to 50' then 'annule ça' restores 70"),
    ("french_open_it", "'find gamma' then 'ouvre-le' opens gamma_report.pdf"),
    ("russian_correction", "'set volume to 50' then 'вообще-то сделай 30%' -> 30"),
    ("russian_undo", "'set volume to 50' then 'отмени это' restores 70"),
    ("russian_open_it", "'find gamma' then 'открой его' opens gamma_report.pdf"),
    ("french_cancel_pending_send", "'envoie ça à Alex' asks, 'non' cancels"),
    ("russian_other_one_reference", "'найди' listing via 'find alpha', open one, 'нет, другой' resolves from results"),
]


class FakeAudio:
    def __init__(self) -> None:
        self.vol = 70
        self.sets: list[int] = []
        self.opened: list[str] = []
        self.launches: list[str] = []

    def __call__(self, cmd: list[str]) -> tuple[int, str]:
        if not cmd:
            return 1, ""
        tool = cmd[0]
        if tool == "wpctl":
            return 1, "wpctl unavailable"
        if tool == "pactl":
            if cmd[1] == "get-sink-volume":
                return 0, f"Volume: front-left: 0 / {self.vol}% / 0 dB"
            if cmd[1] == "get-sink-mute":
                return 0, "Mute: no"
            if cmd[1] == "set-sink-volume":
                arg = cmd[3]
                if arg.endswith("+"):
                    self.vol = min(100, self.vol + int(arg[:-2].strip("%")))
                elif arg.endswith("-"):
                    self.vol = max(0, self.vol - int(arg[:-2].strip("%")))
                else:
                    self.vol = int(arg.strip("%"))
                self.sets.append(self.vol)
                return 0, ""
            return 0, ""
        if tool in ("xdg-open", "gio", "nautilus", "thunar"):
            self.opened.append(" ".join(cmd[1:]))
            return 0, ""
        return 1, f"{tool}: not available in bench"


AUDIO = FakeAudio()
LAUNCHES: list[str] = []


def _install_launch_watch() -> None:
    real_popen = subprocess.Popen

    class WatchPopen(real_popen):  # type: ignore[misc,valid-type]
        def __init__(self, args, *a, **kw):
            try:
                text = " ".join(args) if isinstance(args, (list, tuple)) else str(args)
            except Exception:
                text = str(args)
            if any(t in text for t in ("xdg-open", "gio", "thunar", "nautilus", "libreoffice")):
                LAUNCHES.append(text)
            super().__init__(args, *a, **kw)

    subprocess.Popen = WatchPopen  # type: ignore[misc]


def fresh(files_docs=("report_alpha.txt", "notes_alpha.txt", "todo_beta.txt")) -> Path:
    home = Path(tempfile.mkdtemp(prefix="u119-home-"))
    os.environ["HOME"] = str(home)
    for d in ("Documents", "Downloads", "Desktop", "Pictures", "Music", "Videos"):
        (home / d).mkdir()
    for f in files_docs:
        (home / "Documents" / f).write_text("a", encoding="utf-8")
    (home / "Downloads" / "gamma_report.pdf").write_text("c", encoding="utf-8")
    base = Path(tempfile.mkdtemp(prefix="u119-sios-"))
    os.environ["SIOS_HOME"] = str(base)
    AUDIO.vol = 70
    AUDIO.sets.clear()
    AUDIO.opened.clear()
    LAUNCHES.clear()
    try:
        from sios.core import conversation_context as cc

        cc.clear_conversation_context(base)
    except Exception:
        pass
    return base


def typed(text: str, style: str = "text") -> dict:
    from sios.ui.native_chat import handle_native_chat

    return handle_native_chat(text, input_style=style)


def reply_of(res: dict) -> str:
    return str((res or {}).get("reply") or "")


def opened_text() -> str:
    return (" | ".join(AUDIO.opened) + " | " + " | ".join(LAUNCHES)).lower()


CHILD = r'''
import os, sys
sys.path.insert(0, os.environ["SIOS_SRC"])
from sios.core.everyday_controls import set_command_runner
def run(c):
    if c and c[0] == "pactl":
        if c[1] == "get-sink-volume":
            return 0, "Volume: front-left: 0 / 50%"
        if c[1] == "get-sink-mute":
            return 0, "Mute: no"
        return 0, ""
    return 1, ""
set_command_runner(run)
from sios.ui.native_chat import handle_native_chat
for t in sys.argv[1:]:
    r = handle_native_chat(t, base_dir=os.environ["SIOS_HOME"])
    print(t, "=>", str(r.get("reply"))[:120].replace("\n", " / "))
'''


def other_process(*texts: str) -> str:
    env = dict(os.environ)
    env["SIOS_SRC"] = str(ROOT / "src")
    env["PYTHONPATH"] = str(ROOT / "src")
    p = subprocess.run([sys.executable, "-c", CHILD, *texts], env=env, capture_output=True, text=True, timeout=120)
    return (p.stdout + p.stderr)[-600:]


def listing_names(reply: str) -> list[str]:
    lines = [ln.strip() for ln in reply.splitlines()]
    if not lines or not lines[0].endswith(":"):
        return []
    return [ln for ln in lines[1:] if ln and not ln.startswith("-")]


def main() -> int:
    from sios.core.everyday_controls import set_command_runner

    set_command_runner(AUDIO)
    _install_launch_watch()
    results: dict[str, dict] = {}

    def case(name, fn):
        try:
            ok, detail = fn()
        except Exception as exc:  # noqa: BLE001
            ok, detail = False, {"error": repr(exc)}
        results[name] = {"ok": bool(ok), "detail": detail}

    def no_direct():
        src = (ROOT / "src" / "sios" / "core" / "conversation_context.py").read_text(encoding="utf-8")
        return "xdg-open" not in src and "subprocess" not in src, {"xdg_open": "xdg-open" in src, "subprocess": "subprocess" in src}

    def refusal():
        fresh()
        from sios.core import conversation_context as cc

        calls: list[str] = []

        def route(cmd: str) -> dict:
            calls.append(cmd)
            return {"ok": True, "intent": "open_anything", "reply": "I couldn't find a file called that.", "data": {}}

        target = str(Path(os.environ["HOME"]) / "Downloads" / "gamma_report.pdf")
        LAUNCHES.clear()
        res = cc._open_path(target, route)
        return bool(calls) and not LAUNCHES, {"calls": calls, "launches": list(LAUNCHES), "reply": reply_of(res)}

    def send_yes():
        fresh()
        typed("find gamma")
        typed("send that to Alex")
        r = typed("yes")
        rep = reply_of(r).lower()
        generic = "tell me what you want in everyday language" in rep
        return (not generic) and ("alex" in rep or "gamma" in rep or "sent" in rep or "send" in rep), {"reply": reply_of(r), "intent": r.get("intent")}

    def send_voice_do_it():
        fresh()
        typed("find gamma")
        typed("send that to Alex", "voice")
        r = typed("do it", "voice")
        rep = reply_of(r).lower()
        return "clarify" not in rep and ("alex" in rep or "gamma" in rep or "send" in rep or "sent" in rep), {"reply": reply_of(r), "intent": r.get("intent")}

    def send_no():
        fresh()
        typed("find gamma")
        typed("send that to Alex")
        r = typed("no")
        rep = reply_of(r).lower()
        generic = "tell me what you want in everyday language" in rep
        return (not generic) and ("cancel" in rep or "won't" in rep or "not send" in rep or "nothing" in rep), {"reply": reply_of(r)}

    def send_cancel():
        fresh()
        typed("find gamma")
        typed("send that to Alex")
        r = typed("cancel")
        rep = reply_of(r).lower()
        return ("cancel" in rep or "won't" in rep or "nothing" in rep) and "clarify" not in rep, {"reply": reply_of(r), "intent": r.get("intent")}

    def single_use():
        fresh()
        typed("find gamma")
        typed("send that to Alex")
        r1 = typed("yes")
        r2 = typed("yes")
        a, b = reply_of(r1).lower(), reply_of(r2).lower()
        first_handled = "tell me what you want in everyday language" not in a
        return first_handled and a != b, {"first": reply_of(r1), "second": reply_of(r2)}

    def expires():
        fresh()
        typed("find gamma")
        typed("send that to Alex")
        real = time.time
        try:
            time.time = lambda: real() + 3600  # type: ignore[assignment]
            r = typed("yes")
        finally:
            time.time = real  # type: ignore[assignment]
        rep = reply_of(r).lower()
        confirmed = ("alex" in rep or "gamma" in rep) and "expired" not in rep and "tell me what you want" not in rep
        return not confirmed, {"reply": reply_of(r)}

    def duplicate():
        fresh()
        typed("find gamma")
        typed("send that to Alex")
        typed("send that to Alex")
        r1 = typed("yes")
        r2 = typed("yes")
        a = reply_of(r1).lower()
        return "tell me what you want in everyday language" not in a and reply_of(r1) != reply_of(r2), {"first": reply_of(r1), "second": reply_of(r2)}

    def honest():
        fresh()
        typed("find gamma")
        typed("send that to Alex")
        r = typed("yes")
        rep = reply_of(r).lower()
        honest_words = ("can't send" in rep or "cannot send" in rep or "not able to send" in rep or "no way to send" in rep
                        or "prepared" in rep or "clean copy" in rep or "bundle" in rep)
        return honest_words, {"reply": reply_of(r)}

    def risky_priority():
        fresh()
        typed("find gamma")
        typed("send that to Alex")
        typed("shut down")
        r = typed("yes")
        rep = reply_of(r).lower()
        return "shut" in rep or "power" in rep, {"reply": reply_of(r), "intent": r.get("intent")}

    def other_listing():
        fresh()
        names = listing_names(reply_of(typed("list files in documents")))
        if len(names) != 3:
            return False, {"names": names}
        typed("open " + names[0])
        AUDIO.opened.clear()
        LAUNCHES.clear()
        r = typed("no, the other one")
        rep = reply_of(r).lower()
        ref = str((r.get("data") or {}).get("resolved_reference") or "")
        text = opened_text() + " " + rep + " " + ref.lower()
        mentions = [n for n in names[1:] if n.lower() in text]
        asks = "which" in rep
        opened_docs_folder = "documents" in opened_text() and not any(n.lower() in opened_text() for n in names)
        return (asks or bool(mentions)) and not opened_docs_folder and r.get("intent") != "open_folder", {"names": names, "reply": reply_of(r), "ref": ref, "opened": list(AUDIO.opened)}

    def second_listing():
        fresh()
        names = listing_names(reply_of(typed("list files in documents")))
        if len(names) < 2:
            return False, {"names": names}
        AUDIO.opened.clear()
        LAUNCHES.clear()
        r = typed("the second one")
        ref = str((r.get("data") or {}).get("resolved_reference") or "")
        text = opened_text() + " " + reply_of(r).lower() + " " + ref.lower()
        return names[1].lower() in text, {"names": names, "reply": reply_of(r), "ref": ref}

    def other_two():
        fresh(files_docs=("report_alpha.txt", "notes_alpha.txt"))
        names = listing_names(reply_of(typed("list files in documents")))
        if len(names) != 2:
            return False, {"names": names}
        typed("open " + names[0])
        r = typed("no, the other one")
        ref = str((r.get("data") or {}).get("resolved_reference") or "")
        text = opened_text() + " " + reply_of(r).lower() + " " + ref.lower()
        return names[1].lower() in text, {"names": names, "reply": reply_of(r), "ref": ref}

    def shared_ctx():
        fresh()
        out = other_process("set volume to 50")
        AUDIO.vol = 50
        r = typed("actually make it 30%")
        return AUDIO.vol == 30, {"child": out, "vol": AUDIO.vol, "reply": reply_of(r)}

    def shared_pending():
        fresh()
        out = other_process("find gamma", "send that to Alex")
        r = typed("yes")
        rep = reply_of(r).lower()
        return "tell me what you want in everyday language" not in rep and ("alex" in rep or "gamma" in rep or "send" in rep), {"child": out, "reply": reply_of(r)}

    def private_mode():
        base = fresh()
        typed("set volume to 50")
        typed("find gamma")
        files = [p for p in base.rglob("*") if p.is_file()]
        shared = [p for p in files if "dialogue" in p.name or "recent" in p.name or "turns" in p.name]
        modes = {p.name: oct(stat.S_IMODE(p.stat().st_mode)) for p in shared}
        return bool(shared) and all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in shared), {"files": [p.name for p in files], "modes": modes}

    def scoped_clear():
        from sios.core import conversation_context as cc

        a = fresh()
        typed("set volume to 50")
        b = Path(tempfile.mkdtemp(prefix="u119-sios-b-"))
        cc.remember_turn("set volume to 40", {"intent": "everyday_control_volume", "reply": "Volume is now 40%.", "data": {"control": {"volume_pct": 40, "previous": {"volume_pct": 70}, "mutated": True}}}, base_dir=b)
        before_b = cc.context_size(b)
        os.environ["SIOS_HOME"] = str(a)
        cc.clear_conversation_context()
        after_a = cc.context_size(a)
        after_b = cc.context_size(b)
        return before_b > 0 and after_a == 0 and after_b == before_b, {"before_b": before_b, "after_a": after_a, "after_b": after_b}

    def fr_corr():
        fresh()
        typed("set volume to 50")
        r = typed("en fait mets 30%")
        return AUDIO.vol == 30, {"vol": AUDIO.vol, "reply": reply_of(r)}

    def fr_undo():
        fresh()
        typed("set volume to 50")
        r = typed("annule ça")
        return AUDIO.vol == 70, {"vol": AUDIO.vol, "reply": reply_of(r)}

    def fr_open():
        fresh()
        typed("find gamma")
        AUDIO.opened.clear()
        LAUNCHES.clear()
        r = typed("ouvre-le")
        ref = str((r.get("data") or {}).get("resolved_reference") or "")
        text = opened_text() + " " + reply_of(r).lower() + " " + ref.lower()
        return "gamma_report.pdf" in text and "which" not in reply_of(r).lower(), {"reply": reply_of(r), "ref": ref}

    def ru_corr():
        fresh()
        typed("set volume to 50")
        r = typed("вообще-то сделай 30%")
        return AUDIO.vol == 30, {"vol": AUDIO.vol, "reply": reply_of(r)}

    def ru_undo():
        fresh()
        typed("set volume to 50")
        r = typed("отмени это")
        return AUDIO.vol == 70, {"vol": AUDIO.vol, "reply": reply_of(r)}

    def ru_open():
        fresh()
        typed("find gamma")
        r = typed("открой его")
        ref = str((r.get("data") or {}).get("resolved_reference") or "")
        text = opened_text() + " " + reply_of(r).lower() + " " + ref.lower()
        return "gamma_report.pdf" in text and "which" not in reply_of(r).lower(), {"reply": reply_of(r), "ref": ref}

    def fr_cancel():
        fresh()
        typed("find gamma")
        q = typed("envoie ça à Alex")
        r = typed("non")
        rep = reply_of(r).lower()
        asked = "alex" in reply_of(q).lower()
        return asked and ("cancel" in rep or "annul" in rep or "won't" in rep or "nothing" in rep), {"question": reply_of(q), "reply": reply_of(r)}

    def ru_other():
        fresh(files_docs=("report_alpha.txt", "notes_alpha.txt"))
        found = re.findall(r"- (\S+alpha\.txt)", reply_of(typed("find alpha")))
        if len(found) != 2:
            return False, {"found": found}
        typed("open " + Path(found[0]).name)
        r = typed("нет, другой")
        ref = str((r.get("data") or {}).get("resolved_reference") or "")
        text = opened_text() + " " + reply_of(r).lower() + " " + ref.lower()
        return Path(found[1]).name.lower() in text, {"found": found, "reply": reply_of(r), "ref": ref}

    for name, fn in [
        ("no_direct_xdg_open_in_module", no_direct),
        ("router_refusal_not_bypassed", refusal),
        ("send_yes_is_real_confirmation", send_yes),
        ("send_voice_do_it_confirms", send_voice_do_it),
        ("send_no_cancels", send_no),
        ("send_cancel_cancels", send_cancel),
        ("send_pending_single_use", single_use),
        ("send_pending_expires", expires),
        ("send_duplicate_question_single_pending", duplicate),
        ("send_honest_about_capability", honest),
        ("risky_pending_keeps_priority", risky_priority),
        ("other_one_from_listing", other_listing),
        ("second_one_from_listing", second_listing),
        ("other_one_two_file_listing", other_two),
        ("shared_context_between_processes", shared_ctx),
        ("shared_pending_between_processes", shared_pending),
        ("shared_file_private_mode", private_mode),
        ("clear_scoped_to_one_home", scoped_clear),
        ("french_correction", fr_corr),
        ("french_undo", fr_undo),
        ("french_open_it", fr_open),
        ("russian_correction", ru_corr),
        ("russian_undo", ru_undo),
        ("russian_open_it", ru_open),
        ("french_cancel_pending_send", fr_cancel),
        ("russian_other_one_reference", ru_other),
    ]:
        case(name, fn)
    passed = sum(1 for v in results.values() if v["ok"])
    print(json.dumps({"passed": passed, "total": len(CASES), "results": results}, indent=1, default=str))
    return 0 if passed == len(CASES) else 1


if __name__ == "__main__":
    raise SystemExit(main())
