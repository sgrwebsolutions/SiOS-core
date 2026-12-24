"""Local microphone capture via PipeWire / PulseAudio / ALSA with hot-plug and text fallback.

Privacy invariant:
- Audio is streamed strictly in memory as 16 kHz mono signed 16-bit PCM.
- Zero audio files are written to disk unless the user explicitly opts in
  (store_audio_opt_in=True).
- Zero audio bytes ever leave the machine.
"""

from __future__ import annotations

import io
import re
import shutil
import signal
import subprocess
import threading
import time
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


def pick_best_input_device(
    preferred: str = "",
    *,
    devices: list[AudioDevice] | None = None,
    probe_fn: Callable[[list[str]], tuple[int, str]] | None = None,
) -> MicrophoneStatus:
    """Auto-pick the best non-monitor microphone, or return graceful text fallback."""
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

    for d in real_mics:
        if d.is_default:
            return MicrophoneStatus(
                available=True,
                device=d,
                fallback="none",
                reason=f"Auto-picked default microphone ({d.backend}): {d.name}",
            )

    chosen = real_mics[0]
    return MicrophoneStatus(
        available=True,
        device=chosen,
        fallback="none",
        reason=f"Auto-picked microphone ({chosen.backend}): {chosen.name}",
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
) -> list[str] | None:
    """Return a raw 16-bit mono PCM capture command streaming to stdout."""
    if device.backend == "pipewire" and shutil.which("pw-record"):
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
    if device.backend in ("pipewire", "pulseaudio") and shutil.which("parecord"):
        return [
            "parecord",
            f"--device={device.id}",
            f"--rate={sample_rate}",
            "--channels=1",
            "--format=s16le",
            "--raw",
        ]
    if shutil.which("arecord"):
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
