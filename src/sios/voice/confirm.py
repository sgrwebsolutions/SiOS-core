"""Voice confirmation parser and gate for risky actions (EN / FR / RU)."""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from typing import Callable


AFFIRMATIVE_RE = re.compile(
    r"\b("
    r"yes|yeah|yep|yup|sure|ok|okay|confirm|confirmed|go\s+ahead|do\s+it|proceed|approve|"
    r"oui|ouais|d['’]accord|confirme|vas[-\s]?y|fais[-\s]?le|continue|"
    r"да|ага|конечно|подтверждаю|давай|выполняй|делай|хорошо|согласен"
    r")\b",
    re.I,
)

NEGATIVE_RE = re.compile(
    r"\b("
    r"no|nope|nah|cancel|stop|abort|don['’]t|never\s+mind|decline|"
    r"non|annule|annuler|arrête|stop|ne\s+fais\s+pas|"
    r"нет|не\s+надо|отмена|отмени|стоп|прекрати|не\s+делай"
    r")\b",
    re.I,
)


def parse_voice_confirmation(text: str) -> bool | None:
    """Parse spoken confirmation in EN/FR/RU.

    Returns:
      True  -> clear affirmative
      False -> clear negative (negative wins if both appear)
      None  -> ambiguous / empty (caller MUST treat as not confirmed)
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    if NEGATIVE_RE.search(cleaned):
        return False
    if AFFIRMATIVE_RE.search(cleaned):
        return True
    return None


@dataclass
class ConfirmationOutcome:
    confirmed: bool
    transcript: str
    prompt_spoken: str
    reason: str


def format_risk_prompt(action_summary: str, lang: str = "en") -> str:
    if lang == "fr":
        return f"Action sensible : {action_summary}. Dites oui pour confirmer ou non pour annuler."
    if lang == "ru":
        return f"Осторожно: {action_summary}. Скажите да для подтверждения или нет для отмены."
    return f"Heads up: {action_summary}. Say yes to confirm, or no to cancel."


class VoiceConfirmationGate:
    """Speaks a risk warning and waits for explicit spoken confirmation (fail-closed)."""

    def __init__(
        self,
        *,
        speak_fn: Callable[[str], None] | None = None,
        listen_fn: Callable[[], str] | None = None,
    ) -> None:
        self._speak = speak_fn
        self._listen = listen_fn

    def ask(self, action_summary: str, *, lang: str = "en") -> ConfirmationOutcome:
        challenge = secrets.choice(("amber", "cedar", "lotus", "river", "maple", "coral"))
        prompt = format_risk_prompt(action_summary, lang=lang)
        prompt = f"{prompt} To confirm, say yes and the word {challenge}."
        if self._speak is not None:
            self._speak(prompt)
        transcript = self._listen() if self._listen is not None else ""
        verdict = parse_voice_confirmation(transcript)
        heard = (transcript or "").lower()
        if prompt.lower() in heard or "to confirm, say yes and the word" in heard:
            verdict = False
        elif verdict is True and challenge not in heard:
            verdict = None
        if verdict is True:
            return ConfirmationOutcome(
                confirmed=True,
                transcript=transcript,
                prompt_spoken=prompt,
                reason="confirmed_by_voice",
            )
        if verdict is False:
            return ConfirmationOutcome(
                confirmed=False,
                transcript=transcript,
                prompt_spoken=prompt,
                reason="declined_by_voice",
            )
        return ConfirmationOutcome(
            confirmed=False,
            transcript=transcript,
            prompt_spoken=prompt,
            reason="ambiguous_or_timeout_fail_closed",
        )
