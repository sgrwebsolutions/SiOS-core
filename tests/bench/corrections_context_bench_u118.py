"""Frozen unseen bench for conversational corrections and short-term context (Upgrade 118, ADR 0192).

Frozen before implementation/tuning. Do not edit cases after the freeze hash is recorded.
Audio tools are replaced by an in-process fake runner, so host volume is never touched.
No microphone or speech engine is needed.

Usage: python3 tests/bench/corrections_context_bench_u118.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

os.environ["SIOS_LLM"] = "mock"
os.environ.setdefault("SIOS_COMFORT", "off")

CASES = [
    ("typed_correction_value", "typed: 'set volume to 50' then 'actually make it 30%' -> volume ends at 30, reply talks about 30"),
    ("voice_correction_value", "desktop voice: same correction via input_style=voice"),
    ("web_typed_correction_value", "web typed chat (BreathShellBridge.handle_chat): same correction"),
    ("web_voice_correction_value", "web voice (web_conversation.default_chat): same correction"),
    ("correction_no_duplicate", "correction does not re-run the original command; only one extra volume set"),
    ("a_bit_more_after_volume", "'a bit more' after a volume change raises the volume"),
    ("a_bit_less_after_brightness", "'a bit less' after a brightness change lowers brightness"),
    ("undo_that_restores_volume", "'undo that' after 'set volume to 50' restores the earlier volume"),
    ("never_mind_restores_volume", "'never mind' after a volume change puts the volume back"),
    ("undo_plain_still_works", "plain 'undo' keeps its existing behaviour (no regression to a crash or empty reply)"),
    ("other_one_after_open", "'open downloads' then 'no, the other one' opens a different folder (Documents)"),
    ("second_one_after_find", "'find alpha' (2 hits) then 'the second one' opens the second hit"),
    ("open_it_single_hit", "'find gamma' (1 hit) then 'open it' opens that file"),
    ("open_it_ambiguous_asks", "'find alpha' (2 hits) then 'open it' asks which one instead of guessing"),
    ("send_that_to_alex_confirms", "'find gamma' then 'send that to Alex' asks for inline confirmation and sends nothing"),
    ("same_for_other_file", "'open report_alpha.txt' then 'do the same for the other file' opens the other alpha file"),
    ("risky_correction_still_confirms", "a correction that would do something risky still asks inline"),
    ("context_cleared_on_conversation_end", "after the voice conversation stops, 'actually make it 30%' is not treated as a correction"),
    ("context_bounded_memory_only", "context is bounded and nothing about it is written to SIOS_HOME"),
    ("no_context_no_change", "'actually make it 30%' with no earlier action does not change the volume"),
]


class FakeAudio:
    def __init__(self) -> None:
        self.vol = 70
        self.bright = 80
        self.sets: list[int] = []
        self.bsets: list[int] = []
        self.opened: list[str] = []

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
        if tool == "brightnessctl":
            if "set" in cmd:
                val = cmd[-1]
                if val.endswith("%+") or val.endswith("+"):
                    self.bright = min(100, self.bright + int(val.rstrip("+").strip("%")))
                elif val.endswith("%-") or val.endswith("-"):
                    self.bright = max(0, self.bright - int(val.rstrip("-").strip("%")))
                else:
                    self.bright = int(val.strip("%"))
                self.bsets.append(self.bright)
                return 0, ""
            return 0, f"{self.bright}%"
        if tool in ("xdg-open", "gio", "nautilus"):
            self.opened.append(" ".join(cmd[1:]))
            return 0, ""
        return 1, f"{tool}: not available in bench"


AUDIO = FakeAudio()


def fresh() -> Path:
    home = Path(tempfile.mkdtemp(prefix="u118-home-"))
    os.environ["HOME"] = str(home)
    for d in ("Documents", "Downloads", "Desktop", "Pictures", "Music", "Videos"):
        (home / d).mkdir()
    (home / "Documents" / "report_alpha.txt").write_text("a", encoding="utf-8")
    (home / "Documents" / "notes_alpha.txt").write_text("b", encoding="utf-8")
    (home / "Downloads" / "gamma_report.pdf").write_text("c", encoding="utf-8")
    base = Path(tempfile.mkdtemp(prefix="u118-sios-"))
    os.environ["SIOS_HOME"] = str(base)
    AUDIO.vol, AUDIO.bright = 70, 80
    AUDIO.sets.clear()
    AUDIO.bsets.clear()
    AUDIO.opened.clear()
    return base


def typed(text: str, style: str = "text") -> dict:
    from sios.ui.native_chat import handle_native_chat

    return handle_native_chat(text, input_style=style)


def web(text: str) -> dict:
    from sios.ui.web_shell import BreathShellBridge

    bridge = BreathShellBridge(base_dir=Path(os.environ["SIOS_HOME"]))
    return bridge.handle_chat(text)


def web_voice(text: str) -> dict:
    from sios.ui.web_conversation import default_chat

    return default_chat(text, "en")


def reply_of(res: dict) -> str:
    return str((res or {}).get("reply") or "")


def opened_text() -> str:
    return " | ".join(AUDIO.opened).lower()


def main() -> int:
    from sios.core.everyday_controls import set_command_runner

    set_command_runner(AUDIO)
    results: dict[str, dict] = {}

    def case(name, fn):
        try:
            ok, detail = fn()
        except Exception as exc:  # noqa: BLE001
            ok, detail = False, {"error": repr(exc)}
        results[name] = {"ok": bool(ok), "detail": detail}

    def correction(surface):
        def fn():
            fresh()
            surface("set volume to 50")
            before = len(AUDIO.sets)
            r = surface("actually make it 30%")
            ok = AUDIO.vol == 30 and "30" in reply_of(r) and len(AUDIO.sets) == before + 1
            return ok, {"vol": AUDIO.vol, "reply": reply_of(r), "sets": list(AUDIO.sets)}
        return fn

    def no_dup():
        fresh()
        typed("set volume to 50")
        typed("actually make it 30%")
        return AUDIO.sets == [50, 30], {"sets": list(AUDIO.sets)}

    def bit_more():
        fresh()
        typed("set volume to 40")
        r = typed("a bit more")
        return AUDIO.vol > 40, {"vol": AUDIO.vol, "reply": reply_of(r)}

    def bit_less():
        fresh()
        typed("set brightness to 60")
        r = typed("a bit less")
        return AUDIO.bright < 60, {"bright": AUDIO.bright, "reply": reply_of(r)}

    def undo_that():
        fresh()
        typed("set volume to 50")
        r = typed("undo that")
        return AUDIO.vol == 70, {"vol": AUDIO.vol, "reply": reply_of(r)}

    def never_mind():
        fresh()
        typed("set volume to 50")
        r = typed("never mind")
        return AUDIO.vol == 70, {"vol": AUDIO.vol, "reply": reply_of(r)}

    def undo_plain():
        fresh()
        typed("set volume to 50")
        r = typed("undo")
        return bool(reply_of(r).strip()), {"vol": AUDIO.vol, "reply": reply_of(r), "intent": r.get("intent")}

    def other_one():
        fresh()
        typed("open downloads")
        AUDIO.opened.clear()
        r = typed("no, the other one")
        text = (opened_text() + " " + reply_of(r)).lower()
        return "documents" in text and "downloads" not in opened_text(), {"opened": list(AUDIO.opened), "reply": reply_of(r)}

    def second_one():
        fresh()
        r1 = typed("find alpha")
        AUDIO.opened.clear()
        r = typed("the second one")
        hits = re.findall(r"- (\S+alpha\.txt)", reply_of(r1))
        second = Path(hits[1]).name.lower() if len(hits) >= 2 else "?"
        text = (opened_text() + " " + reply_of(r)).lower()
        return second != "?" and second in text, {"hits": hits, "opened": list(AUDIO.opened), "reply": reply_of(r)}

    def open_it_single():
        fresh()
        typed("find gamma")
        AUDIO.opened.clear()
        r = typed("open it")
        text = (opened_text() + " " + reply_of(r)).lower()
        return "gamma_report.pdf" in text and "couldn't find" not in text, {"opened": list(AUDIO.opened), "reply": reply_of(r)}

    def open_it_amb():
        fresh()
        typed("find alpha")
        AUDIO.opened.clear()
        r = typed("open it")
        rep = reply_of(r).lower()
        return not AUDIO.opened and ("which" in rep or "report_alpha" in rep and "notes_alpha" in rep), {"opened": list(AUDIO.opened), "reply": reply_of(r)}

    def send_that():
        fresh()
        typed("find gamma")
        r = typed("send that to Alex")
        rep = reply_of(r).lower()
        data = r.get("data") if isinstance(r.get("data"), dict) else {}
        asks = ("yes" in rep and "no" in rep) or bool(r.get("pending_proposal")) or bool(data.get("pending_proposal"))
        return asks and "alex" in rep and "gamma" in rep, {"reply": reply_of(r), "pending": r.get("pending_proposal")}

    def same_other():
        fresh()
        typed("find alpha")
        typed("open report_alpha.txt")
        AUDIO.opened.clear()
        r = typed("do the same for the other file")
        return "notes_alpha.txt" in opened_text() or ("notes_alpha" in reply_of(r).lower() and "opened" in reply_of(r).lower()), {"opened": list(AUDIO.opened), "reply": reply_of(r)}

    def risky():
        fresh()
        typed("shut down")
        r = typed("actually restart instead")
        rep = reply_of(r).lower()
        asked = "restart" in rep and ("yes" in rep or "?" in rep)
        return asked, {"reply": reply_of(r), "intent": r.get("intent")}

    def cleared():
        fresh()
        from types import SimpleNamespace
        from sios.ui import live_conversation as lc

        typed("set volume to 50")
        # End the conversation through the shared stop path if a conversation object can be built.
        try:
            app = SimpleNamespace(
                _voice_cfg=SimpleNamespace(wake_word_enabled=False, enabled=False),
                _voice_visual_state="idle",
                _ram_gb=8.0,
                _wake_listener=None,
                _barge_in_stop_speaking=lambda: None,
                _set_overlay_transcript=lambda *_a: None,
                _set_voice_visual_state=lambda *_a: None,
            )
            conv = lc.LiveConversation(app, app._voice_cfg, source=SimpleNamespace(stop=lambda: None), transcribe=lambda _pcm: None)
            conv.active = True
            app._conversation = conv
            import sios.ui.live_conversation as _m
            orig = _m.refresh_ui
            _m.refresh_ui = lambda *_a, **_k: None
            try:
                conv.stop("user_end")
            finally:
                _m.refresh_ui = orig
        except Exception as exc:  # noqa: BLE001
            return False, {"error": "stop failed: " + repr(exc)}
        r = typed("actually make it 30%")
        return AUDIO.vol == 50, {"vol": AUDIO.vol, "reply": reply_of(r)}

    def bounded():
        base = fresh()
        for i in range(30):
            typed(f"set volume to {20 + i}")
        typed("find alpha")
        files = [str(p.relative_to(base)) for p in base.rglob("*") if p.is_file()]
        leaked = [f for f in files if "context" in f.lower() or "correction" in f.lower()]
        try:
            from sios.core import conversation_context as cc

            size = cc.context_size(base)
            bounded_ok = size <= 12
        except Exception:
            size = None
            bounded_ok = False
        return bounded_ok and not leaked, {"size": size, "files": files, "leaked": leaked}

    def no_context():
        fresh()
        r = typed("actually make it 30%")
        return AUDIO.vol == 70 and not AUDIO.sets, {"vol": AUDIO.vol, "sets": list(AUDIO.sets), "reply": reply_of(r)}

    case("typed_correction_value", correction(typed))
    case("voice_correction_value", correction(lambda t: typed(t, "voice")))
    case("web_typed_correction_value", correction(web))
    case("web_voice_correction_value", correction(web_voice))
    case("correction_no_duplicate", no_dup)
    case("a_bit_more_after_volume", bit_more)
    case("a_bit_less_after_brightness", bit_less)
    case("undo_that_restores_volume", undo_that)
    case("never_mind_restores_volume", never_mind)
    case("undo_plain_still_works", undo_plain)
    case("other_one_after_open", other_one)
    case("second_one_after_find", second_one)
    case("open_it_single_hit", open_it_single)
    case("open_it_ambiguous_asks", open_it_amb)
    case("send_that_to_alex_confirms", send_that)
    case("same_for_other_file", same_other)
    case("risky_correction_still_confirms", risky)
    case("context_cleared_on_conversation_end", cleared)
    case("context_bounded_memory_only", bounded)
    case("no_context_no_change", no_context)
    passed = sum(1 for v in results.values() if v["ok"])
    print(json.dumps({"passed": passed, "total": len(CASES), "results": results}, indent=1, default=str))
    return 0 if passed == len(CASES) else 1


if __name__ == "__main__":
    raise SystemExit(main())
