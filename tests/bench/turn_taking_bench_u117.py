"""Frozen unseen bench for conversation turn-taking polish (Upgrade 117, ADR 0191).

Frozen before implementation/tuning. Do not edit cases after the freeze hash is recorded.
Uses a fake mic (synthetic 16 kHz PCM) and scripted transcribers; no real microphone or
speech engine is needed. The browser cases run conversation.js in Node with a stub DOM.

Usage: python3 tests/bench/turn_taking_bench_u117.py
"""

from __future__ import annotations

import json
import math
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

FRAME = 960

CASES = [
    ("desktop_speech_during_transcribe", "desktop: user speaks again while the previous utterance is being transcribed -> handled once"),
    ("desktop_speech_during_agent", "desktop: 'actually make it 30%' while the agent handles 'set volume to 50' -> handled after"),
    ("web_speech_during_thinking", "web: follow-up spoken while the previous turn is answered -> handled once"),
    ("web_correction_order", "web: queued follow-ups are handled in spoken order, each exactly once"),
    ("desktop_barge_in_preserved", "desktop: user speech over the reply still interrupts playback"),
    ("web_barge_in_preserved", "web: user speech over the reply still emits interrupt"),
    ("no_duplicate_after_queue", "a queued utterance is not replayed again on later turns"),
    ("gain_silence_start_no_warning", "stream starts with 3 s silence, then normal speech -> no 'can't hear you' warning"),
    ("gain_quiet_speech_warns", "genuinely too-quiet speech still produces the warning"),
    ("worklet_capture", "conversation.js uses AudioWorklet, worklet module served locally from /web, ScriptProcessor only as fallback"),
    ("hold_release_before_start_button", "hold-to-talk: releasing the mic button before recording started stops recording"),
    ("hold_release_before_start_space", "hold-to-talk: releasing Space before recording started stops recording"),
]


def tone(ms: int, freq: float = 330.0, amp: int = 9000) -> bytes:
    n = int(16000 * ms / 1000)
    return b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * freq * i / 16000))) for i in range(n))


def silence(ms: int) -> bytes:
    return b"\x00" * (int(16000 * ms / 1000) * 2)


def utterance(amp: int = 9000) -> bytes:
    return silence(150) + tone(700, amp=amp) + silence(900)


def frames(pcm: bytes):
    for off in range(0, len(pcm), FRAME):
        yield pcm[off:off + FRAME].ljust(FRAME, b"\x00")


class FakeApp:
    def __init__(self) -> None:
        from sios.voice.config import load_voice_settings

        self._voice_cfg = load_voice_settings()
        self._voice_visual_state = "idle"
        self._ctrl = SimpleNamespace(voice_mic_available=True)
        self._GLib = SimpleNamespace(idle_add=lambda fn, *a: fn(*a))
        self._active_synth = SimpleNamespace(is_speaking=False, settings=self._voice_cfg, playback_ref=None)
        self._wake_listener = None
        self._ram_gb = 8.0
        self.submitted: list[str] = []
        self.overlays: list[str] = []
        self.interrupts = 0
        self.agent_hold = False

    def _submit_voice_text(self, text: str) -> bool:
        self.submitted.append(text)
        return False

    def _set_overlay_transcript(self, text: str) -> None:
        if text:
            self.overlays.append(text)

    def _set_reply_display(self, text: str, **_kw: object) -> None:
        pass

    def _set_voice_visual_state(self, state: str) -> None:
        self._voice_visual_state = state

    def _speak_reply_async(self, text: str) -> None:
        pass

    def _barge_in_stop_speaking(self) -> bool:
        self.interrupts += 1
        self._active_synth.is_speaking = False
        self._voice_visual_state = "idle"
        return True


class Source:
    running = False
    device = None

    def start(self) -> bool:
        self.running = True
        return True

    def stop(self) -> None:
        self.running = False


