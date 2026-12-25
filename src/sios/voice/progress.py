"""Short, non-chatty spoken progress cues for long-running tasks (ADR 0057)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable


def format_eta_phrase(eta_seconds: float | None, lang: str = "en") -> str:
    """Format a human-friendly short ETA phrase without seconds spam."""
    if eta_seconds is None or eta_seconds <= 0:
        return ""
    secs = int(round(eta_seconds))
    if secs < 45:
        if lang == "fr":
            return f"environ {max(5, secs)} secondes"
        if lang == "ru":
            return f"примерно {max(5, secs)} секунд"
        return f"about {max(5, secs)} seconds"
    mins = max(1, int(round(secs / 60.0)))
    if lang == "fr":
        return "environ 1 minute" if mins == 1 else f"environ {mins} minutes"
    if lang == "ru":
        if mins == 1:
            return "примерно 1 минуту"
        if 2 <= mins % 10 <= 4 and not (12 <= mins % 100 <= 14):
            return f"примерно {mins} минуты"
        return f"примерно {mins} минут"
    return "about 1 minute" if mins == 1 else f"about {mins} minutes"


def format_progress_cue(
    action_label: str,
    *,
    eta_seconds: float | None = None,
    percent: float | None = None,
    done: bool = False,
    lang: str = "en",
) -> str:
    """Build a short, calm spoken progress message (<= ~10 words)."""
    code = (lang or "en").lower()[:2]
    label = (action_label or "Working").strip().rstrip(".")
    if done:
        if code == "fr":
            return "Terminé."
        if code == "ru":
            return "Готово."
        return "Done."

    if percent is not None and percent >= 85.0 and (eta_seconds is None or eta_seconds <= 20):
        if code == "fr":
            return "Presque terminé."
        if code == "ru":
            return "Почти готово."
        return "Almost done."

    eta = format_eta_phrase(eta_seconds, lang=code)
    if eta:
        return f"{label}, {eta}."
    if percent is not None and 0 < percent < 100:
        return f"{label}, {int(round(percent))}%."
    return f"{label}."


@dataclass
class SpokenProgressEvent:
    spoken: bool
    text: str
    reason: str


class SpokenProgressReporter:
    """Rate-limited spoken progress emitter for long tasks (never chatty).

    Rules:
    - Tasks with ETA < min_eta_to_speak_s (default 15 s) stay silent until done.
    - Intermediate cues are throttled by min_interval_s (default 20 s).
    - Completion cue ("Done.") is spoken only if a start/progress cue was spoken.
    """

    def __init__(
        self,
        *,
        speak_fn: Callable[[str], bool] | None = None,
        min_eta_to_speak_s: float = 15.0,
        min_interval_s: float = 20.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._speak_fn = speak_fn
        self.min_eta_to_speak_s = float(min_eta_to_speak_s)
        self.min_interval_s = float(min_interval_s)
        self._clock = clock or time.monotonic
        self._last_spoken_ts: float = -1e9
        self._spoke_any: bool = False
        self.history: list[str] = []

    def reset(self) -> None:
        self._last_spoken_ts = -1e9
        self._spoke_any = False
        self.history.clear()

    def report(
        self,
        action_label: str,
        *,
        eta_seconds: float | None = None,
        percent: float | None = None,
        done: bool = False,
        lang: str = "en",
    ) -> SpokenProgressEvent:
        now = self._clock()
        if done:
            if not self._spoke_any:
                return SpokenProgressEvent(False, "", "short_task_silent")
            cue = format_progress_cue(action_label, done=True, lang=lang)
            if self._speak_fn is not None:
                self._speak_fn(cue)
            self.history.append(cue)
            self._last_spoken_ts = now
            self._spoke_any = False
            return SpokenProgressEvent(True, cue, "completed")

        # Skip speaking for short tasks unless we already started speaking
        if not self._spoke_any and eta_seconds is not None and eta_seconds < self.min_eta_to_speak_s:
            return SpokenProgressEvent(False, "", "below_eta_threshold")

        # Rate-limit intermediate updates
        if self._spoke_any and (now - self._last_spoken_ts) < self.min_interval_s:
            return SpokenProgressEvent(False, "", "throttled")

        cue = format_progress_cue(
            action_label,
            eta_seconds=eta_seconds,
            percent=percent,
            done=False,
            lang=lang,
        )
        if self._speak_fn is not None:
            self._speak_fn(cue)
        self.history.append(cue)
        self._last_spoken_ts = now
        self._spoke_any = True
        return SpokenProgressEvent(True, cue, "spoken")
