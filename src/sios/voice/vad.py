"""Local Voice Activity Detection (VAD) and utterance endpointing.

Pure-Python + optional webrtcvad implementation running 100% locally in memory.
Uses RMS energy + zero-crossing rate + adaptive noise floor + stationary/impulse
rejection (ADR 0189) so CPU overhead during silence stays near 0% even on weak hardware.
"""

from __future__ import annotations

import math
import struct
from collections import deque
from dataclasses import dataclass
from enum import Enum


class EndpointState(str, Enum):
    SILENCE = "silence"
    SPEECH_ACTIVE = "speech_active"
    UTTERANCE_COMPLETE = "utterance_complete"


@dataclass
class VADFrameResult:
    is_speech: bool
    rms: float
    zcr: float
    noise_floor: float
    is_barge_in: bool = False


@dataclass(frozen=True)
class VADTierProfile:
    tier: str
    energy_threshold: float
    noise_margin: float
    onset_confirm_frames: int
    min_speech_ms: int
    silence_timeout_ms: int
    max_speech_zcr: float


def vad_profile_for_tier(tier: str = "mid") -> VADTierProfile:
    """Return noise-hardened VAD/endpointing parameters tuned per hardware tier (ADR 0189)."""
    t = (tier or "mid").strip().lower()
    if t == "weak":
        return VADTierProfile(
            tier="weak",
            energy_threshold=0.018,
            noise_margin=2.2,
            onset_confirm_frames=2,
            min_speech_ms=180,
            silence_timeout_ms=510,
            max_speech_zcr=0.45,
        )
    if t == "strong":
        return VADTierProfile(
            tier="strong",
            energy_threshold=0.015,
            noise_margin=2.0,
            onset_confirm_frames=2,
            min_speech_ms=180,
            silence_timeout_ms=450,
            max_speech_zcr=0.46,
        )
    return VADTierProfile(
        tier="mid",
        energy_threshold=0.016,
        noise_margin=2.1,
        onset_confirm_frames=2,
        min_speech_ms=180,
        silence_timeout_ms=480,
        max_speech_zcr=0.45,
    )


def frame_rms_and_zcr(pcm_frame: bytes) -> tuple[float, float]:
    """Compute normalized RMS (0..1) and zero-crossing rate (0..1) for S16_LE mono PCM."""
    n = len(pcm_frame) // 2
    if n == 0:
        return 0.0, 0.0
    samples = struct.unpack(f"<{n}h", pcm_frame[: n * 2])
    sq_sum = 0.0
    crossings = 0
    prev = samples[0]
    for s in samples:
        sq_sum += float(s) * float(s)
        if (s >= 0 > prev) or (s < 0 <= prev):
            crossings += 1
        prev = s
    rms = math.sqrt(sq_sum / n) / 32768.0
    zcr = crossings / max(1, n - 1)
    return rms, zcr


def frame_peak_and_clipping(pcm_frame: bytes) -> tuple[float, float]:
    """Return (normalized_peak 0..1, clipped_sample_ratio 0..1) for S16_LE mono PCM."""
    n = len(pcm_frame) // 2
    if n == 0:
        return 0.0, 0.0
    samples = struct.unpack(f"<{n}h", pcm_frame[: n * 2])
    peak = 0
    clipped = 0
    for s in samples:
        a = abs(s)
        if a > peak:
            peak = a
        if a >= 32100:
            clipped += 1
    return min(1.0, peak / 32768.0), clipped / float(n)


