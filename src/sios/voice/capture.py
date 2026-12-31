"""Local microphone capture via PipeWire / PulseAudio / ALSA with hot-plug and text fallback.

Privacy invariant:
- Audio is streamed strictly in memory as 16 kHz mono signed 16-bit PCM.
- Zero audio files are written to disk unless the user explicitly opts in
  (store_audio_opt_in=True).
- Zero audio bytes ever leave the machine.
"""

from __future__ import annotations

import collections
import io
import os
import re
import select
import shutil
import signal
import subprocess
import threading
import wave
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterator


DEFAULT_SAMPLE_RATE = 16000
DEFAULT_FRAME_MS = 30  # 30 ms frames = 480 samples = 960 bytes at 16 kHz mono S16_LE


@dataclass(frozen=True)
class AudioDevice:
    id: str
    name: str
    backend: str  # "pipewire" | "pulseaudio" | "alsa" | "virtual"
    is_default: bool = False
    is_monitor: bool = False
    available: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MicrophoneStatus:
    available: bool
    device: AudioDevice | None
    fallback: str  # "none" | "text"
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "device": self.device.to_dict() if self.device else None,
            "fallback": self.fallback,
            "reason": self.reason,
        }


def _run_probe(cmd: list[str], timeout: float = 2.5) -> tuple[int, str]:
    if not shutil.which(cmd[0]):
        return 127, ""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return proc.returncode, (proc.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""


def _parse_pactl_sources(sources_out: str, default_source: str, backend: str) -> list[AudioDevice]:
    devices: list[AudioDevice] = []
    for line in sources_out.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        src_name = parts[1].strip()
        if not src_name:
            continue
        state = parts[4].strip().upper() if len(parts) >= 5 else ""
        is_mon = src_name.endswith(".monitor") or ".monitor" in src_name.lower()
        devices.append(
            AudioDevice(
                id=src_name,
                name=src_name,
                backend=backend,
                is_default=(src_name == default_source),
                is_monitor=is_mon,
                available=(state != "UNAVAILABLE"),
            )
        )
    return devices


def _parse_arecord_l(out: str) -> list[AudioDevice]:
    devices: list[AudioDevice] = []
    rx = re.compile(r"^card\s+(\d+):\s+([^\[]+)\[([^\]]+)\],\s+device\s+(\d+):\s+([^\[]+)\[([^\]]+)\]")
    for line in out.splitlines():
        m = rx.match(line.strip())
        if not m:
            continue
        card_idx, _card_id, card_name, dev_idx, _dev_id, dev_name = m.groups()
        alsa_id = f"plughw:{card_idx},{dev_idx}"
        devices.append(
            AudioDevice(
                id=alsa_id,
                name=f"{card_name.strip()} - {dev_name.strip()}",
                backend="alsa",
                is_default=(len(devices) == 0),
                is_monitor=False,
                available=True,
            )
        )
    return devices


def list_input_devices(
    *,
    probe_fn: Callable[[list[str]], tuple[int, str]] | None = None,
) -> list[AudioDevice]:
    """Discover audio capture devices via PipeWire, PulseAudio, or ALSA."""
    probe = probe_fn or _run_probe

    # 1. PipeWire / PulseAudio via pactl (PipeWire ships pipewire-pulse compat)
    rc_info, info_out = probe(["pactl", "info"])
    if rc_info == 0 and info_out:
        backend = "pipewire" if "pipewire" in info_out.lower() else "pulseaudio"
        default_src = ""
        for ln in info_out.splitlines():
            if ln.lower().startswith("default source:"):
                default_src = ln.split(":", 1)[1].strip()
                break
        rc_src, src_out = probe(["pactl", "list", "short", "sources"])
        if rc_src == 0 and src_out:
            devs = _parse_pactl_sources(src_out, default_src, backend)
            if devs:
                return devs

    # 2. ALSA hardware capture devices
    rc_alsa, alsa_out = probe(["arecord", "-l"])
    if rc_alsa == 0 and alsa_out:
        devs = _parse_arecord_l(alsa_out)
        if devs:
            return devs

    return []



_HEADSET_HINTS = (
    "headset", "headphone", "handsfree", "hfp", "hsp", "bluez",
    "usb", "jabra", "airpods", "plantronics", "hyperx", "logitech", "sennheiser",
)
_ARRAY_HINTS = (
    "dmic", "array", "internal", "built-in", "builtin", "analog-stereo", "acp", "sof",
)


def _is_aec_source(dev: AudioDevice) -> bool:
    low = (dev.id + " " + dev.name).lower()
    return dev.id == "sios-aec-source" or "echo-cancel" in low or "echo_cancel" in low or "aec-source" in low


def _device_priority(dev: AudioDevice, *, prefer_aec: bool = True) -> tuple[int, int, int]:
    """Rank non-monitor input devices: AEC node > headset/USB > internal array > default > other."""
    low = (dev.id + " " + dev.name).lower()
    if prefer_aec and _is_aec_source(dev):
        return (4, 1 if dev.is_default else 0, 1)
    if any(h in low for h in _HEADSET_HINTS):
        return (3, 1 if dev.is_default else 0, 1)
    if any(h in low for h in _ARRAY_HINTS):
        return (2, 1 if dev.is_default else 0, 1)
    return (1, 1 if dev.is_default else 0, 0)


@dataclass(frozen=True)
class MicCheckResult:
    ok: bool
    status: str  # "ok" | "silent" | "too_quiet" | "clipping" | "noisy"
    rms: float
    peak: float
    clipped_ratio: float
    noise_floor: float
    level_label: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def analyze_mic_frames(frames: list[bytes]) -> MicCheckResult:
    """Quick gain/clipping/silence/noise-floor check on captured 16 kHz mono S16_LE frames."""
    from sios.voice.vad import frame_peak_and_clipping, frame_rms_and_zcr

    valid = [f for f in frames if f and len(f) >= 2]
    if not valid:
        return MicCheckResult(
            ok=False,
            status="silent",
            rms=0.0,
            peak=0.0,
            clipped_ratio=0.0,
            noise_floor=0.0,
            level_label="No signal",
            message="I can't hear you well — move closer or pick another mic",
        )
    rms_list: list[float] = []
    max_peak = 0.0
    clip_sum = 0.0
    for f in valid:
        r, _ = frame_rms_and_zcr(f)
        p, cr = frame_peak_and_clipping(f)
        rms_list.append(r)
        if p > max_peak:
            max_peak = p
        clip_sum += cr
    mean_rms = sum(rms_list) / len(rms_list)
    max_rms = max(rms_list)
    mean_clip = clip_sum / len(rms_list)
    sorted_rms = sorted(rms_list)
    noise_floor = sorted_rms[min(len(sorted_rms) - 1, int(len(sorted_rms) * 0.15))]

    if max_rms < 0.001:
        return MicCheckResult(
            ok=False,
            status="silent",
            rms=round(mean_rms, 5),
            peak=round(max_peak, 4),
            clipped_ratio=round(mean_clip, 4),
            noise_floor=round(noise_floor, 5),
            level_label="Silent",
            message="I can't hear you well — move closer or pick another mic",
        )
    if max_peak >= 0.98 and mean_clip >= 0.05:
        return MicCheckResult(
            ok=False,
            status="clipping",
            rms=round(mean_rms, 5),
            peak=round(max_peak, 4),
            clipped_ratio=round(mean_clip, 4),
            noise_floor=round(noise_floor, 5),
            level_label="Clipping (too loud)",
            message="Your microphone is clipping — lower the mic gain or move back slightly",
        )
    if max_rms < 0.004:
        return MicCheckResult(
            ok=False,
            status="too_quiet",
            rms=round(mean_rms, 5),
            peak=round(max_peak, 4),
            clipped_ratio=round(mean_clip, 4),
            noise_floor=round(noise_floor, 5),
            level_label="Very quiet",
            message="I can't hear you well — move closer or pick another mic",
        )
    if noise_floor >= 0.045 and max_rms < noise_floor * 1.6 and mean_rms < 0.08:
        return MicCheckResult(
            ok=True,
            status="noisy",
            rms=round(mean_rms, 5),
            peak=round(max_peak, 4),
            clipped_ratio=round(mean_clip, 4),
            noise_floor=round(noise_floor, 5),
            level_label="Noisy room",
            message="Background noise is high — a headset or quieter spot will help",
        )
    return MicCheckResult(
        ok=True,
        status="ok",
        rms=round(mean_rms, 5),
        peak=round(max_peak, 4),
        clipped_ratio=round(mean_clip, 4),
        noise_floor=round(noise_floor, 5),
        level_label="Good",
        message="Microphone levels look good",
    )


def pick_best_input_device(
    preferred: str = "",
    *,
    devices: list[AudioDevice] | None = None,
    probe_fn: Callable[[list[str]], tuple[int, str]] | None = None,
    prefer_aec: bool = True,
) -> MicrophoneStatus:
    """Auto-pick the best non-monitor microphone (AEC > headset > internal array > default)."""
    devs = devices if devices is not None else list_input_devices(probe_fn=probe_fn)
    real_mics = [d for d in devs if d.available and not d.is_monitor]

    if not real_mics:
        return MicrophoneStatus(
            available=False,
            device=None,
            fallback="text",
            reason="No microphone detected — continuing smoothly in text mode.",
        )

    pref = (preferred or "").strip().lower()
    if pref:
        for d in real_mics:
            if d.id.lower() == pref or pref in d.name.lower():
                return MicrophoneStatus(
                    available=True,
                    device=d,
                    fallback="none",
                    reason=f"Selected preferred microphone: {d.name}",
                )

    chosen = max(real_mics, key=lambda d: _device_priority(d, prefer_aec=prefer_aec))
    tag = "echo-cancelled" if _is_aec_source(chosen) else ("default" if chosen.is_default else chosen.backend)
    return MicrophoneStatus(
        available=True,
        device=chosen,
        fallback="none",
        reason=f"Auto-picked {tag} microphone ({chosen.backend}): {chosen.name}",
    )


class HotPlugMonitor:
    """Watches for microphone plug/unplug events and triggers automatic re-pick."""

    def __init__(
        self,
        *,
        preferred_mic: str = "",
        poll_interval_s: float = 2.0,
        list_devices_fn: Callable[[], list[AudioDevice]] | None = None,
    ) -> None:
        self.preferred_mic = preferred_mic
        self.poll_interval_s = max(0.05, float(poll_interval_s))
        self._list_devices = list_devices_fn or list_input_devices
        self._callbacks: list[Callable[[MicrophoneStatus], None]] = []
        self._last_device_id: str | None = "__unset__"
        self._last_status: MicrophoneStatus | None = None
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def current_status(self) -> MicrophoneStatus:
        if self._last_status is None:
            return self.poll_once()
        return self._last_status

    def on_change(self, cb: Callable[[MicrophoneStatus], None]) -> None:
        self._callbacks.append(cb)

    def poll_once(self) -> MicrophoneStatus:
        devs = self._list_devices()
        status = pick_best_input_device(self.preferred_mic, devices=devs)
        new_id = status.device.id if status.device else None
        changed = (self._last_device_id != "__unset__") and (new_id != self._last_device_id)
        self._last_device_id = new_id
        self._last_status = status
        if changed:
            for cb in list(self._callbacks):
                try:
                    cb(status)
                except Exception:
                    pass
        return status

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self.poll_once()

        def _loop() -> None:
            while not self._stop_evt.wait(self.poll_interval_s):
                self.poll_once()

        self._thread = threading.Thread(target=_loop, daemon=True, name="sios-mic-hotplug")
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None


def build_capture_command(
    device: AudioDevice,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    which_fn: Callable[[str], str | None] | None = None,
) -> list[str] | None:
    """Return a raw 16-bit mono PCM capture command streaming to stdout."""
    which = which_fn or shutil.which
    if device.backend == "pipewire" and which("pw-record"):
        return [
            "pw-record",
            "--target",
            device.id,
            "--rate",
            str(sample_rate),
            "--channels",
            "1",
            "--format",
            "s16",
            "-",
        ]
    if device.backend in ("pipewire", "pulseaudio"):
        if which("parec"):
            return [
                "parec",
                f"--device={device.id}",
                f"--rate={sample_rate}",
                "--channels=1",
                "--format=s16le",
                "--raw",
            ]
        if which("parecord"):
            return [
                "parecord",
                f"--device={device.id}",
                f"--rate={sample_rate}",
                "--channels=1",
                "--format=s16le",
                "--raw",
            ]
    if which("arecord"):
        cmd = [
            "arecord",
            "-q",
            "-f",
            "S16_LE",
            "-r",
            str(sample_rate),
            "-c",
            "1",
            "-t",
            "raw",
        ]
        if device.backend == "alsa" and device.id:
            cmd.extend(["-D", device.id])
        return cmd
    return None


def detect_capture_backend(
    preferred_mic: str = "",
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    devices: list[AudioDevice] | None = None,
    probe_fn: Callable[[list[str]], tuple[int, str]] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    sounddevice_mod: Any = None,
) -> tuple[str, list[str] | None, MicrophoneStatus]:
    """Select the best live audio capture backend without starting capture yet.

    Order: PipeWire (pw-record) -> PulseAudio (parec / parecord) -> ALSA (arecord)
    -> Python sounddevice (if installed) -> graceful text-only fallback.
    """
    st = pick_best_input_device(preferred_mic, devices=devices, probe_fn=probe_fn)
    if st.available and st.device is not None:
        cmd = build_capture_command(st.device, sample_rate=sample_rate, which_fn=which_fn)
        if cmd:
            return cmd[0], cmd, st

    sd = sounddevice_mod
    if sd is None and sounddevice_mod is not False:
        try:
            import sounddevice as _sd  # type: ignore[import-not-found]
            sd = _sd
        except Exception:
            sd = None
    if sd is not None:
        try:
            info = sd.query_devices(kind="input")
            name = str(info.get("name", "Default Input")) if isinstance(info, dict) else "Default Input"
            dev = AudioDevice(id="sounddevice:default", name=name, backend="sounddevice", is_default=True)
            return (
                "sounddevice",
                None,
                MicrophoneStatus(available=True, device=dev, fallback="none", reason=f"Using sounddevice: {name}"),
            )
        except Exception:
            pass

    if st.available and st.device is not None:
        return (
            "none",
            None,
            MicrophoneStatus(
                available=False,
                device=None,
                fallback="text",
                reason="No audio capture tool found — install pipewire, pulseaudio-utils, or alsa-utils.",
            ),
        )
    return ("none", None, st)


def wav_to_pcm16_mono_16k(wav_path: Path | str) -> bytes:
    """Read a WAV file into 16 kHz mono 16-bit PCM bytes in memory."""
    path = Path(wav_path)
    with wave.open(str(path), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        rate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())

    if channels == 1 and sampwidth == 2 and rate == DEFAULT_SAMPLE_RATE:
        return raw

    # Use numpy for clean resampling/downmix if available, else simple stride fallback
    try:
        import numpy as np

        if sampwidth == 2:
            arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
        elif sampwidth == 4:
            arr = (np.frombuffer(raw, dtype=np.int32).astype(np.float32)) / 65536.0
        else:
            arr = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) * 256.0
        if channels > 1:
            arr = arr.reshape(-1, channels).mean(axis=1)
        if rate != DEFAULT_SAMPLE_RATE and len(arr) > 1:
            new_len = max(1, int(round(len(arr) * DEFAULT_SAMPLE_RATE / float(rate))))
            x_old = np.linspace(0.0, 1.0, len(arr), endpoint=False)
            x_new = np.linspace(0.0, 1.0, new_len, endpoint=False)
            arr = np.interp(x_new, x_old, arr)
        return np.clip(arr, -32768.0, 32767.0).astype(np.int16).tobytes()
    except Exception:
        return raw


