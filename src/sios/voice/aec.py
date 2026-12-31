"""Acoustic Echo Cancellation (PipeWire WebRTC AEC), self-voice rejection, and audio status (ADR 0189).

Runs 100% locally in memory. Zero audio bytes are ever written to disk or sent
over the network. No elevated privileges or shell invocation.
"""

from __future__ import annotations

import json
import math
import os
import struct
import time
import wave
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from sios.core.atomic import write_atomic_json
from sios.voice.vad import frame_rms_and_zcr

SIOS_AEC_SOURCE = "sios-aec-source"
SIOS_AEC_SINK = "sios-aec-sink"
PIPEWIRE_AEC_CONF_PATH = Path("/etc/pipewire/pipewire.conf.d/60-sios-echo-cancel.conf")
DEFAULT_SAMPLE_RATE = 16000
DEFAULT_FRAME_SAMPLES = 480  # 30 ms at 16 kHz


def render_pipewire_aec_conf() -> str:
    """Return PipeWire drop-in config enabling WebRTC AEC + noise suppression for SiOS."""
    return """# SiOS real-mic acoustic echo cancellation & noise suppression (ADR 0189)
context.modules = [
  { name = libpipewire-module-echo-cancel
    args = {
      library.name = aec/libspa-aec-webrtc
      node.latency = 480/16000
      aec.args = {
        webrtc.gain_control = true
        webrtc.extended_filter = true
        webrtc.noise_suppression = true
        webrtc.high_pass_filter = true
        webrtc.voice_detection = true
      }
      capture.props = {
        node.name = "sios-aec-capture"
        node.description = "SiOS Echo-Cancel Mic Input"
        node.passive = true
      }
      source.props = {
        node.name = "sios-aec-source"
        node.description = "SiOS Echo-Cancelled Microphone"
        media.class = Audio/Source
        audio.rate = 16000
        audio.channels = 1
      }
      sink.props = {
        node.name = "sios-aec-sink"
        node.description = "SiOS Echo-Cancel Speaker Reference"
        media.class = Audio/Sink
      }
      playback.props = {
        node.name = "sios-aec-playback"
        node.description = "SiOS Echo-Cancel Output"
        node.passive = true
      }
    }
  }
]
"""

@dataclass(frozen=True)
class AECStatus:
    enabled: bool
    active: bool
    backend: str  # "pipewire-webrtc" | "software-half-duplex" | "pause-capture" | "off"
    source_node: str = ""
    sink_node: str = ""
    reason: str = ""

    @property
    def label(self) -> str:
        if not self.enabled or self.backend == "off":
            return "Off"
        if self.active and self.backend == "pipewire-webrtc":
            return "On (PipeWire WebRTC)"
        if self.backend == "pause-capture":
            return "Fallback (Pause mic while speaking)"
        return "Fallback (Half-duplex self-voice guard)"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["label"] = self.label
        return data


def detect_pipewire_aec(
    devices: list[Any] | None = None,
    *,
    probe_fn: Callable[[list[str]], tuple[int, str]] | None = None,
) -> AECStatus:
    """Check whether PipeWire's echo-cancel source/sink nodes are active."""
    source_node = ""
    sink_node = ""

    if devices is not None:
        for d in devices:
            dev_id = str(getattr(d, "id", "") or "")
            if not getattr(d, "available", True) or getattr(d, "is_monitor", False):
                continue
            low = dev_id.lower()
            if dev_id == SIOS_AEC_SOURCE or "echo-cancel" in low or "echo_cancel" in low or "aec-source" in low:
                source_node = dev_id
                break

    if probe_fn is not None or devices is None:
        if probe_fn is None:
            from sios.voice.capture import _run_probe

            probe_fn = _run_probe
        if not source_node:
            rc_src, src_out = probe_fn(["pactl", "list", "short", "sources"])
            if rc_src == 0 and src_out:
                for line in src_out.splitlines():
                    parts = line.split("\t")
                    if len(parts) < 2:
                        continue
                    name = parts[1].strip()
                    low = name.lower()
                    if name.endswith(".monitor"):
                        continue
                    if name == SIOS_AEC_SOURCE or "echo-cancel" in low or "echo_cancel" in low or "aec-source" in low:
                        source_node = name
                        break
        rc_sink, sink_out = probe_fn(["pactl", "list", "short", "sinks"])
        if rc_sink == 0 and sink_out:
            for line in sink_out.splitlines():
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                name = parts[1].strip()
                low = name.lower()
                if name == SIOS_AEC_SINK or "echo-cancel" in low or "echo_cancel" in low or "aec-sink" in low:
                    sink_node = name
                    break

    if source_node:
        return AECStatus(
            enabled=True,
            active=True,
            backend="pipewire-webrtc",
            source_node=source_node,
            sink_node=sink_node,
            reason=f"PipeWire echo-cancel active ({source_node})",
        )
    return AECStatus(
        enabled=True,
        active=False,
        backend="software-half-duplex",
        source_node="",
        sink_node="",
        reason="PipeWire echo-cancel node not active; using software fallback",
    )


