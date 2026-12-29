"""Local Voice Activity Detection (VAD) and utterance endpointing.

Pure-Python + optional webrtcvad implementation running 100% locally in memory.
Uses RMS energy + zero-crossing rate + adaptive noise floor so CPU overhead
during silence stays near 0% even on weak hardware.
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


class VoiceActivityDetector:
    """Adaptive local VAD with optional webrtcvad acceleration and barge-in threshold."""

    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        energy_threshold: float = 0.015,
        barge_in_threshold: float = 0.045,
        noise_adapt_alpha: float = 0.05,
        aggressiveness: int = 2,
        use_silero: bool = True,
    ) -> None:
        self.sample_rate = sample_rate
        self.energy_threshold = float(energy_threshold)
        self.barge_in_threshold = float(barge_in_threshold)
        self.noise_adapt_alpha = float(noise_adapt_alpha)
        self._noise_floor = energy_threshold * 0.5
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

    def reset(self) -> None:
        self._noise_floor = self.energy_threshold * 0.5

    def process_frame(self, pcm_frame: bytes) -> VADFrameResult:
        rms, zcr = frame_rms_and_zcr(pcm_frame)
        # Dynamic threshold stays above background hum while catching normal speech
        dyn_thresh = max(self.energy_threshold, self._noise_floor * 2.4)
        # Speech typically has moderate ZCR (0.01..0.45); pure DC or ultra-high hiss is filtered
        energy_speech = rms >= dyn_thresh and (0.005 <= zcr <= 0.55 or rms >= dyn_thresh * 1.8)

        webrtc_speech = False
        if self._webrtc_vad is not None and len(pcm_frame) in (320, 640, 960):
            try:
                webrtc_speech = bool(self._webrtc_vad.is_speech(pcm_frame, self.sample_rate))
            except Exception:
                webrtc_speech = False

        is_speech = energy_speech or (webrtc_speech and rms >= self.energy_threshold * 0.7)
        if not is_speech:
            self._noise_floor = (
                (1.0 - self.noise_adapt_alpha) * self._noise_floor
                + self.noise_adapt_alpha * rms
            )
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
        vad: VoiceActivityDetector | None = None,
    ) -> None:
        self.frame_ms = max(10, int(frame_ms))
        self.pre_roll_frames = max(1, int(pre_roll_ms // self.frame_ms))
        self.min_speech_frames = max(1, int(min_speech_ms // self.frame_ms))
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
        self.vad.reset()

    def feed(self, pcm_frame: bytes) -> tuple[VADFrameResult, bytes | None]:
        """Feed one PCM frame; returns (vad_result, complete_utterance_pcm_or_None)."""
        res = self.vad.process_frame(pcm_frame)

        if self.state == EndpointState.SILENCE:
            self._pre_roll.append(pcm_frame)
            if res.is_speech:
                self.state = EndpointState.SPEECH_ACTIVE
                self._buffer = list(self._pre_roll)
                self._speech_frames = 1
                self._silence_frames = 0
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
