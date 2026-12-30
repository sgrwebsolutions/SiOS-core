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
    CONVERSATION_ACTIVE = "conversation_active"
    FOLLOW_UP = "follow_up"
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
            ListeningState.CONVERSATION_ACTIVE: "In conversation — listening (tap mic or say 'bye' to end)",
            ListeningState.FOLLOW_UP: "Listening for follow-up… (no wake word needed)",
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
    "a-c-o-s",
    "a c o s",
    "acos",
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
    "hey silos",
    "salut sios",
    "bonjour sios",
    "hé sios",
    "hey sios",
    "привет сиос",
    "привет sios",
    "эй сиос",
    "эй sios",
    "привет си ос",
    "привет сиаэс",
    "эй сиаэс",
    "хэй сиос",
    "хей сиос",
    "привет сяэ",
    "привет сиэ",
    "привет сяэс",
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
        m_exact = re.search(rf"(?:^|\s){re.escape(cand)}(?:$|\s)(.*)", norm)
        if m_exact:
            trailing = (m_exact.group(1) or "").strip()
            return True, trailing

    # Fuzzy fallback: greeting + phonetic "sios" token
    m = re.search(
        r"\b(?:hey|hi|ok|salut|bonjour|привет|эй|хей|хэй)\s+"
        r"(?:sios|syos|ceos|seos|cyos|see\s*os|c\s*os|si\s*os|сиос|си\s*ос|сиас|си\s*ас|сяэ|сяэс|сиэ|с\s*яс|ся\s*эс)\b(.*)",
        norm,
    )
    if m:
        return True, (m.group(1) or "").strip()

    # Direct utterance-initial address ("SiOS, play music" / when soft leading greeting is clipped by ASR)
    m_lead = re.match(r"^(?:sios|сиос)\s+(\S.*)$", norm)
    if m_lead:
        return True, (m_lead.group(1) or "").strip()

    return False, ""


_PARTIAL_WAKE_GREETINGS: frozenset[str] = frozenset({
    "hey", "hi", "ok", "okay", "salut", "bonjour", "hé", "he",
    "привет", "эй", "хей", "хэй",
})

_PARTIAL_WAKE_NAME_TOKENS: frozenset[str] = frozenset({
    "sios", "cios", "cos", "syos", "ceos", "seos", "cyos", "silos", "acos",
    "сиос", "сиаэс", "сиас", "сяэ", "сяэс", "сиэ",
})


def has_partial_wake_signal(text: str, custom_phrase: str = "hey sios") -> bool:
    """Return True when the leading tokens look like a likely (possibly garbled) wake phrase.

    Used to bound retry cost: ordinary non-wake speech returns False so the
    pipeline never wastes extra STT decodes on ambient conversation.
    """
    matched, _ = match_wake_phrase(text, custom_phrase=custom_phrase)
    if matched:
        return True
    norm = _normalize_text(text)
    if not norm:
        return False
    tokens = norm.split()[:3]
    if not tokens:
        return False
    cp_tokens = set(_normalize_text(custom_phrase).split())
    if tokens[0] in _PARTIAL_WAKE_GREETINGS or tokens[0] in _PARTIAL_WAKE_NAME_TOKENS:
        return True
    if len(tokens) >= 2 and tokens[1] in _PARTIAL_WAKE_NAME_TOKENS:
        return True
    if cp_tokens and len(cp_tokens.intersection(tokens)) >= 1 and len(cp_tokens) <= 3:
        # Require the distinctive (non-trivial) token from a custom wake phrase
        non_trivial = {t for t in cp_tokens if len(t) >= 3}
        if non_trivial.intersection(tokens):
            return True
    return False


def wake_hotwords_for_phrase(
    custom_phrase: str = "hey sios",
    languages: tuple[str, ...] = ("en", "fr", "ru"),
) -> str:
    """Build a concise hotwords hint scoped strictly to the product's wake phrases."""
    lang_set = {l.strip().lower()[:2] for l in languages if l}
    parts: list[str] = []
    if not lang_set or "en" in lang_set:
        parts.append("Hey SiOS")
    if not lang_set or "fr" in lang_set:
        parts.extend(["Salut SiOS", "Bonjour SiOS"])
    if not lang_set or "ru" in lang_set:
        parts.append("Привет СиОС")
    cp = (custom_phrase or "").strip()
    if cp and cp.lower() not in {p.lower() for p in parts}:
        parts.insert(0, cp)
    return ", ".join(parts)