def pcm16_to_wav_bytes(pcm: bytes, sample_rate: int = DEFAULT_SAMPLE_RATE) -> bytes:
    """Wrap raw S16_LE mono PCM bytes in a WAV container strictly in memory."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


class MicrophoneStream:
    """In-memory 16 kHz mono S16_LE PCM frame stream with hot-plug and mock injection."""

    def __init__(
        self,
        *,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        frame_ms: int = DEFAULT_FRAME_MS,
        preferred_mic: str = "",
        injected_pcm: bytes | None = None,
        list_devices_fn: Callable[[], list[AudioDevice]] | None = None,
    ) -> None:
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self.frame_bytes = int(sample_rate * (frame_ms / 1000.0)) * 2
        self.preferred_mic = preferred_mic
        self._injected_pcm = injected_pcm
        self._list_devices = list_devices_fn or list_input_devices
        self._proc: subprocess.Popen[bytes] | None = None
        self._running = False
        self._active_device: AudioDevice | None = None

    @property
    def active_device(self) -> AudioDevice | None:
        return self._active_device

    def status(self) -> MicrophoneStatus:
        if self._injected_pcm is not None:
            dev = AudioDevice(id="virtual:injected", name="Virtual Test Mic", backend="virtual", is_default=True)
            return MicrophoneStatus(available=True, device=dev, fallback="none", reason="Injected audio stream")
        return pick_best_input_device(self.preferred_mic, devices=self._list_devices())

    def frames(self) -> Iterator[bytes]:
        """Yield fixed-size PCM frames strictly in memory."""
        if self._injected_pcm is not None:
            self._running = True
            self._active_device = AudioDevice(id="virtual:injected", name="Virtual Test Mic", backend="virtual", is_default=True)
            data = self._injected_pcm
            for idx in range(0, len(data), self.frame_bytes):
                if not self._running:
                    break
                chunk = data[idx : idx + self.frame_bytes]
                if len(chunk) < self.frame_bytes:
                    chunk = chunk + b"\x00" * (self.frame_bytes - len(chunk))
                yield chunk
            self._running = False
            return

        st = self.status()
        if not st.available or st.device is None:
            return
        cmd = build_capture_command(st.device, sample_rate=self.sample_rate)
        if not cmd:
            return

        self._active_device = st.device
        self._running = True
        self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            stdout = self._proc.stdout
            if stdout is None:
                return
            while self._running:
                chunk = stdout.read(self.frame_bytes)
                if not chunk:
                    break
                if len(chunk) < self.frame_bytes:
                    chunk = chunk + b"\x00" * (self.frame_bytes - len(chunk))
                yield chunk
        finally:
            self.stop()

    def stop(self) -> None:
        self._running = False
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.send_signal(signal.SIGINT)
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


class LiveWakeFrameSource:
    """In-memory live microphone frame source for WakeOverlayListener (Upgrade 93 / ADR 0169).

    Captures 16 kHz mono S16_LE 30 ms frames strictly in RAM via pw-record, parec/parecord,
    arecord, sounddevice, or an injected command (for tests). Never writes audio to disk
    and never sends audio over the network.
    """

    def __init__(
        self,
        *,
        preferred_mic: str = "",
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        frame_ms: int = DEFAULT_FRAME_MS,
        command: list[str] | None = None,
        backend_name: str = "",
        probe_fn: Callable[[list[str]], tuple[int, str]] | None = None,
        which_fn: Callable[[str], str | None] | None = None,
        sounddevice_mod: Any = None,
    ) -> None:
        self.preferred_mic = preferred_mic
        self.sample_rate = int(sample_rate)
        self.frame_ms = int(frame_ms)
        self.frame_bytes = int(self.sample_rate * (self.frame_ms / 1000.0)) * 2
        self._custom_command = list(command) if command else None
        self._custom_backend = backend_name
        self._probe_fn = probe_fn
        self._which_fn = which_fn
        self._sounddevice_mod = sounddevice_mod

        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._sd_stream: Any = None
        self._sd_queue: collections.deque[bytes] = collections.deque(maxlen=64)
        self._sd_evt = threading.Event()
        self._pending = bytearray()
        self._running = False
        self.backend: str = "none"
        self.device: AudioDevice | None = None
        self.available: bool = False
        self.status_text: str = "Wake word off"
        self.frames_read: int = 0
        self.bytes_read: int = 0

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> bool:
        """Start live in-memory capture. Returns False cleanly if no mic/tool exists."""
        with self._lock:
            if self._running:
                return True
            self._pending.clear()
            self._sd_queue.clear()
            self._sd_evt.clear()

            if self._custom_command is not None:
                backend = self._custom_backend or os.path.basename(self._custom_command[0])
                cmd: list[str] | None = list(self._custom_command)
                status = MicrophoneStatus(
                    available=True,
                    device=AudioDevice(id="custom", name=backend, backend=backend, is_default=True),
                    fallback="none",
                    reason=f"Live capture via {backend}",
                )
            else:
                backend, cmd, status = detect_capture_backend(
                    self.preferred_mic,
                    sample_rate=self.sample_rate,
                    probe_fn=self._probe_fn,
                    which_fn=self._which_fn,
                    sounddevice_mod=self._sounddevice_mod,
                )

            self.backend = backend
            self.device = status.device
            if not status.available:
                self.available = False
                self.status_text = status.reason
                return False

            if backend == "sounddevice":
                return self._start_sounddevice()

            if not cmd:
                self.available = False
                self.status_text = "No audio capture tool found — type your request instead."
                return False

            try:
                self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except OSError as exc:
                self._proc = None
                self.available = False
                self.status_text = f"Could not start microphone capture ({backend}): {exc}"
                return False

            self._running = True
            self.available = True
            self.status_text = f"Listening locally via {backend}"
            return True

    def _start_sounddevice(self) -> bool:
        sd = self._sounddevice_mod
        if sd is None:
            try:
                import sounddevice as _sd  # type: ignore[import-not-found]
                sd = _sd
            except Exception:
                self.available = False
                self.status_text = "sounddevice is not installed."
                return False
        frame_samples = self.frame_bytes // 2

        def _cb(indata: Any, _frames: int, _time_info: Any, _status: Any) -> None:
            if not self._running:
                return
            self._sd_queue.append(bytes(indata))
            self._sd_evt.set()

        try:
            self._sd_stream = sd.RawInputStream(
                samplerate=self.sample_rate,
                channels=1,
                dtype="int16",
                blocksize=frame_samples,
                callback=_cb,
            )
            self._running = True
            self._sd_stream.start()
            self.available = True
            self.status_text = "Listening locally via sounddevice"
            return True
        except Exception as exc:
            self._running = False
            self._sd_stream = None
            self.available = False
            self.status_text = f"Could not open microphone via sounddevice: {exc}"
            return False

    def read_frame(self, timeout_s: float = 0.05) -> bytes | None:
        """Read one 30 ms PCM frame in memory, waking promptly on stop()."""
        if not self._running:
            return None
        if self.backend == "sounddevice":
            if not self._sd_queue:
                self._sd_evt.wait(timeout=max(0.005, float(timeout_s)))
                self._sd_evt.clear()
            if not self._running or not self._sd_queue:
                return None
            chunk = self._sd_queue.popleft()
            if len(chunk) < self.frame_bytes:
                chunk = chunk + b"\x00" * (self.frame_bytes - len(chunk))
            self.frames_read += 1
            self.bytes_read += len(chunk)
            return chunk[: self.frame_bytes]

        proc = self._proc
        if proc is None or proc.stdout is None:
            return None
        fd = proc.stdout.fileno()
        while self._running and len(self._pending) < self.frame_bytes:
            try:
                ready, _, _ = select.select([fd], [], [], max(0.005, float(timeout_s)))
            except (OSError, ValueError):
                return None
            if not ready:
                return None
            try:
                chunk = os.read(fd, self.frame_bytes - len(self._pending))
            except OSError:
                return None
            if not chunk:
                # EOF from subprocess — reap process and close pipe cleanly
                self._running = False
                try:
                    proc.wait(timeout=0.3)
                except Exception:
                    pass
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except Exception:
                        pass
                if self._pending:
                    pad = bytes(self._pending) + b"\x00" * (self.frame_bytes - len(self._pending))
                    self._pending.clear()
                    self.frames_read += 1
                    self.bytes_read += len(pad)
                    return pad
                return None
            self._pending.extend(chunk)
        if len(self._pending) >= self.frame_bytes:
            out = bytes(self._pending[: self.frame_bytes])
            del self._pending[: self.frame_bytes]
            self.frames_read += 1
            self.bytes_read += len(out)
            return out
        return None

    def stop(self) -> None:
        """Stop live capture immediately and release all OS handles."""
        with self._lock:
            self._running = False
            self._sd_evt.set()
            proc = self._proc
            self._proc = None
            sd_stream = self._sd_stream
            self._sd_stream = None
            self._pending.clear()
            self._sd_queue.clear()

        if sd_stream is not None:
            try:
                sd_stream.stop()
                sd_stream.close()
            except Exception:
                pass

        if proc is not None:
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=1.0)
                else:
                    proc.wait(timeout=0.2)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=0.5)
                except Exception:
                    pass
