/* SiOS web shell continuous call-style conversation (Upgrade 116, ADR 0190).
 * One tap starts a call; the browser streams 16 kHz mono PCM to the local server,
 * which runs the same conversation pipeline as the desktop. No audio leaves the PC.
 */
(() => {
  const $ = (id) => document.getElementById(id);
  const btn = $("chat-mic-btn");
  const status = $("conversation-status");
  if (!btn || !status) return;

  const CHUNK_SAMPLES = 1920; // 120 ms at 16 kHz
  let session = null;
  let mode = "conversation";
  let stream = null;
  let ctx = null;
  let node = null;
  let sourceNode = null;
  let muteNode = null;
  let seq = 0;
  let nextEvent = 0;
  let pollTimer = null;
  let pending = [];
  let sending = false;
  let playing = null;
  let playingUrl = null;
  let pttHeld = false;
  let starting = false;
  let pttPressActive = false; // hold-to-talk key/button is still down
  let pttReleasedEarly = false; // released before the recording finished starting
  let captureKind = "";

  const post = async (path, body) => {
    const res = await fetch(path, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
      credentials: "same-origin"
    });
    return res.json();
  };

  const setStatus = (text, inCall) => {
    status.textContent = text || "";
    status.hidden = !text;
    btn.classList.toggle("in-call", Boolean(inCall));
    btn.setAttribute("aria-pressed", inCall ? "true" : "false");
    btn.title = inCall ? "Tap to end the conversation" : "Tap to start a conversation";
  };

  const showText = (text) => {
    const banner = $("reply-banner");
    if (!banner) return;
    banner.replaceChildren();
    const span = document.createElement("span");
    span.className = "reply-text";
    span.textContent = String(text || "");
    banner.appendChild(span);
  };

  const stopPlayback = () => {
    if (playing) {
      try { playing.pause(); } catch (_e) { /* already stopped */ }
      playing = null;
    }
    if (playingUrl) {
      URL.revokeObjectURL(playingUrl);
      playingUrl = null;
    }
  };

  const reportPlayback = (speaking) => {
    if (session) post("/api/voice/conversation/playback", { session, speaking }).catch(() => {});
  };

  const speak = async (text) => {
    const clean = String(text || "").trim().slice(0, 1200);
    if (!clean) return;
    try {
      const res = await fetch("/api/voice/speak", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: clean })
      });
      const type = res.headers.get("Content-Type") || "";
      if (!res.ok || !type.includes("audio/wav")) return;
      const blob = await res.blob();
      if (!session) return;
      stopPlayback();
      playingUrl = URL.createObjectURL(blob);
      const audio = new Audio(playingUrl);
      playing = audio;
      const done = () => {
        if (playing === audio) {
          playing = null;
          reportPlayback(false);
        }
      };
      audio.addEventListener("ended", done);
      audio.addEventListener("pause", done);
      audio.addEventListener("error", done);
      reportPlayback(true);
      const p = audio.play();
      if (p && typeof p.catch === "function") p.catch(done);
    } catch (_e) { /* no audio output: text reply is still shown */ }
  };

  const toBase64 = (bytes) => {
    let s = "";
    for (let i = 0; i < bytes.length; i += 0x2000) {
      s += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x2000));
    }
    return btoa(s);
  };

  const flushSend = async () => {
    if (sending || !session || pending.length === 0) return;
    sending = true;
    const samples = pending;
    pending = [];
    const pcm = new Int16Array(samples.length);
    for (let i = 0; i < samples.length; i += 1) {
      const v = Math.max(-1, Math.min(1, samples[i]));
      pcm[i] = v < 0 ? v * 0x8000 : v * 0x7fff;
    }
    const mySeq = seq;
    seq += 1;
    const sid = session;
    try {
      const d = await post("/api/voice/conversation/audio", {
        session: sid, seq: mySeq, pcm: toBase64(new Uint8Array(pcm.buffer))
      });
      if (d && d.active === false && session === sid) endLocal(d.close_reason || "ended");
    } catch (_e) { /* transient local error; next chunk retries the stream */ }
    sending = false;
    if (pending.length) flushSend();
  };

  const onSamples = (input) => {
    if (!session || !ctx || !input) return;
    if (mode === "push_to_talk" && !pttHeld) return;
    const ratio = ctx.sampleRate / 16000;
    const outLen = Math.floor(input.length / ratio);
    for (let i = 0; i < outLen; i += 1) {
      const start = Math.floor(i * ratio);
      const end = Math.min(input.length, Math.floor((i + 1) * ratio));
      let sum = 0;
      for (let j = start; j < end; j += 1) sum += input[j];
      pending.push(end > start ? sum / (end - start) : input[start] || 0);
    }
    if (pending.length >= CHUNK_SAMPLES) flushSend();
  };

  const onAudio = (ev) => onSamples(ev.inputBuffer.getChannelData(0));

  const attachCapture = async () => {
    // Prefer AudioWorklet (runs off the main thread); fall back to ScriptProcessor
    // on browsers without it or if the local worklet module cannot be loaded.
    if (ctx.audioWorklet && typeof ctx.audioWorklet.addModule === "function" && typeof AudioWorkletNode === "function") {
      try {
        await ctx.audioWorklet.addModule("/web/pcm-capture-worklet.js");
        const w = new AudioWorkletNode(ctx, "sios-pcm-capture", { numberOfInputs: 1, numberOfOutputs: 1, channelCount: 1 });
        w.port.onmessage = (ev) => onSamples(ev.data);
        captureKind = "audioworklet";
        return w;
      } catch (_e) { /* fall back below */ }
    }
    if (typeof ctx.createScriptProcessor !== "function") throw new Error("unsupported");
    const sp = ctx.createScriptProcessor(4096, 1, 1);
    sp.onaudioprocess = onAudio;
    captureKind = "scriptprocessor";
    return sp;
  };

  const openMic = async () => {
    if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== "function") {
      throw new Error("unsupported");
    }
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) throw new Error("unsupported");
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      video: false
    });
    ctx = new AC();
    sourceNode = ctx.createMediaStreamSource(stream);
    node = await attachCapture();
    if (!stream) {
      // The page was closed or the mic was released while the worklet loaded.
      try { node.disconnect(); } catch (_e) {}
      node = null;
      throw new Error("closed");
    }
    // ScriptProcessor only fires while connected; a muted gain keeps the mic out of the speakers.
    muteNode = ctx.createGain();
    muteNode.gain.value = 0;
    sourceNode.connect(node);
    node.connect(muteNode);
    muteNode.connect(ctx.destination);
  };

  const closeMic = () => {
    if (node) { node.onaudioprocess = null; if (node.port) { node.port.onmessage = null; try { node.port.close(); } catch (_e) {} } try { node.disconnect(); } catch (_e) {} node = null; }
    if (sourceNode) { try { sourceNode.disconnect(); } catch (_e) {} sourceNode = null; }
    if (muteNode) { try { muteNode.disconnect(); } catch (_e) {} muteNode = null; }
    if (stream) { stream.getTracks().forEach((t) => t.stop()); stream = null; }
    if (ctx) { try { ctx.close(); } catch (_e) {} ctx = null; }
    pending = [];
  };

  const poll = async () => {
    if (!session) return;
    const sid = session;
    try {
      const d = await post("/api/voice/conversation/events", { session: sid, since: nextEvent });
      if (session !== sid) return;
      if (d && d.ok) {
        nextEvent = Number(d.next || 0);
        (d.events || []).forEach((e) => {
          if (e.type === "transcript") showText("You: " + e.text);
          else if (e.type === "heard") showText(e.text);
          else if (e.type === "reply") { showText(e.text); if (e.speak !== false) speak(e.text); }
          else if (e.type === "interrupt") { stopPlayback(); reportPlayback(false); }
        });
        if (d.active) {
          if (mode === "conversation") setStatus(d.label || "● In conversation — listening", true);
        } else {
          endLocal(d.close_reason || "ended");
          return;
        }
      } else if (d && d.error === "unknown_session") {
        endLocal("ended");
        return;
      }
    } catch (_e) { /* keep polling */ }
    pollTimer = setTimeout(poll, 250);
  };

  const endLocal = (reason) => {
    const wasPtt = mode === "push_to_talk";
    session = null;
    if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
    stopPlayback();
    closeMic();
    if (reason === "silence_timeout") setStatus("Conversation ended after a quiet moment. Tap the mic to talk again.", false);
    else if (reason === "user_end") setStatus("", false);
    else if (wasPtt) setStatus("", false);
    else setStatus("", false);
  };

  const stopCall = async () => {
    const sid = session;
    if (!sid) return;
    if (mode === "push_to_talk") {
      pttHeld = false;
      await flushSend();
      try {
        const d = await post("/api/voice/conversation/release", { session: sid });
        (d.events || []).forEach((e) => {
          if (e.type === "transcript") showText("You: " + e.text);
          else if (e.type === "heard") showText(e.text);
          else if (e.type === "reply") { showText(e.text); speak(e.text); }
        });
      } catch (_e) {}
      endLocal("push_to_talk_done");
      return;
    }
    try { await post("/api/voice/conversation/stop", { session: sid }); } catch (_e) {}
    endLocal("user_tap");
  };

  const startCall = async (wantMode) => {
    if (starting || session) return;
    starting = true;
    mode = wantMode || "conversation";
    if (mode === "push_to_talk") pttReleasedEarly = false;
    try {
      try {
        await openMic();
      } catch (err) {
        const name = (err && err.name) || "";
        if (name === "NotAllowedError" || name === "SecurityError") {
          setStatus("Microphone blocked by the browser. Allow the mic for this page to talk, or just type your request.", false);
        } else if (name === "NotFoundError" || name === "OverconstrainedError") {
          setStatus("No microphone found. You can type your request instead.", false);
        } else {
          setStatus("Voice isn't available in this browser. You can type your request instead.", false);
        }
        closeMic();
        return;
      }
      let d;
      try {
        d = await post("/api/voice/conversation/start", { mode, lang: document.documentElement.lang || "en" });
      } catch (_e) {
        d = null;
      }
      if (!d || !d.ok || !d.active) {
        closeMic();
        if (d && d.mode === "push_to_talk" && mode !== "push_to_talk") {
          setStatus((d.message || "Hold the mic button to talk.") , false);
          mode = "push_to_talk";
          btn.dataset.fallback = "push_to_talk";
          return;
        }
        setStatus((d && d.message) || "Voice isn't available right now. You can type your request instead.", false);
        return;
      }
      session = d.session;
      seq = 0;
      nextEvent = 0;
      if (mode === "push_to_talk" && (pttReleasedEarly || !pttPressActive)) {
        pttHeld = true;
        pttReleasedEarly = false;
        starting = false;
        await stopCall();
        return;
      }
      if (mode === "push_to_talk") {
        pttHeld = true;
        setStatus("● Recording — release to send", true);
      } else {
        setStatus(d.label || "● In conversation — listening, tap to end", true);
      }
      poll();
    } finally {
      starting = false;
    }
  };

  btn.addEventListener("click", () => {
    if (btn.dataset.fallback === "push_to_talk") return;
    if (session && mode === "conversation") stopCall();
    else if (!session) startCall("conversation");
  });
  btn.addEventListener("pointerdown", () => {
    if (btn.dataset.fallback === "push_to_talk" && !session && !starting) {
      pttPressActive = true;
      startCall("push_to_talk");
    }
  });
  const releasePtt = () => {
    if (!pttPressActive && !(mode === "push_to_talk" && session)) return;
    pttPressActive = false;
    if (mode !== "push_to_talk") return;
    if (starting && !session) {
      // Released while the microphone or session was still starting: stop as soon as it starts.
      pttReleasedEarly = true;
      return;
    }
    if (session && pttHeld) stopCall();
  };
  btn.addEventListener("pointerup", releasePtt);
  btn.addEventListener("pointerleave", releasePtt);
  btn.addEventListener("pointercancel", releasePtt);

  document.addEventListener("keydown", (e) => {
    if (e.code !== "Space" || e.repeat) return;
    const tag = (document.activeElement && document.activeElement.tagName) || "";
    if (["INPUT", "BUTTON", "TEXTAREA", "SELECT"].includes(tag)) return;
    if (btn.dataset.fallback === "push_to_talk" && !session && !starting) {
      e.preventDefault();
      pttPressActive = true;
      startCall("push_to_talk");
    }
  });
  document.addEventListener("keyup", (e) => {
    if (e.code === "Space" && mode === "push_to_talk") releasePtt();
  });
  window.addEventListener("pagehide", () => {
    if (session) {
      try { navigator.sendBeacon("/api/voice/conversation/stop", new Blob([JSON.stringify({ session })], { type: "application/json" })); } catch (_e) {}
    }
    closeMic();
  });
})();