def estimate_wake_end_s(
    words: list[dict[str, Any]],
    custom_phrase: str = "hey sios",
) -> float:
    """Find the end timestamp (seconds) of the wake phrase in word-timestamped output."""
    if not words:
        return 0.0
    max_prefix = min(len(words), 6)
    prefix_tokens: list[str] = []
    for idx in range(max_prefix):
        w_text = str(words[idx].get("word", "") or "")
        prefix_tokens.append(w_text)
        joined = " ".join(prefix_tokens)
        matched, trailing = match_wake_phrase(joined, custom_phrase=custom_phrase)
        if matched:
            if not trailing.strip():
                try:
                    return max(0.0, float(words[idx].get("end", 0.0) or 0.0))
                except (TypeError, ValueError):
                    return 0.0
            # Matched before this token (e.g. this token is already part of trailing)
            if idx > 0:
                try:
                    return max(0.0, float(words[idx - 1].get("end", 0.0) or 0.0))
                except (TypeError, ValueError):
                    return 0.0
    return 0.0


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


@dataclass(frozen=True)
class WakeTierPolicy:
    """Tier-aware wake-word & hands-free policy aligned with ADR 0055 / ADR 0057."""

    tier: str  # "weak" | "mid" | "strong"
    wake_mode: str  # "ptt_hotkey" | "vad_kws" | "openwakeword"
    wake_word_default: bool
    follow_up_window_s: float
    hotkey: str
    max_voice_rss_mb: float
    max_idle_cpu_pct: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def select_wake_policy(
    *,
    tier: str | None = None,
    ram_gb: float = 8.0,
    cores: int = 4,
    hotkey: str = "Space",
    openwakeword_available: bool = False,
) -> WakeTierPolicy:
    """Choose wake-word vs push-to-talk fallback according to hardware tier.

    - weak (<= 2.5 GB RAM or < 4 GB & <= 2 cores): push-to-talk hotkey fallback
      to stay within weak-PC memory/CPU budget.
    - mid (4 GB, 2-4 cores): VAD-gated offline keyword spotting (0% idle CPU
      during silence) + 5 s follow-up window.
    - strong (>= 8 GB, >= 4 cores): openWakeWord ONNX (when installed) or
      VAD-gated local KWS + 6 s follow-up window.
    """
    resolved = (tier or "").strip().lower()
    if resolved not in ("weak", "mid", "strong"):
        if ram_gb <= 2.5 or (ram_gb < 4.0 and cores <= 2):
            resolved = "weak"
        elif ram_gb < 8.0 or cores < 4:
            resolved = "mid"
        else:
            resolved = "strong"

    if resolved == "weak":
        return WakeTierPolicy(
            tier="weak",
            wake_mode="ptt_hotkey",
            wake_word_default=False,
            follow_up_window_s=0.0,
            hotkey=hotkey or "Space",
            max_voice_rss_mb=180.0,
            max_idle_cpu_pct=2.0,
            reason="Weak-PC tier: push-to-talk hotkey preserves RAM and keeps idle CPU near 0%.",
        )
    if resolved == "mid":
        mode = "openwakeword" if openwakeword_available else "vad_kws"
        return WakeTierPolicy(
            tier="mid",
            wake_mode=mode,
            wake_word_default=False,
            follow_up_window_s=5.0,
            hotkey=hotkey or "Space",
            max_voice_rss_mb=260.0,
            max_idle_cpu_pct=3.5,
            reason="Mid-tier PC: VAD-gated offline keyword spotting runs only on speech frames.",
        )
    mode = "openwakeword" if openwakeword_available else "vad_kws"
    return WakeTierPolicy(
        tier="strong",
        wake_mode=mode,
        wake_word_default=False,
        follow_up_window_s=6.0,
        hotkey=hotkey or "Space",
        max_voice_rss_mb=420.0,
        max_idle_cpu_pct=5.0,
        reason="Strong PC: full hands-free wake + follow-up listening window.",
    )


def measure_false_wake_rate(
    non_wake_phrases: list[str],
    *,
    custom_phrase: str = "hey sios",
) -> dict[str, Any]:
    """Measure false-wake triggers across a corpus of non-wake utterances."""
    false_hits: list[str] = []
    for phrase in non_wake_phrases:
        matched, _ = match_wake_phrase(phrase, custom_phrase=custom_phrase)
        if matched:
            false_hits.append(phrase)
    total = len(non_wake_phrases)
    rate = (len(false_hits) / total) if total > 0 else 0.0
    return {
        "total": total,
        "false_wakes": len(false_hits),
        "false_wake_rate": round(rate, 5),
        "false_hits": false_hits,
    }
