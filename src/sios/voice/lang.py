"""Robust offline EN / FR / RU language detection for short voice utterances (ADR 0057).

Why a dedicated short-utterance detector is needed:
- Small multilingual Whisper models (tiny/base) frequently misclassify 2-6 word
  English commands containing "SiOS" (e.g. "Hey SiOS, play your music") as
  Spanish, French, or Dutch because "SiOS" looks Romance/Greek.
- This module fuses:
  1. Wake-phrase stripping & language hint ("Hey SiOS" -> en, "Salut SiOS" -> fr, "Привет СиОС" -> ru)
  2. Cyrillic script detection -> immediate high-confidence "ru"
  3. French diacritics & apostrophe clitics (l', d', j', c', n', s', qu')
  4. Curated EN vs FR voice-command lexicon & stopwords
  5. Optional Whisper (stt_lang, stt_prob) evidence, overridden whenever strong
     lexical/script evidence disagrees.

Zero network calls, zero external dependencies, deterministic < 0.1 ms per call.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

SUPPORTED_SPOKEN_LANGS = ("en", "fr", "ru")

_CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")
_FR_DIACRITICS_RE = re.compile(r"[àâçéèêëîïôûùüÿœæ]", re.I)
_FR_CLITIC_RE = re.compile(r"\b(?:l|d|j|c|n|s|m|t|qu)['’][a-zàâçéèêëîïôûùüÿœæ]", re.I)

_WAKE_PREFIX_RE = re.compile(
    r"^\s*(?P<greet>hey|hi|ok|okay|salut|bonjour|hé|привет|эй|хей|хэй)\s+"
    r"(?:sios|cios|syos|ceos|seos|cyos|see\s*os|c\s*os|si\s*os|silos|сиос|си\s*ос|сиаэс)"
    r"[,.:;!?\s-]*",
    re.I,
)

# High-signal English words common in short voice commands
_EN_STRONG = frozenset({
    "the", "your", "my", "this", "that", "what", "where", "when", "why", "how",
    "please", "thanks", "thank", "yes", "yeah", "yep", "nope", "cancel", "done",
    "play", "pause", "resume", "open", "close", "find", "search", "install",
    "update", "delete", "remove", "show", "hide", "turn", "switch", "check",
    "fix", "repair", "print", "call", "send", "read", "write", "make", "create",
    "louder", "quieter", "mute", "unmute", "volume", "brightness", "music",
    "song", "songs", "video", "file", "files", "folder", "window", "screen",
    "browser", "wifi", "bluetooth", "battery", "weather", "time", "today",
    "tomorrow", "about", "minutes", "seconds", "from", "with", "for", "into",
    "off", "down", "back", "next", "previous", "again", "now", "here", "help",
    "confirm", "proceed", "abort", "nevermind", "shut", "restart", "reboot",
    "sleep", "wake", "record", "listen", "speak", "talk", "voice", "quiet",
})

# High-signal French words common in short voice commands
_FR_STRONG = frozenset({
    "le", "la", "les", "un", "une", "des", "du", "au", "aux", "ce", "cet", "cette",
    "ces", "mon", "ma", "mes", "ton", "ta", "tes", "son", "sa", "ses", "notre",
    "votre", "leur", "je", "tu", "il", "elle", "nous", "vous", "ils", "elles",
    "oui", "ouais", "non", "merci", "bonjour", "salut", "bonsoir", "pardon",
    "annule", "annuler", "confirme", "confirmer", "veux", "voudrais", "peux",
    "joue", "jouer", "joues", "mets", "mettre", "lance", "lancer", "ouvre",
    "ouvrir", "ferme", "fermer", "arrête", "arrete", "arrêter", "stoppe",
    "cherche", "chercher", "trouve", "trouver", "installe", "installer",
    "supprime", "supprimer", "efface", "effacer", "montre", "montrer",
    "imprime", "imprimer", "appelle", "appeler", "envoie", "envoyer",
    "répare", "repare", "réparer", "écoute", "ecoute", "écouter", "ecouter",
    "musique", "chanson", "vidéo", "fichier", "fichiers", "dossier", "fenêtre",
    "écran", "batterie", "météo", "heure", "aujourd", "demain", "plus", "moins",
    "fort", "doucement", "silencieux", "muet", "lumière", "luminosité",
    "suivant", "précédent", "encore", "maintenant", "ici", "aide", "aider",
    "terminé", "fini", "redémarre", "éteins", "eteins", "pour", "avec", "dans",
    "sur", "sous", "chez", "très", "tres", "bien", "comment", "pourquoi",
    "quand", "quel", "quelle", "quoi", "est", "sont", "fait", "faire", "de",
})

# Words shared between EN and FR (don't count as strong signal alone)
_AMBIGUOUS = frozenset({
    "stop", "ok", "okay", "volume", "wifi", "bluetooth", "radio", "film",
    "photo", "photos", "document", "documents", "pdf", "email", "mail",
    "internet", "google", "youtube", "spotify", "discord", "firefox",
    "sios", "pause", "minute", "minutes", "second", "no", "on", "in", "a",
})

_WORD_RE = re.compile(r"[a-zA-Zàâçéèêëîïôûùüÿœæа-яА-ЯёЁ]+")


@dataclass(frozen=True)
class LangDetectionResult:
    language: str  # "en" | "fr" | "ru"
    confidence: float  # 0.0..1.0
    source: str  # "script_cyrillic" | "lexical" | "lexical+stt" | "stt" | "wake_hint" | "fallback"
    stripped_text: str
    en_score: float = 0.0
    fr_score: float = 0.0
    ru_score: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _strip_wake_and_hint(text: str) -> tuple[str, str | None]:
    m = _WAKE_PREFIX_RE.match(text or "")
    if not m:
        return (text or "").strip(), None
    greet = (m.group("greet") or "").lower()
    rest = (text[m.end() :] or "").strip()
    if greet in ("salut", "bonjour", "hé"):
        hint = "fr"
    elif greet in ("привет", "эй", "хей", "хэй"):
        hint = "ru"
    else:
        hint = "en"
    return rest, hint


def detect_spoken_language(
    text: str,
    *,
    stt_lang: str | None = None,
    stt_prob: float = 0.0,
    fallback: str = "en",
) -> LangDetectionResult:
    """Detect EN / FR / RU reliably even on 1-6 word voice commands."""
    raw = (text or "").strip()
    fb = fallback if fallback in SUPPORTED_SPOKEN_LANGS else "en"
    norm_stt = (stt_lang or "").strip().lower()[:2]
    stt_valid = norm_stt if norm_stt in SUPPORTED_SPOKEN_LANGS else None
    prob = max(0.0, min(1.0, float(stt_prob or 0.0)))

    if not raw:
        if stt_valid and prob >= 0.55:
            return LangDetectionResult(stt_valid, round(prob, 3), "stt", "")
        return LangDetectionResult(fb, 0.5, "fallback", "")

    body, wake_hint = _strip_wake_and_hint(raw)
    target = body if body else raw

    # 1. Cyrillic characters -> Russian (unambiguous among EN/FR/RU)
    cyr_hits = len(_CYRILLIC_RE.findall(target))
    if cyr_hits > 0 or len(_CYRILLIC_RE.findall(raw)) >= 2:
        conf = min(0.99, 0.85 + 0.03 * max(cyr_hits, 1))
        return LangDetectionResult("ru", round(conf, 3), "script_cyrillic", body, ru_score=float(max(cyr_hits, 2)))

    # 2. Lexical + diacritic + clitic scoring for EN vs FR
    en_score = 0.0
    fr_score = 0.0

    diacritics = len(_FR_DIACRITICS_RE.findall(target))
    if diacritics:
        fr_score += 2.2 * diacritics

    clitics = len(_FR_CLITIC_RE.findall(target))
    if clitics:
        fr_score += 2.0 * clitics

    tokens = [t.lower() for t in _WORD_RE.findall(target)]
    for tok in tokens:
        if tok in _AMBIGUOUS:
            continue
        if tok in _EN_STRONG:
            en_score += 1.5
        if tok in _FR_STRONG:
            fr_score += 1.5

    # Small wake-phrase greeting hint (never overrides actual body words)
    if wake_hint == "fr":
        fr_score += 0.6
    elif wake_hint == "en":
        en_score += 0.4

    # Strong lexical winner beats noisy Whisper short-clip tags
    margin = abs(en_score - fr_score)
    if max(en_score, fr_score) >= 1.5 and margin >= 0.8:
        winner = "en" if en_score > fr_score else "fr"
        conf = min(0.98, 0.72 + 0.06 * margin)
        if stt_valid == winner:
            conf = min(0.99, conf + 0.08 * prob)
            src = "lexical+stt"
        else:
            src = "lexical"
        return LangDetectionResult(
            winner,
            round(conf, 3),
            src,
            body,
            en_score=round(en_score, 2),
            fr_score=round(fr_score, 2),
        )

    # 3. Weak/ambiguous lexical signal (e.g. "stop", "ok", "pause", proper nouns):
    #    trust Whisper if it returned a supported language with decent confidence.
    if stt_valid and prob >= 0.55:
        return LangDetectionResult(
            stt_valid,
            round(prob, 3),
            "stt",
            body,
            en_score=round(en_score, 2),
            fr_score=round(fr_score, 2),
        )

    # 4. Wake hint or fallback
    if wake_hint in SUPPORTED_SPOKEN_LANGS:
        return LangDetectionResult(
            wake_hint,
            0.65,
            "wake_hint",
            body,
            en_score=round(en_score, 2),
            fr_score=round(fr_score, 2),
        )

    return LangDetectionResult(
        fb,
        0.55,
        "fallback",
        body,
        en_score=round(en_score, 2),
        fr_score=round(fr_score, 2),
    )


def tts_language_support(lang: str) -> tuple[str, bool, str]:
    """Return (effective_tts_lang, is_fallback, note).

    Supertonic M5 / 2xF3+1xF5 and Piper joe/kristin ship with English voices.
    Dedicated FR/RU TTS voices are deferred, so FR/RU text replies are kept in
    the detected language while TTS falls back gracefully to English.
    """
    code = (lang or "en").strip().lower()[:2]
    if code == "en":
        return ("en", False, "")
    if code in ("fr", "ru"):
        return (
            "en",
            True,
            f"Native {code.upper()} TTS voices are deferred; reply text is in {code.upper()} and TTS falls back to English voice.",
        )
    return ("en", True, f"Unsupported TTS language {code!r}; falling back to English voice.")
