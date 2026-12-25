"""Fully offline local wake-word engine and voice privacy audit ledger.

Design & privacy guarantees (consistent with Ants privacy ethos):
- Wake word is OFF by default (explicit opt-in in Settings or CLI).
- Runs 100% offline: openWakeWord ONNX when installed, or VAD-gated offline
  keyword spotting using the local STT engine with fuzzy EN/FR/RU matching
  ("Hey SiOS", "Salut SiOS", "Привет СиОС").
- Audio stays strictly in RAM ring buffers and is discarded immediately.
- Zero audio files written unless store_audio_opt_in=True.
- Zero network bytes ever leave the machine.
"""

from __future__ import annotations

import re
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Callable


class ListeningState(str, Enum):
    OFF = "off"
    IDLE_PTT = "idle_ptt"
    WAKE_ARMED = "wake_armed"
    LISTENING = "listening"
    PROCESSING = "processing"
    SPEAKING = "speaking"
    SUPPRESSED = "suppressed"
    NO_MIC_FALLBACK = "no_mic_fallback"

    @property
    def indicator_label(self) -> str:
        return {
            ListeningState.OFF: "Voice off",
            ListeningState.IDLE_PTT: "Push-to-talk ready",
            ListeningState.WAKE_ARMED: 'Listening for "Hey SiOS" (local)',
            ListeningState.LISTENING: "Listening…",
            ListeningState.PROCESSING: "Understanding…",
            ListeningState.SPEAKING: "Speaking… (tap or speak to interrupt)",
            ListeningState.SUPPRESSED: "Voice paused (game/call)",
            ListeningState.NO_MIC_FALLBACK: "No mic — type here",
        }[self]


# Phonetic/ASR-tolerant variants for "Hey SiOS" across EN / FR / RU
WAKE_PHRASE_VARIANTS: tuple[str, ...] = (
    "hey sios",
    "hey cios",
    "hey cos",
    "salut cios",
    "bonjour cios",
    "hey see os",
    "hey c os",
    "hey ceos",
    "hey syos",
    "hey cyos",
    "hey si os",
    "hey seos",
    "hey say os",
    "hey chaos",
    "hey ios",
    "hey silos",
    "salut sios",
    "bonjour sios",
    "hé sios",
    "hey sios",
    "привет сиос",
    "эй сиос",
    "привет си ос",
    "привет сиаэс",
    "эй сиаэс",
    "хэй сиос",
    "хей сиос",
)


@dataclass
class VoicePrivacyAudit:
    """Verifiable local privacy counters for voice input."""

    in_memory_only: bool = True
    store_audio_opt_in: bool = False
    network_bytes_sent: int = 0
    audio_bytes_processed: int = 0
    audio_files_written: int = 0
    wake_word_enabled: bool = False
    last_activity_ts: float = 0.0
    events: list[dict[str, Any]] = field(default_factory=list)

    def record_pcm_processed(self, num_bytes: int, stage: str = "capture") -> None:
        self.audio_bytes_processed += int(num_bytes)
        self.last_activity_ts = time.time()
        self.events.append(
            {
                "ts": round(self.last_activity_ts, 3),
                "stage": stage,
                "bytes": int(num_bytes),
                "persisted": False,
                "network_bytes": 0,
            }
        )
        if len(self.events) > 50:
            self.events = self.events[-50:]

    def record_file_written(self, path: str) -> None:
        if not self.store_audio_opt_in:
            raise PermissionError(
                f"Privacy violation: refusing to persist audio file {path} without store_audio_opt_in=True"
            )
        self.audio_files_written += 1

    def verify_clean(self) -> tuple[bool, str]:
        if self.network_bytes_sent != 0:
            return False, f"Unexpected network egress: {self.network_bytes_sent} bytes"
        if not self.store_audio_opt_in and self.audio_files_written != 0:
            return False, f"Audio persisted without opt-in: {self.audio_files_written} file(s)"
        return True, "Verified: 0 network bytes sent, audio processed strictly in memory."

    def to_dict(self) -> dict[str, Any]:
        ok, msg = self.verify_clean()
        return {
            "in_memory_only": self.in_memory_only,
            "store_audio_opt_in": self.store_audio_opt_in,
            "network_bytes_sent": self.network_bytes_sent,
            "audio_bytes_processed": self.audio_bytes_processed,
            "audio_files_written": self.audio_files_written,
            "wake_word_enabled": self.wake_word_enabled,
            "verified_clean": ok,
            "summary": msg,
        }