def choose_aec_strategy(
    cfg: Any,
    aec_status: AECStatus | None = None,
    *,
    hardware_tier: str = "mid",
) -> AECStatus:
    """Resolve effective AEC mode (PipeWire WebRTC or automatic fallback)."""
    enabled = bool(getattr(cfg, "echo_cancel_enabled", True))
    fallback_mode = str(getattr(cfg, "aec_fallback_mode", "auto") or "auto").strip().lower()
    if not enabled or fallback_mode == "off":
        return AECStatus(
            enabled=False,
            active=False,
            backend="off",
            reason="Echo cancellation disabled in voice settings",
        )
    if aec_status is not None and aec_status.active:
        return aec_status
    if fallback_mode == "pause_capture" or (fallback_mode == "auto" and hardware_tier == "weak"):
        return AECStatus(
            enabled=True,
            active=False,
            backend="pause-capture",
            reason="Echo-cancel node unavailable on weak tier; pausing mic capture during TTS",
        )
    return AECStatus(
        enabled=True,
        active=False,
        backend="software-half-duplex",
        reason="Echo-cancel node unavailable; using TTS reference self-voice rejection",
    )


def _resample_mono_s16(samples: list[int], src_rate: int, dst_rate: int = DEFAULT_SAMPLE_RATE) -> list[int]:
    if not samples or src_rate <= 0:
        return []
    if src_rate == dst_rate:
        return samples
    ratio = src_rate / float(dst_rate)
    out_len = max(1, int(len(samples) / ratio))
    n = len(samples)
    out: list[int] = []
    for i in range(out_len):
        pos = i * ratio
        idx = int(pos)
        if idx >= n - 1:
            out.append(samples[-1])
        else:
            frac = pos - idx
            val = samples[idx] * (1.0 - frac) + samples[idx + 1] * frac
            out.append(int(max(-32768, min(32767, round(val)))))
    return out


