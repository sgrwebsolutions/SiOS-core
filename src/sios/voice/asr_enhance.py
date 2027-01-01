"""Context-aware STT hotwords, hypothesis rescoring, and low-confidence spoken clarification.

Upgrade 135 (ADR 0207):
- Dynamic compact hotwords biased toward SiOS commands, common apps, and user file stems.
- Deterministic multi-hypothesis rescoring combining acoustic logprob with known SiOS domain terms.
- Low-confidence spoken "Did you mean...?" clarification (EN/FR/RU) that never auto-executes.
"""

from __future__ import annotations

from difflib import SequenceMatcher
import os
from pathlib import Path
import re
from typing import Any

_TOKEN_RE = re.compile(r"[a-zA-Z0-9àâçéèêëîïôûùüÿœæа-яА-ЯёЁ]+")

_CORE_HOTWORDS: dict[str, tuple[str, ...]] = {
    "en": (
        "open", "copy", "move", "rename", "delete", "zip", "find", "show",
        "brightness", "volume", "sound", "mute", "dark mode", "light mode",
        "wifi", "battery", "calculator", "documents", "downloads", "desktop", "pictures",
    ),
    "fr": (
        "ouvre", "copie", "déplace", "renomme", "supprime", "efface", "montre",
        "luminosité", "volume", "son", "mode sombre", "mode clair",
        "wifi", "internet", "documents", "téléchargements", "bureau", "photos",
    ),
    "ru": (
        "открой", "скопируй", "перемести", "удали", "покажи", "найди",
        "яркость", "громкость", "звук", "экран", "тёмный режим", "светлый режим",
        "вай фай", "интернет", "документы", "загрузки", "рабочий стол", "фотографии",
    ),
}

_DOMAIN_WORDS: dict[str, frozenset[str]] = {
    lang: frozenset(w for phrase in phrases for w in phrase.lower().split())
    for lang, phrases in _CORE_HOTWORDS.items()
}

_EXTRA_DOMAIN_WORDS: dict[str, frozenset[str]] = {
    "en": frozenset(
        "turn make switch put launch start close louder quieter brighter dimmer bigger smaller "
        "undo trash folder file files pdf music video videos photo photos printer headphones "
        "speakers slow screen text letters app program".split()
    ),
    "fr": frozenset(
        "baisse augmente mets passe trouve regarde écouter musique vidéo vidéos application "
        "fichier fichiers dossier lent son écran luminosité".split()
    ),
    "ru": frozenset(
        "сделай включи выключи погромче потише поярче потемнее файл файлы папка программа "
        "музыка видео звук экран работает ключ".split()
    ),
}

_CLARIFY_CATALOG: dict[str, tuple[str, ...]] = {
    "en": (
        "turn the volume up",
        "turn the volume down",
        "mute the sound",
        "turn the brightness up",
        "turn the brightness down",
        "switch to dark mode",
        "switch to light mode",
        "make the text bigger",
        "open the calculator",
        "check my wifi",
        "check my sound",
        "check my battery",
        "show my downloads",
        "show my documents",
        "make a zip of it",
        "undo that",
    ),
    "fr": (
        "augmente le volume",
        "baisse le volume",
        "augmente la luminosité",
        "baisse la luminosité",
        "passe en mode sombre",
        "passe en mode clair",
        "internet est très lent",
        "il n'y a plus de son",
        "montre mes téléchargements",
        "montre mes documents",
    ),
    "ru": (
        "сделай звук погромче",
        "сделай звук потише",
        "сделай экран поярче",
        "сделай экран потемнее",
        "включи тёмный режим",
        "включи светлый режим",
        "у меня не работает вай фай",
        "пропал звук",
        "покажи мои загрузки",
        "покажи мои документы",
    ),
}

_CLARIFY_PROMPT: dict[str, str] = {
    "en": 'Did you mean: "{cand}"?',
    "fr": "Tu voulais dire : « {cand} » ?",
    "ru": "Ты имел в виду: «{cand}»?",
}

_SAFE_USER_DIRS = ("Documents", "Downloads", "Desktop", "Pictures")


def collect_user_file_terms(home_dir: Path | str | None = None, *, limit: int = 8) -> list[str]:
    """Return short spoken stems from common user folders (local RAM only, skips hidden files)."""
    root = Path(home_dir) if home_dir is not None else Path.home()
    seen: set[str] = set()
    terms: list[str] = []
    for folder in _SAFE_USER_DIRS:
        sub = root / folder
        if not sub.is_dir():
            continue
        try:
            with os.scandir(sub) as it:
                entries = sorted((e.name for e in it if not e.name.startswith(".")), key=str.lower)
        except OSError:
            continue
        for name in entries:
            stem = Path(name).stem.replace("_", " ").replace("-", " ").strip()
            if not stem or len(stem) < 3 or len(stem) > 32:
                continue
            low = stem.lower()
            if low in seen:
                continue
            seen.add(low)
            terms.append(stem)
            if len(terms) >= limit:
                return terms
    return terms