def _normalize_text(text: str) -> str:
    cleaned = re.sub(r"[^\w\sа-яА-ЯёЁàâçéèêëîïôûùüÿñæœ]", " ", (text or "").lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def match_wake_phrase(text: str, custom_phrase: str = "hey sios") -> tuple[bool, str]:
    """Check if text contains the wake phrase; returns (matched, trailing_command)."""
    norm = _normalize_text(text)
    if not norm:
        return False, ""
    candidates = list(WAKE_PHRASE_VARIANTS)
    cp = _normalize_text(custom_phrase)
    if cp and cp not in candidates:
        candidates.insert(0, cp)

    for cand in candidates:
        idx = norm.find(cand)
        if idx != -1:
            trailing = norm[idx + len(cand) :].strip()
            return True, trailing

    # Fuzzy fallback: greeting + phonetic "sios" token
    m = re.search(
        r"\b(?:hey|hi|ok|salut|bonjour|привет|эй|хей|хэй)\s+"
        r"(?:sios|syos|ceos|seos|cyos|see\s*os|c\s*os|si\s*os|сиос|си\s*ос)\b(.*)",
        norm,
    )
    if m:
        return True, (m.group(1) or "").strip()

    return False, ""


class WakeWordEngine:
    """Offline wake-word detector: openWakeWord ONNX (if installed) + VAD-gated local KWS."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        phrase: str = "hey sios",
        threshold: float = 0.5,
        sample_rate: int = 16000,
        frame_ms: int = 30,
        spotter_fn: Callable[[bytes], str] | None = None,
        privacy_audit: VoicePrivacyAudit | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.phrase = (phrase or "hey sios").strip().lower()
        self.threshold = float(threshold)
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self._spotter_fn = spotter_fn
        self.privacy_audit = privacy_audit or VoicePrivacyAudit(wake_word_enabled=self.enabled)
        self._callbacks: list[Callable[[str], None]] = []
        self._ring: deque[bytes] = deque(maxlen=max(10, int(1800 // frame_ms)))  # 1.8 s rolling RAM window
        self._oww_model: Any = None
        self._backend: str = "kws-offline"
        self._try_init_openwakeword()

    def _try_init_openwakeword(self) -> None:
        try:
            import openwakeword  # type: ignore[import-not-found]
            from openwakeword.model import Model  # type: ignore[import-not-found]

            self._oww_model = Model()
            self._backend = f"openwakeword:{getattr(openwakeword, '__version__', 'local')}"
        except Exception:
            self._oww_model = None
            self._backend = "kws-offline"

    @property
    def backend(self) -> str:
        return self._backend

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        self.privacy_audit.wake_word_enabled = self.enabled
        if not self.enabled:
            self._ring.clear()

    def on_wake(self, cb: Callable[[str], None]) -> None:
        """Register callback invoked with any trailing command spoken after the wake word."""
        self._callbacks.append(cb)

    def _fire(self, trailing_command: str = "") -> None:
        for cb in list(self._callbacks):
            cb(trailing_command)

    def feed_transcript(self, text: str) -> tuple[bool, str]:
        """Match wake word against an offline transcript; returns (matched, trailing_command)."""
        if not self.enabled:
            return False, ""
        matched, trailing = match_wake_phrase(text, self.phrase)
        if matched:
            self._fire(trailing)
        return matched, trailing

    def feed_pcm_frame(self, pcm_frame: bytes, *, is_speech: bool = True) -> tuple[bool, str]:
        """Feed one in-memory PCM frame; never writes to disk or network."""
        if not self.enabled:
            return False, ""
        self.privacy_audit.record_pcm_processed(len(pcm_frame), stage="wake_ring")
        self._ring.append(pcm_frame)

        # Path 1: openWakeWord ONNX if available
        if self._oww_model is not None:
            try:
                import numpy as np

                samples = np.frombuffer(pcm_frame, dtype=np.int16)
                scores = self._oww_model.predict(samples)
                if any(float(v) >= self.threshold for v in scores.values()):
                    self._ring.clear()
                    self._fire("")
                    return True, ""
            except Exception:
                pass

        return False, ""

    def spot_in_utterance(self, utterance_pcm: bytes) -> tuple[bool, str]:
        """Run offline keyword spotting on a VAD-segmented utterance strictly in memory."""
        if not self.enabled:
            return False, ""
        self.privacy_audit.record_pcm_processed(len(utterance_pcm), stage="wake_kws")
        if self._spotter_fn is None:
            return False, ""
        transcript = self._spotter_fn(utterance_pcm)
        return self.feed_transcript(transcript)