class PlaybackReference:
    """In-memory reference of currently playing TTS audio for self-voice rejection."""

    def __init__(
        self,
        *,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        max_frames: int = 12,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self._clock = clock
        self._stream_frames: deque[bytes] = deque(maxlen=max(2, int(max_frames)))
        self._wav_pcm: bytes = b""
        self._started_at: float = 0.0
        self._active: bool = False

    @property
    def active(self) -> bool:
        return self._active and (bool(self._stream_frames) or bool(self._wav_pcm))

    def load_wav(self, path: Path | str, *, started_at: float | None = None) -> bool:
        """Decode a local TTS WAV into 16 kHz mono S16_LE PCM in memory."""
        try:
            with wave.open(str(path), "rb") as wf:
                nch = wf.getnchannels()
                sw = wf.getsampwidth()
                sr = wf.getframerate()
                raw = wf.readframes(wf.getnframes())
        except Exception:
            return False
        if sw != 2 or not raw:
            return False
        total = len(raw) // 2
        ints = list(struct.unpack(f"<{total}h", raw[: total * 2]))
        if nch > 1:
            mono = [
                int(sum(ints[i : i + nch]) / nch)
                for i in range(0, len(ints) - nch + 1, nch)
            ]
        else:
            mono = ints
        resampled = _resample_mono_s16(mono, sr, self.sample_rate)
        self._wav_pcm = struct.pack(f"<{len(resampled)}h", *resampled)
        self._started_at = self._clock() if started_at is None else float(started_at)
        self._active = True
        return True

    def push_frame(self, pcm_frame: bytes) -> None:
        """Push a 16 kHz mono S16_LE reference frame (streaming/synthetic tests)."""
        if pcm_frame:
            self._stream_frames.append(pcm_frame)
            self._active = True

    def recent_window(
        self,
        *,
        window_ms: int = 90,
        now: float | None = None,
    ) -> bytes:
        """Return recent TTS reference PCM covering acoustic loopback delay."""
        if not self._active:
            return b""
        if self._stream_frames:
            return b"".join(self._stream_frames)
        if not self._wav_pcm:
            return b""
        t = self._clock() if now is None else float(now)
        elapsed_s = max(0.0, t - self._started_at)
        end_sample = int(elapsed_s * self.sample_rate)
        win_samples = int(self.sample_rate * max(30, window_ms) / 1000)
        start_sample = max(0, end_sample - win_samples)
        # Allow small lookahead for OS audio buffer jitter
        end_sample = min(len(self._wav_pcm) // 2, end_sample + DEFAULT_FRAME_SAMPLES)
        if start_sample >= end_sample:
            return b""
        return self._wav_pcm[start_sample * 2 : end_sample * 2]

    def clear(self) -> None:
        self._stream_frames.clear()
        self._wav_pcm = b""
        self._started_at = 0.0
        self._active = False


@dataclass(frozen=True)
class BargeInDecision:
    triggered: bool
    is_user_voice: bool
    mic_rms: float
    ref_rms: float
    max_corr: float
    residual_rms: float
    consecutive_frames: int
    reason: str


def _max_normalized_correlation(
    mic_samples: tuple[int, ...],
    ref_samples: tuple[int, ...],
    *,
    max_lag_samples: int = 720,
) -> float:
    """Fast coarse-to-fine max absolute normalized correlation between mic and TTS reference."""
    n = len(mic_samples)
    m = len(ref_samples)
    if n < 32 or m < n:
        return 0.0

    # Coarse search at 1/4 rate (4 kHz)
    step_ds = 4
    mic_ds = mic_samples[::step_ds]
    ref_ds = ref_samples[::step_ds]
    nd = len(mic_ds)
    md = len(ref_ds)
    if nd < 8 or md < nd:
        return 0.0

    mic_energy = sum(float(x) * float(x) for x in mic_ds)
    if mic_energy <= 1e-6:
        return 0.0

    max_offset = min(md - nd, max(1, max_lag_samples // step_ds))
    # Search from the end of ref_ds backwards (most recent playback first)
    base = md - nd
    best_corr = 0.0
    best_lag_ds = 0
    for lag in range(0, max_offset + 1, 2):
        off = base - lag
        if off < 0:
            break
        dot = 0.0
        ref_e = 0.0
        for i in range(nd):
            r = float(ref_ds[off + i])
            dot += float(mic_ds[i]) * r
            ref_e += r * r
        if ref_e <= 1e-6:
            continue
        corr = abs(dot) / math.sqrt(mic_energy * ref_e)
        if corr > best_corr:
            best_corr = corr
            best_lag_ds = lag

    # Fine refinement around best coarse lag at 1/2 rate (8 kHz)
    mic_f = mic_samples[::2]
    ref_f = ref_samples[::2]
    nf = len(mic_f)
    mf = len(ref_f)
    mic_ef = sum(float(x) * float(x) for x in mic_f)
    if mic_ef <= 1e-6 or mf < nf:
        return min(1.0, best_corr)
    base_f = mf - nf
    center = best_lag_ds * 2
    lo = max(0, center - 6)
    hi = min(base_f, center + 6)
    for lag in range(lo, hi + 1):
        off = base_f - lag
        dot = 0.0
        ref_e = 0.0
        for i in range(nf):
            r = float(ref_f[off + i])
            dot += float(mic_f[i]) * r
            ref_e += r * r
        if ref_e <= 1e-6:
            continue
        corr = abs(dot) / math.sqrt(mic_ef * ref_e)
        if corr > best_corr:
            best_corr = corr

    return min(1.0, best_corr)


class SelfVoiceRejector:
    """Rejects SiOS's own TTS leakage during playback while passing user barge-in speech."""

    def __init__(
        self,
        *,
        min_speech_frames: int = 4,
        min_barge_rms: float = 0.030,
        half_duplex_rms: float = 0.045,
        residual_threshold: float = 0.024,
        max_echo_corr: float = 0.86,
        min_residual_ref_ratio: float = 0.35,
        noise_floor: float = 0.008,
    ) -> None:
        self.min_speech_frames = max(1, int(min_speech_frames))
        self.min_barge_rms = float(min_barge_rms)
        self.half_duplex_rms = float(half_duplex_rms)
        self.residual_threshold = float(residual_threshold)
        self.max_echo_corr = float(max_echo_corr)
        self.min_residual_ref_ratio = float(min_residual_ref_ratio)
        self.noise_floor = float(noise_floor)
        self._consecutive = 0

    def reset(self) -> None:
        self._consecutive = 0

    def set_noise_floor(self, noise_floor: float) -> None:
        self.noise_floor = max(0.001, float(noise_floor))

    def process_frame(
        self,
        mic_frame: bytes,
        *,
        ref_window: bytes = b"",
        pipewire_aec_active: bool = False,
    ) -> BargeInDecision:
        mic_rms, mic_zcr = frame_rms_and_zcr(mic_frame)
        ref_rms = frame_rms_and_zcr(ref_window)[0] if ref_window else 0.0
        speech_zcr = 0.005 <= mic_zcr <= 0.50

        max_corr = 0.0
        residual_rms = mic_rms
        is_user = False
        reason = "quiet"

        if ref_window and ref_rms >= 0.005 and len(mic_frame) >= 64 and len(ref_window) >= len(mic_frame):
            n_mic = len(mic_frame) // 2
            n_ref = len(ref_window) // 2
            mic_s = struct.unpack(f"<{n_mic}h", mic_frame[: n_mic * 2])
            ref_s = struct.unpack(f"<{n_ref}h", ref_window[: n_ref * 2])
            max_corr = _max_normalized_correlation(mic_s, ref_s)
            residual_rms = mic_rms * math.sqrt(max(0.0, 1.0 - max_corr * max_corr))

            min_rms = max(self.min_barge_rms, self.noise_floor * 3.0)
            min_res = max(self.residual_threshold, self.noise_floor * 2.8, ref_rms * self.min_residual_ref_ratio)
            if not speech_zcr:
                reason = "non_speech_zcr"
            elif max_corr >= self.max_echo_corr:
                reason = "tts_echo_correlated"
            elif mic_rms < min_rms:
                reason = "below_barge_rms"
            elif residual_rms < min_res:
                reason = "below_residual_gate"
            else:
                is_user = True
                reason = "user_speech_over_tts"
        else:
            # No active TTS reference available (or silent gap): half-duplex energy + duration gate
            thresh = self.half_duplex_rms if pipewire_aec_active else max(self.half_duplex_rms, self.noise_floor * 4.0)
            if mic_rms >= thresh and speech_zcr:
                is_user = True
                reason = "aec_barge_in" if pipewire_aec_active else "half_duplex_barge_in"
            else:
                reason = "below_half_duplex_threshold"

        if is_user:
            self._consecutive += 1
        else:
            self._consecutive = 0

        needed = max(2, self.min_speech_frames - 1) if pipewire_aec_active else self.min_speech_frames
        triggered = self._consecutive >= needed
        return BargeInDecision(
            triggered=triggered,
            is_user_voice=is_user,
            mic_rms=round(mic_rms, 5),
            ref_rms=round(ref_rms, 5),
            max_corr=round(max_corr, 4),
            residual_rms=round(residual_rms, 5),
            consecutive_frames=self._consecutive,
            reason=reason,
        )


def voice_status_path(base_dir: Path | None = None) -> Path:
    root = Path(base_dir) if base_dir is not None else Path(os.environ.get("SIOS_HOME") or (Path.home() / ".sios"))
    return root / "voice_status.json"


def save_voice_runtime_status(data: dict[str, Any], base_dir: Path | None = None) -> None:
    """Persist non-audio voice hardware/level status for Control Center (zero audio bytes)."""
    path = voice_status_path(base_dir)
    payload = {
        "aec_active": bool(data.get("aec_active", False)),
        "aec_backend": str(data.get("aec_backend", "software-half-duplex")),
        "aec_label": str(data.get("aec_label", "Fallback (Half-duplex self-voice guard)")),
        "chosen_mic": str(data.get("chosen_mic", "")),
        "mic_name": str(data.get("mic_name", "")),
        "level_status": str(data.get("level_status", "unchecked")),
        "level_label": str(data.get("level_label", "Not checked yet")),
        "last_rms": round(float(data.get("last_rms", 0.0)), 5),
        "last_peak": round(float(data.get("last_peak", 0.0)), 5),
        "noise_floor": round(float(data.get("noise_floor", 0.0)), 5),
        "message": str(data.get("message", "")),
        "updated_at": round(time.time(), 1),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic_json(path, payload)
    except OSError:
        pass


def load_voice_runtime_status(base_dir: Path | None = None) -> dict[str, Any]:
    """Read last recorded voice hardware/level status without probing audio devices."""
    path = voice_status_path(base_dir)
    default = {
        "aec_active": False,
        "aec_backend": "software-half-duplex",
        "aec_label": "Auto (checked when mic opens)",
        "chosen_mic": "",
        "mic_name": "Auto-select on first use",
        "level_status": "unchecked",
        "level_label": "Not checked yet",
        "last_rms": 0.0,
        "last_peak": 0.0,
        "noise_floor": 0.0,
        "message": "",
        "updated_at": 0.0,
    }
    if not path.is_file():
        return default
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            default.update(loaded)
    except (OSError, json.JSONDecodeError):
        pass
    return default