class VoiceActivityDetector:
    """Adaptive local VAD with optional webrtcvad acceleration, noise calibration, and barge-in threshold."""

    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        energy_threshold: float = 0.015,
        barge_in_threshold: float = 0.045,
        noise_adapt_alpha: float = 0.05,
        noise_margin: float = 2.6,
        max_speech_zcr: float = 0.48,
        aggressiveness: int = 2,
        use_silero: bool = True,
    ) -> None:
        self.sample_rate = sample_rate
        self.energy_threshold = float(energy_threshold)
        self.barge_in_threshold = float(barge_in_threshold)
        self.noise_adapt_alpha = float(noise_adapt_alpha)
        self.noise_margin = max(1.5, float(noise_margin))
        self.max_speech_zcr = float(max_speech_zcr)
        self._noise_floor = energy_threshold * 0.5
        self._calibrated_floor: float | None = None
        self._rms_hist: deque[float] = deque(maxlen=12)
        self._silero_vad = None
        self._webrtc_vad = None
        self._backend = "adaptive-energy"
        if use_silero:
            try:
                from faster_whisper.vad import get_vad_model  # type: ignore[import-not-found]

                self._silero_vad = get_vad_model()
                self._backend = "silero-onnx"
            except Exception:
                self._silero_vad = None
        if self._silero_vad is None:
            try:
                import webrtcvad  # type: ignore[import-not-found]

                self._webrtc_vad = webrtcvad.Vad(max(0, min(3, int(aggressiveness))))
                self._backend = "webrtcvad"
            except Exception:
                self._webrtc_vad = None

    @property
    def noise_floor(self) -> float:
        return self._noise_floor

    @property
    def vad_backend(self) -> str:
        return self._backend

    def calibrate_noise_floor(self, frames: list[bytes]) -> float:
        """Calibrate initial ambient noise floor from room-noise PCM frames (ADR 0189)."""
        rms_vals = [frame_rms_and_zcr(f)[0] for f in frames if f]
        if not rms_vals:
            return self._noise_floor
        rms_vals.sort()
        # Use 60th percentile so brief incidental clicks don't inflate the floor,
        # while steady fan/street hum is captured accurately.
        idx = min(len(rms_vals) - 1, int(len(rms_vals) * 0.6))
        floor = max(0.002, min(0.12, rms_vals[idx]))
        self._noise_floor = floor
        self._calibrated_floor = floor
        self._rms_hist.clear()
        for v in rms_vals[-12:]:
            self._rms_hist.append(v)
        return self._noise_floor

    def reset(self) -> None:
        self._noise_floor = self._calibrated_floor if self._calibrated_floor is not None else self.energy_threshold * 0.5
        self._rms_hist.clear()

    def process_frame(self, pcm_frame: bytes) -> VADFrameResult:
        rms, zcr = frame_rms_and_zcr(pcm_frame)
        self._rms_hist.append(rms)

        # Stationary noise check: steady fan/HVAC/street hum has low variance across frames.
        is_stationary = False
        if len(self._rms_hist) >= 6:
            mean_r = sum(self._rms_hist) / len(self._rms_hist)
            if mean_r > 0.004:
                var_r = sum((x - mean_r) ** 2 for x in self._rms_hist) / len(self._rms_hist)
                cv = math.sqrt(var_r) / max(1e-6, mean_r)
                if cv < 0.14 and rms < max(self.energy_threshold * 2.4, self._noise_floor * 2.1):
                    is_stationary = True
                    # Track steady background hum upward slowly so it doesn't stay latched as speech
                    self._noise_floor = 0.88 * self._noise_floor + 0.12 * mean_r

        # Dynamic threshold stays above background hum while catching normal speech
        dyn_thresh = max(self.energy_threshold, self._noise_floor * self.noise_margin)
        # Speech typically has moderate ZCR (0.01..0.46); pure DC, hiss, or sharp keyboard clacks are filtered
        speech_zcr_ok = 0.005 <= zcr <= self.max_speech_zcr
        energy_speech = (not is_stationary) and rms >= dyn_thresh and (
            speech_zcr_ok or (rms >= dyn_thresh * 2.2 and zcr <= 0.55)
        )

        webrtc_speech = False
        if self._webrtc_vad is not None and len(pcm_frame) in (320, 640, 960):
            try:
                webrtc_speech = bool(self._webrtc_vad.is_speech(pcm_frame, self.sample_rate))
            except Exception:
                webrtc_speech = False

        is_speech = energy_speech or (
            webrtc_speech and (not is_stationary) and speech_zcr_ok and rms >= max(self.energy_threshold * 0.75, self._noise_floor * 1.9)
        )
        if not is_speech:
            alpha = self.noise_adapt_alpha if rms <= self._noise_floor * 1.6 else self.noise_adapt_alpha * 0.4
            self._noise_floor = (1.0 - alpha) * self._noise_floor + alpha * rms
        is_barge_in = is_speech and rms >= max(self.barge_in_threshold, self._noise_floor * 4.0)
        return VADFrameResult(
            is_speech=is_speech,
            rms=round(rms, 5),
            zcr=round(zcr, 4),
            noise_floor=round(self._noise_floor, 5),
            is_barge_in=is_barge_in,
        )