def build_stt_hotwords(
    language: str | None,
    *,
    home_dir: Path | str | None = None,
    wake_phrase: str = "",
    extra_terms: tuple[str, ...] = (),
) -> str:
    """Build a compact, language-specific hotword string for faster-whisper."""
    code = (language or "en").strip().lower()[:2]
    if code not in _CORE_HOTWORDS:
        code = "en"
    parts: list[str] = []
    seen: set[str] = set()

    def _add(term: str) -> None:
        t = (term or "").strip()
        if not t:
            return
        k = t.lower()
        if k in seen:
            return
        seen.add(k)
        parts.append(t)

    for w in _CORE_HOTWORDS[code]:
        _add(w)
    for w in extra_terms:
        _add(w)
    domain_str = " ".join(parts[:16])
    wk = (wake_phrase or "").strip()
    if wk:
        return f"{wk}, {domain_str}" if domain_str else wk
    return domain_str


def _script_bonus(text: str, language: str) -> float:
    if language == "ru":
        return 0.05 if re.search(r"[а-яА-ЯёЁ]", text) else -0.15
    if language in ("en", "fr"):
        return 0.03 if re.search(r"[a-zA-Zàâçéèêëîïôûùüÿœæ]", text) else -0.15
    return 0.0


def score_stt_hypothesis(
    cand: dict[str, Any],
    *,
    language: str = "en",
    file_stems: set[str] | None = None,
) -> float:
    """Score one ASR hypothesis combining acoustic confidence and SiOS domain fit."""
    text = str(cand.get("text") or "").strip()
    if not text:
        return -10.0
    tokens = [t.lower() for t in _TOKEN_RE.findall(text)]
    if not tokens:
        return -10.0
    avg_lp = float(cand.get("avg_logprob", -1.0) or -1.0)
    nsp = float(cand.get("no_speech_prob", 0.0) or 0.0)
    cr = float(cand.get("compression_ratio", 1.0) or 1.0)

    score = avg_lp
    if nsp > 0.55:
        score -= (nsp - 0.55) * 1.2
    if cr > 2.0:
        score -= (cr - 2.0) * 0.8
    if len(tokens) == 1:
        score -= 0.18
    elif len(tokens) >= 3:
        score += 0.04

    code = (language or "en").strip().lower()[:2]
    domain = _DOMAIN_WORDS.get(code, frozenset()) | _EXTRA_DOMAIN_WORDS.get(code, frozenset())
    hits = sum(1 for tok in tokens if tok in domain)
    score += min(0.14, hits * 0.05)

    if file_stems:
        low_text = text.lower()
        if any(stem in low_text for stem in file_stems):
            score += 0.08

    score += _script_bonus(text, code)
    return round(score, 4)


def rescore_stt_hypotheses(
    candidates: list[dict[str, Any]],
    *,
    language: str = "en",
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Select the best candidate transcript from an n-best / multi-pass list."""
    valid = [c for c in candidates if str(c.get("text") or "").strip()]
    if not valid:
        return candidates[0] if candidates else {"text": "", "avg_logprob": -9.9, "no_speech_prob": 1.0, "compression_ratio": 0.0}
    if len(valid) == 1:
        return valid[0]
    stems = {s.lower() for s in collect_user_file_terms(home_dir, limit=10)}
    stem_tokens = set(stems)
    for s in stems:
        for w in s.split():
            if len(w) >= 4:
                stem_tokens.add(w)
    best = max(
        valid,
        key=lambda c: score_stt_hypothesis(c, language=language, file_stems=stem_tokens),
    )
    return best


def suggest_spoken_clarification(
    text: str,
    *,
    language: str = "en",
    home_dir: Path | str | None = None,
    min_ratio: float = 0.68,
) -> dict[str, str] | None:
    """Return a spoken "Did you mean...?" suggestion for a garbled voice transcript, or None.

    Never suggests destructive actions (delete/erase/format) so low-confidence audio
    cannot accidentally propose data loss.
    """
    raw = (text or "").strip().lower()
    if len(raw) < 4:
        return None
    code = (language or "en").strip().lower()[:2]
    if code not in _CLARIFY_CATALOG:
        code = "en"

    pool: list[str] = list(_CLARIFY_CATALOG[code])
    for stem in collect_user_file_terms(home_dir, limit=8):
        if code == "fr":
            pool.append(f"ouvre {stem}")
        elif code == "ru":
            pool.append(f"открой {stem}")
        else:
            pool.append(f"open {stem}")

    best_cand = ""
    best_ratio = 0.0
    for cand in pool:
        ratio = SequenceMatcher(None, raw, cand.lower()).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_cand = cand

    if best_ratio < min_ratio or not best_cand or best_cand.lower() == raw:
        return None
    tmpl = _CLARIFY_PROMPT.get(code, _CLARIFY_PROMPT["en"])
    return {
        "suggested_text": best_cand,
        "prompt": tmpl.format(cand=best_cand),
        "ratio": f"{best_ratio:.2f}",
    }


_YES_RE = re.compile(
    r"^(?:yes|yeah|yep|yup|sure|ok|okay|do it|go ahead|confirm|oui|ouais|d'accord|vas-y|confirme|да|ага|хорошо|ладно|давай|подтверждаю)[.!?,\s]*$",
    re.IGNORECASE,
)
_NO_RE = re.compile(
    r"^(?:no|nope|nah|cancel|stop|never mind|nevermind|don't|non|annule|arrête|stop|нет|не надо|отмена|стоп)[.!?,\s]*$",
    re.IGNORECASE,
)


def classify_clarify_reply(text: str) -> str:
    """Classify a spoken response to 'Did you mean...?' as yes / no / silence / other."""
    s = (text or "").strip()
    if not s:
        return "silence"
    if _YES_RE.match(s):
        return "yes"
    if _NO_RE.match(s):
        return "no"
    return "other"