def wait_idle(conv, timeout=8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        stt = getattr(conv, "_stt_thread", None)
        if not conv.transcribing and (stt is None or not stt.is_alive()):
            # give queued work a moment to start
            time.sleep(0.05)
            stt = getattr(conv, "_stt_thread", None)
            if not conv.transcribing and (stt is None or not stt.is_alive()):
                return
        time.sleep(0.01)


def desktop(words, gate: threading.Event | None = None):
    from sios.ui import live_conversation as lc
    from sios.voice.config import load_voice_settings
    from sios.voice.stt import STTResult

    it = iter(words)
    lock = threading.Lock()

    def transcribe(_pcm):
        if gate is not None:
            gate.wait(5.0)
        with lock:
            text = next(it, "")
        return STTResult(ok=True, engine="mock", model="tiny", text=text, language="en", latency_s=0.0)

    app = FakeApp()
    conv = lc.LiveConversation(app, load_voice_settings(), source=Source(), transcribe=transcribe)
    assert conv.start(run_thread=False)
    return conv, app


def feed_desktop(conv, pcm, sync=False):
    for f in frames(pcm):
        if conv.active:
            conv.feed(f, async_stt=not sync)


def web(words, gate: threading.Event | None = None):
    from sios.ui import web_conversation as wc
    from sios.voice.stt import STTResult

    it = iter(words)
    calls: list[str] = []
    lock = threading.Lock()

    def transcribe(_pcm):
        with lock:
            text = next(it, "")
        return STTResult(ok=True, engine="mock", model="tiny", text=text, language="en", latency_s=0.0)

    def chat(text, _lang):
        if gate is not None:
            gate.wait(5.0)
        calls.append(text)
        return {"ok": True, "reply": "Done"}

    sess = wc.WebConversationSession(transcribe=transcribe, chat=chat)
    assert sess.start()
    return sess, calls


def feed_web(sess, pcm, seq):
    for off in range(0, len(pcm), FRAME * 4):
        sess.push_audio(pcm[off:off + FRAME * 4], seq)
        seq += 1
    return seq


def settle_web(sess, rounds=6):
    for _ in range(rounds):
        sess.drain()
        time.sleep(0.05)
    sess.drain()


NODE_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const mode = process.argv[3]; // button | space | worklet
const src = fs.readFileSync(process.argv[2], "utf8");
const listeners = {};
const mkEl = (id) => ({ id, dataset: {}, classList: { toggle() {} }, setAttribute() {}, addEventListener(t, f) { (listeners[id + ":" + t] ||= []).push(f); }, textContent: "", hidden: true, replaceChildren() {}, appendChild() {} });
const els = { "chat-mic-btn": mkEl("chat-mic-btn"), "conversation-status": mkEl("conversation-status") };
els["chat-mic-btn"].dataset.fallback = "push_to_talk";
const docL = {};
let resolveMic = null;
const calls = [];
let tracksStopped = 0;
const track = { stop() { tracksStopped += 1; } };
const audioNode = () => ({ connect() {}, disconnect() {}, });
let usedWorklet = false, usedScript = false;
class FakeAC {
  constructor() { this.sampleRate = 48000; this.destination = {}; this.state = "running";
    this.audioWorklet = { addModule: async (u) => { calls.push("addModule:" + u); } }; }
  createMediaStreamSource() { return audioNode(); }
  createGain() { const g = audioNode(); g.gain = { value: 1 }; return g; }
  createScriptProcessor() { usedScript = true; const n = audioNode(); n.onaudioprocess = null; return n; }
  close() { return Promise.resolve(); }
}
class FakeWorkletNode { constructor() { usedWorklet = true; this.port = { onmessage: null }; } connect() {} disconnect() {} }
const sandbox = {
  console, setTimeout, clearTimeout, Promise, JSON, Math, Blob: class {}, URL: { createObjectURL() { return "blob:x"; }, revokeObjectURL() {} },
  btoa: (s) => Buffer.from(s, "binary").toString("base64"),
  Audio: class { addEventListener() {} play() { return Promise.resolve(); } pause() {} },
  AudioContext: FakeAC,
  AudioWorkletNode: mode === "fallback" ? undefined : FakeWorkletNode,
  navigator: { mediaDevices: { getUserMedia: () => new Promise((res) => { resolveMic = () => res({ getTracks: () => [track] }); }) }, sendBeacon() { return true; } },
  fetch: async (path, opts) => {
    const body = opts && opts.body ? JSON.parse(opts.body) : {};
    calls.push(path);
    let d = { ok: true };
    if (path.endsWith("/start")) d = { ok: true, active: true, session: "s1", mode: body.mode };
    if (path.endsWith("/release")) d = { ok: true, active: false, events: [] };
    if (path.endsWith("/events")) d = { ok: true, active: true, events: [], next: 0 };
    return { ok: true, json: async () => d, headers: { get: () => "" } };
  },
  document: {
    getElementById: (id) => els[id] || null,
    activeElement: { tagName: "BODY" },
    documentElement: { lang: "en" },
    createElement: () => mkEl("x"),
    addEventListener: (t, f) => { (docL[t] ||= []).push(f); },
  },
  window: { addEventListener() {}, AudioContext: FakeAC },
};
sandbox.window = Object.assign(sandbox.window, {});
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(src, sandbox);
const fire = (arr, ev) => (arr || []).forEach((f) => f(ev || {}));
const tick = (ms) => new Promise((r) => setTimeout(r, ms));
(async () => {
  const out = {};
  if (mode === "worklet" || mode === "fallback") {
    els["chat-mic-btn"].dataset.fallback = "";
    fire(listeners["chat-mic-btn:click"]);
    await tick(10);
    resolveMic();
    await tick(60);
    out.usedWorklet = usedWorklet; out.usedScript = usedScript; out.calls = calls;
  } else if (mode === "button") {
    fire(listeners["chat-mic-btn:pointerdown"]);
    await tick(10);
    fire(listeners["chat-mic-btn:pointerup"]);
    await tick(10);
    resolveMic();
    await tick(80);
    out.calls = calls; out.status = els["conversation-status"].textContent; out.tracksStopped = tracksStopped;
  } else if (mode === "space") {
    fire(docL.keydown, { code: "Space", repeat: false, preventDefault() {} });
    await tick(10);
    fire(docL.keyup, { code: "Space" });
    await tick(10);
    resolveMic();
    await tick(80);
    out.calls = calls; out.status = els["conversation-status"].textContent; out.tracksStopped = tracksStopped;
  }
  console.log(JSON.stringify(out));
  process.exit(0);
})();
"""


def run_node(mode: str) -> dict:
    node = shutil.which("node")
    if not node:
        return {"error": "node missing"}
    with tempfile.TemporaryDirectory() as td:
        h = Path(td) / "h.js"
        h.write_text(NODE_HARNESS, encoding="utf-8")
        p = subprocess.run([node, str(h), str(ROOT / "src/sios/ui/web/conversation.js"), mode], capture_output=True, text=True, timeout=30)
    try:
        return json.loads(p.stdout.strip().splitlines()[-1])
    except Exception:
        return {"error": (p.stderr or p.stdout)[-400:]}


def main() -> int:
    from unittest import mock

    from tests.helpers import isolate_home

    isolate_home()
    from sios.voice.config import load_voice_settings, save_voice_settings

    cfg = load_voice_settings()
    cfg.mic_consent_asked = True
    cfg.mic_consent_granted = True
    cfg.conversation_mode_enabled = True
    cfg.hold_to_talk_only = False
    save_voice_settings(cfg)
    from sios.ui import live_conversation as lc

    patcher = mock.patch.object(lc, "suppression_reason", return_value="")
    patcher.start()
    results: dict[str, dict] = {}

    def case(name, fn):
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, f"error: {type(exc).__name__}: {exc}"
        results[name] = {"ok": bool(ok), "detail": detail}

    def d_transcribe():
        gate = threading.Event()
        conv, app = desktop(["open downloads", "turn volume up"], gate)
        feed_desktop(conv, utterance())
        time.sleep(0.1)
        feed_desktop(conv, utterance())  # arrives while first is being transcribed
        gate.set()
        for _ in range(4):
            wait_idle(conv)
            feed_desktop(conv, silence(300))
            time.sleep(0.05)
        conv.stop("user_tap")
        return app.submitted == ["open downloads", "turn volume up"], {"submitted": app.submitted}

    def d_agent():
        conv, app = desktop(["set volume to 50", "actually make it 30%"])
        feed_desktop(conv, utterance(), sync=True)
        conv.begin_agent()  # agent is working on the first turn
        feed_desktop(conv, utterance())
        conv.finish_agent()
        for _ in range(4):
            wait_idle(conv)
            feed_desktop(conv, silence(300))
            time.sleep(0.05)
        conv.stop("user_tap")
        return app.submitted == ["set volume to 50", "actually make it 30%"], {"submitted": app.submitted}

    def w_thinking():
        gate = threading.Event()
        sess, calls = web(["set volume to 50", "actually make it 30%"], gate)
        seq = feed_web(sess, utterance(), 0)
        time.sleep(0.2)
        seq = feed_web(sess, utterance(), seq)  # while chat handles the first turn
        gate.set()
        settle_web(sess)
        feed_web(sess, silence(300), seq)
        settle_web(sess)
        active = sess.active
        sess.stop("user_tap")
        return calls == ["set volume to 50", "actually make it 30%"] and active, {"calls": calls}

    def w_order():
        gate = threading.Event()
        sess, calls = web(["open downloads", "and the documents folder", "then sort by date"], gate)
        seq = feed_web(sess, utterance(), 0)
        time.sleep(0.2)
        seq = feed_web(sess, utterance(), seq)
        seq = feed_web(sess, utterance(), seq)
        gate.set()
        settle_web(sess)
        feed_web(sess, silence(300), seq)
        settle_web(sess)
        sess.stop("user_tap")
        want = ["open downloads", "and the documents folder", "then sort by date"]
        return calls == want, {"calls": calls}

    def d_barge():
        conv, app = desktop(["stop talking"])
        app._active_synth.is_speaking = True
        app._voice_visual_state = "speaking"
        feed_desktop(conv, silence(200) + tone(900, freq=520.0, amp=12000) + silence(200), sync=True)
        n = app.interrupts
        conv.stop("user_tap")
        return n >= 1, {"interrupts": n}

    def w_barge():
        sess, calls = web(["hello"])
        sess.set_playback(True)
        seq = 0
        for off in range(0, len(silence(200) + tone(900, freq=520.0, amp=12000) + silence(200)), FRAME * 4):
            sess.push_audio((silence(200) + tone(900, freq=520.0, amp=12000) + silence(200))[off:off + FRAME * 4], seq)
            seq += 1
        time.sleep(0.1)
        evs = [e["type"] for e in sess.events_since(0)["events"]]
        sess.stop("user_tap")
        return "interrupt" in evs, {"events": evs}

    def no_dup():
        conv, app = desktop(["set volume to 50", "actually make it 30%", "open downloads"])
        feed_desktop(conv, utterance(), sync=True)
        conv.begin_agent()
        feed_desktop(conv, utterance())
        conv.finish_agent()
        for _ in range(4):
            wait_idle(conv)
            feed_desktop(conv, silence(300))
            time.sleep(0.05)
        feed_desktop(conv, utterance(), sync=True)
        for _ in range(3):
            wait_idle(conv)
            feed_desktop(conv, silence(300))
        conv.stop("user_tap")
        return app.submitted == ["set volume to 50", "actually make it 30%", "open downloads"], {"submitted": app.submitted}

    def gain_silence():
        conv, app = desktop(["hello"])
        feed_desktop(conv, silence(3000), sync=True)
        feed_desktop(conv, utterance(), sync=True)
        warn = [o for o in app.overlays if "hear you" in o]
        conv.stop("user_tap")
        return not warn, {"overlays": app.overlays}

    def gain_quiet():
        conv, app = desktop(["hello"])
        feed_desktop(conv, silence(1000) + tone(1500, amp=60) + silence(1000), sync=True)
        warn = [o for o in app.overlays if "hear you" in o]
        conv.stop("user_tap")
        return bool(warn), {"overlays": app.overlays}

    def worklet():
        js = (ROOT / "src/sios/ui/web/conversation.js").read_text(encoding="utf-8")
        wl = ROOT / "src/sios/ui/web/pcm-capture-worklet.js"
        r = run_node("worklet")
        fb = run_node("fallback")
        ok = (
            "AudioWorkletNode" in js
            and wl.is_file()
            and "registerProcessor" in wl.read_text(encoding="utf-8")
            and r.get("usedWorklet") is True
            and r.get("usedScript") is False
            and fb.get("usedScript") is True
            and "http" not in "".join(c for c in r.get("calls", []) if c.startswith("addModule"))
        )
        return ok, {"worklet": r, "fallback": fb, "worklet_file": wl.is_file()}

    def hold(mode):
        def fn():
            r = run_node(mode)
            calls = r.get("calls", [])
            started = any(c.endswith("/start") for c in calls)
            released = any(c.endswith("/release") or c.endswith("/stop") for c in calls)
            return started and released and r.get("tracksStopped", 0) >= 1, r
        return fn

    case("desktop_speech_during_transcribe", d_transcribe)
    case("desktop_speech_during_agent", d_agent)
    case("web_speech_during_thinking", w_thinking)
    case("web_correction_order", w_order)
    case("desktop_barge_in_preserved", d_barge)
    case("web_barge_in_preserved", w_barge)
    case("no_duplicate_after_queue", no_dup)
    case("gain_silence_start_no_warning", gain_silence)
    case("gain_quiet_speech_warns", gain_quiet)
    case("worklet_capture", worklet)
    case("hold_release_before_start_button", hold("button"))
    case("hold_release_before_start_space", hold("space"))
    passed = sum(1 for v in results.values() if v["ok"])
    print(json.dumps({"passed": passed, "total": len(CASES), "results": results}, indent=1))
    return 0 if passed == len(CASES) else 1


if __name__ == "__main__":
    raise SystemExit(main())