class EndpointingStateMachine:
    """Buffers speech with pre-roll and emits complete utterances on trailing silence."""

    def __init__(
        self,
        *,
        frame_ms: int = 30,
        pre_roll_ms: int = 600,
        min_speech_ms: int = 180,
        silence_timeout_ms: int = 450,
        adaptive: bool = True,
        short_utterance_timeout_ms: int = 600,
        max_utterance_ms: int = 15000,
        onset_confirm_frames: int = 2,
        vad: VoiceActivityDetector | None = None,
    ) -> None:
        self.frame_ms = max(10, int(frame_ms))
        self.pre_roll_frames = max(1, int(pre_roll_ms // self.frame_ms))
        self.min_speech_frames = max(1, int(min_speech_ms // self.frame_ms))
        self.onset_confirm_frames = max(1, int(onset_confirm_frames))
        if int(silence_timeout_ms) == 450:
            try:
                from sios.accessibility.settings import endpoint_window_ms

                silence_timeout_ms = endpoint_window_ms()
            except Exception:
                pass
        self.silence_timeout_frames = max(1, int(silence_timeout_ms // self.frame_ms))
        self.adaptive = bool(adaptive)
        self.short_utterance_frames = max(1, int(900 // self.frame_ms))
        self.short_utterance_timeout_frames = max(
            self.silence_timeout_frames, int(short_utterance_timeout_ms // self.frame_ms)
        )
        self.max_utterance_frames = max(10, int(max_utterance_ms // self.frame_ms))
        self.vad = vad or VoiceActivityDetector()

        self.state = EndpointState.SILENCE
        self._pre_roll: deque[bytes] = deque(maxlen=self.pre_roll_frames)
        self._buffer: list[bytes] = []
        self._speech_frames = 0
        self._silence_frames = 0
        self._onset_streak = 0

    @property
    def silence_frames(self) -> int:
        return self._silence_frames

    @property
    def hangover_ms(self) -> float:
        return float(self.silence_timeout_frames * self.frame_ms)

    def buffered_pcm(self) -> bytes:
        return b"".join(self._buffer)

    def buffered_frame_count(self) -> int:
        return len(self._buffer)

    def reset(self) -> None:
        self.state = EndpointState.SILENCE
        self._pre_roll.clear()
        self._buffer.clear()
        self._speech_frames = 0
        self._silence_frames = 0
        self._onset_streak = 0
        self.vad.reset()

    def feed(self, pcm_frame: bytes) -> tuple[VADFrameResult, bytes | None]:
        """Feed one PCM frame; returns (vad_result, completed_utterance_pcm_or_None)."""
        res = self.vad.process_frame(pcm_frame)

        if self.state == EndpointState.SILENCE:
            self._pre_roll.append(pcm_frame)
            if res.is_speech:
                self._onset_streak += 1
                if self._onset_streak >= self.onset_confirm_frames:
                    self.state = EndpointState.SPEECH_ACTIVE
                    self._buffer = list(self._pre_roll)
                    self._speech_frames = self._onset_streak
                    self._silence_frames = 0
                    self._onset_streak = 0
            else:
                self._onset_streak = 0
            return res, None

        # SPEECH_ACTIVE
        self._buffer.append(pcm_frame)
        if res.is_speech:
            self._speech_frames += 1
            self._silence_frames = 0
        else:
            self._silence_frames += 1

        # Adaptive endpointing (ADR 0058): short utterances (< 0.9 s of speech,
        # e.g. "yes" followed by a pause) get a longer hangover so they are not
        # cut mid-phrase; longer commands end after the tighter 450 ms hangover.
        timeout_frames = self.silence_timeout_frames
        if self.adaptive and self._speech_frames < self.short_utterance_frames:
            timeout_frames = self.short_utterance_timeout_frames
        reached_end = (
            self._silence_frames >= timeout_frames
            or len(self._buffer) >= self.max_utterance_frames
        )
        if reached_end:
            utterance = b"".join(self._buffer) if self._speech_frames >= self.min_speech_frames else None
            self.reset()
            if utterance is not None:
                self.state = EndpointState.UTTERANCE_COMPLETE
                # Immediately return to SILENCE for the next utterance while returning PCM
                self.state = EndpointState.SILENCE
            return res, utterance

        return res, None

    def flush(self) -> bytes | None:
        """Finalize any in-progress utterance (e.g. when stream ends or PTT is released)."""
        if self._speech_frames >= self.min_speech_frames and self._buffer:
            utterance = b"".join(self._buffer)
            self.reset()
            return utterance
        self.reset()
        return None
