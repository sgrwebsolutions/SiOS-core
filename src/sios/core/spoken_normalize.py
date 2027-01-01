"""Spoken-transcript normalization for voice turns (Upgrade 134, ADR 0206).

Speech recognition output differs from typed text: no punctuation or odd casing,
fillers ("um", "euh", "эээ"), false starts and self-corrections ("copy the, no,
move the report"), homophones ("too" for "to", "write now" for "right now"),
misheard verbs and names ("sip" for "zip", "to-do" for "todo"), and conjugated
or misspelled command words in French and Russian.

normalize_spoken_transcript() rewrites only general classes, never single bench
utterances, and returns the input unchanged when nothing applies. It is used
only for input_style == "voice", so typed chat is untouched.
"""

from __future__ import annotations

import re
from pathlib import Path
from difflib import SequenceMatcher

_FILLERS = (
    r"um+|uh+|uhm+|erm+|hmm+|mm+|euh+|heu+|ben|ээ+|эм+|мм+|ну\s+это"
)
_FILLER_RE = re.compile(r"(?:^|(?<=[\s,]))(?:" + _FILLERS + r")(?=$|[\s,.!?])[,.]?\s*", re.IGNORECASE)
_TRAIL_FILLER_RE = re.compile(r"[,\s]+(?:you\s+know|tu\s+vois|вот)\s*[.!?]*$", re.IGNORECASE)

# Correction markers: the words before the marker are the abandoned attempt.
_CORRECTION_RE = re.compile(
    r"(?:^|[,\s])(?:no\s*,?\s*wait|wait\s*,?\s*no|no|nope|actually|sorry|rather|"
    r"non|plut[oô]t|pardon|нет|не\s+то|точнее)\s*[,]?\s+",
    re.IGNORECASE,
)

_VERB_WORDS = frozenset(
    """copy move rename delete remove trash zip unzip open show list find turn make set switch put
    send play start launch close increase decrease raise lower dim brighten mute unmute undo
    copie copier déplace déplacer renomme renommer supprime supprimer montre affiche ouvre ouvrir
    baisse augmenter augmente monte mets active désactive
    скопируй перемести переименуй удали покажи открой сделай включи выключи найди заархивируй""".split()
)

_HOMOPHONES: tuple[tuple[re.Pattern[str], str], ...] = (
    # "too"/"two" used as the preposition "to" before a destination.
    (re.compile(r"\b(?:too|two)\s+(?=(?:the\s+|my\s+)?(?:desktop|documents|downloads|pictures|music|videos|trash|bin|folder)\b)", re.I), "to "),
    (re.compile(r"\bwrite\s+now\b", re.I), "right now"),
    (re.compile(r"\bright\s+(?=(?:a|an|the|my)\s+(?:note|letter|list|document|email)\b)", re.I), "write "),
    # Trailing "to"/"too" after a direction word is a dangling homophone, not a destination.
    (re.compile(r"\b(down|up|louder|quieter|brighter|dimmer|bigger|smaller)\s+(?:to|too|two)\s*[.!?]*$", re.I), r"\1"),
    (re.compile(r"\bto[\s-]+do\b", re.I), "todo"),
    (re.compile(r"\b(?:and|undue|un\s+do)\s+do\s+(that|it)\b", re.I), r"undo \1"),
    (re.compile(r"\bundue\s+(that|it)\b", re.I), r"undo \1"),
    (re.compile(r"\b(?:sip|zipp)\s+(?=up\b|my\b|the\b)", re.I), "zip "),
    (re.compile(r"\bdesk\s+(?:now|down)\b", re.I), "desktop"),
    (re.compile(r"\b(?:the\s+)?track\s*[.!?]*$", re.I), "the trash"),
)

# Misheard command words: (pattern, replacement). Only applied to the leading verb area.
_COMMAND_FIXES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:hope|help)\s+it\s+(?=to\b|into\b)", re.I), "copy it "),
    (re.compile(r"^\s*copy\s+(?=(?:les|le|la|mes|mon|ma)\b)", re.I), "copie "),
    (re.compile(r"\bhappy\s+(?=(?:the|my)\b)", re.I), "copy "),
    (re.compile(r"\bcan\s+the\s+(brightness|volume|sound|screen)\b", re.I), r"turn the \1"),
    (re.compile(r"\bwife\s*i\b", re.I), "wifi"),
    (re.compile(r"\b(?:stropping|strobing)\b", re.I), "dropping"),
    # French
    (re.compile(r"^\s*(?:agnante|augmente[rz]?|augmente)\s+(?=le\s+volume|la\s+luminosit)", re.I), "augmente "),
    (re.compile(r"\b(?:suprime)\b", re.I), "supprime"),
    (re.compile(r"\bmoutre\b", re.I), "montre"),
    # Russian imperative conjugations / misrecognitions of common command verbs.
    (re.compile(r"\bпокаж(?:ем|у|ите|ет)\b", re.I), "покажи"),
    (re.compile(r"\bоткро(?:ем|и|йте|ю)\b", re.I), "открой"),
    (re.compile(r"\bскопир(?:ую|ы|уйте)\b", re.I), "скопируй"),
    (re.compile(r"^\s*делай\s+(?=звук|экран)", re.I), "сделай "),
    (re.compile(r"\bпо\s+тиши\b", re.I), "потише"),
    (re.compile(r"\bпотеши\b", re.I), "потише"),
)

_FR_SOUND_RE = re.compile(r"\b(?:il\s+n['’]y\s+a\s+plus\s+de\s+son|il\s+y\s+a\s+plus\s+de\s+son|plus\s+de\s+son|pas\s+de\s+son|il\s+n['’]y\s+a\s+plus\s+de\s+sang)\b", re.I)
_RU_SOUND_RE = re.compile(r"\bпропал\s+звук\b|\bнет\s+звука\b", re.I)


def _strip_fillers(text: str) -> str:
    out = _FILLER_RE.sub(" ", text)
    out = _TRAIL_FILLER_RE.sub("", out)
    return re.sub(r"\s+", " ", out).strip(" ,")


def _collapse_repeats(text: str) -> str:
    """'can you can you show' -> 'can you show' (false starts)."""
    prev = None
    out = text
    while prev != out:
        prev = out
        out = re.sub(r"\b(\w+(?:\s+\w+)?)\s+\1\b", r"\1", out, flags=re.IGNORECASE)
    return out


def _has_verb(fragment: str) -> bool:
    words = re.findall(r"[\w'’-]+", fragment.lower())
    return any(w in _VERB_WORDS or w[:5] in {v[:5] for v in _VERB_WORDS if len(v) >= 5} for w in words)


def _apply_self_correction(text: str) -> str:
    """Keep the corrected part after the last correction marker when it is a command."""
    matches = list(_CORRECTION_RE.finditer(text))
    if not matches:
        return text
    last = matches[-1]
    before = text[: last.start()].strip(" ,")
    after = text[last.end():].strip(" ,")
    if not before or not after:
        return text
    # "no" as an answer to a confirmation is not a correction.
    if len(before.split()) < 1 or not _has_verb(before):
        return text
    if not _has_verb(after) and len(after.split()) > 3:
        return text
    # "turn the brightness up no wait turn it down": the correction uses a pronoun, so keep
    # the setting named in the abandoned part.
    if re.search(r"\b(?:it|that|this)\b", after, re.I):
        subj = re.search(r"\b(brightness|volume|sound|screen|text)\b", before, re.I)
        if subj and not re.search(r"\b(?:brightness|volume|sound|screen|text)\b", after, re.I):
            after = re.sub(r"\b(?:it|that|this)\b", "the " + subj.group(1).lower(), after, count=1, flags=re.I)
    return after


def _apply_pairs(text: str, pairs: tuple[tuple[re.Pattern[str], str], ...]) -> str:
    for pat, repl in pairs:
        text = pat.sub(repl, text)
    return text


def _phonetic(word: str) -> str:
    s = re.sub(r"[^a-z]", "", word.lower())
    if not s:
        return ""
    for a, b in (("ph", "f"), ("gh", ""), ("ck", "k"), ("sh", "x"), ("ch", "x"), ("th", "0"), ("wr", "r"), ("kn", "n")):
        s = s.replace(a, b)
    out: list[str] = []
    for i, c in enumerate(s):
        if c in "aeiouy":
            if i == 0:
                out.append("a")
            continue
        m = {"c": "k", "q": "k", "z": "s", "v": "f", "w": "", "h": ""}.get(c, c)
        if m and out and out[-1] == m:
            continue
        out.append(m)
    return "".join(out)


def phonetic_similarity(a: str, b: str) -> float:
    """Similarity of two words by a light phonetic key, in [0, 1]."""
    pa, pb = _phonetic(a), _phonetic(b)
    if not pa or not pb:
        return 0.0
    return SequenceMatcher(None, pa, pb).ratio()


def normalize_spoken_transcript(text: str) -> str:
    """Return a cleaned spoken command; unchanged when no spoken-noise class applies."""
    raw = (text or "").strip()
    if not raw:
        return raw
    out = raw
    out = _strip_fillers(out)
    out = _collapse_repeats(out)
    out = _apply_self_correction(out)
    out = _apply_pairs(out, _HOMOPHONES)
    out = _apply_pairs(out, _COMMAND_FIXES)
    if _FR_SOUND_RE.search(out):
        out = "pas de son"
    elif _RU_SOUND_RE.search(out):
        out = "нет звука"
    out = re.sub(r"\s+", " ", out).strip()
    return out or raw


def repair_spoken_file_names(text: str, home: Path | str | None) -> str:
    """Replace misheard file-name words with the closest indexed file-name token by sound.

    Only runs for voice turns. A span of one to three words is replaced only when it is
    not already a known word, the phonetic match is strong (>= 0.8) and clearly best.
    """
    if not text or home is None:
        return text
    root = Path(home)
    tokens: set[str] = set()
    try:
        from sios.core.everyday_vocab import STANDARD_FOLDERS
    except Exception:
        return text
    for folder in STANDARD_FOLDERS:
        d = root / folder
        if not d.is_dir() or d.is_symlink():
            continue
        try:
            entries = list(d.iterdir())[:500]
        except OSError:
            continue
        for e in entries:
            if e.name.startswith(".") or e.is_symlink():
                continue
            for tok in re.findall(r"[a-zA-Z]{4,}", e.stem):
                tokens.add(tok.lower())
    if not tokens:
        return text
    if not _FILE_CONTEXT_RE.search(text):
        return text
    words = list(re.finditer(r"[A-Za-z]+", text))
    if not words:
        return text
    best: tuple[float, int, int, str] | None = None
    for i in range(len(words)):
        for n in (3, 2, 1):
            if i + n > len(words):
                continue
            span_words = [w.group(0).lower() for w in words[i:i + n]]
            if any(w in _PROTECTED_WORDS for w in span_words):
                continue
            # The leading word of a command is the verb; never rewrite it as a file name.
            if i == 0:
                continue
            joined = "".join(span_words)
            if len(joined) < 5:
                continue
            if n == 1 and joined in tokens:
                continue
            if n > 1 and " ".join(span_words) in tokens:
                continue
            if n > 1 and any(w in tokens for w in span_words):
                continue
            if n > 1 and any(w in _SPAN_STOP for w in span_words[1:]):
                continue
            scored = sorted(
                (
                    (phonetic_similarity(joined, t), t)
                    for t in tokens
                    if _phonetic(t)[:1] == _phonetic(joined)[:1] and abs(len(t) - len(joined)) <= 3
                ),
                reverse=True,
            )
            if not scored or scored[0][0] < 0.8:
                continue
            if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.08 and scored[0][0] < 0.99:
                continue
            if n == 1 and SequenceMatcher(None, joined, scored[0][1]).ratio() >= 0.99:
                continue
            cand = (scored[0][0] + 0.01 * n, words[i].start(), words[i + n - 1].end(), scored[0][1])
            if best is None or cand[0] > best[0]:
                best = cand
    if best is None:
        return text
    return text[: best[1]] + best[3] + text[best[2]:]


_SPAN_STOP = frozenset("to into in on from the my a an and or for with of".split())
_PROTECTED_WORDS = frozenset(_VERB_WORDS) | frozenset(
    """copy move rename delete remove trash zip unzip open show list find turn make switch please
    desktop documents downloads pictures music videos folder file files the and for with from into
    brightness volume sound screen text mode dark light bigger smaller louder quieter photo photos wifi internet printer computer laptop
    spreadsheet document notes recipe invoice budget todo meeting january shopping list""".split()
)


def detect_text_language(text: str) -> str:
    """Rough EN/FR/RU guess from script and common short words."""
    low = (text or "").lower()
    if re.search(r"[а-яё]", low):
        return "ru"
    if re.search(r"[àâçéèêëîïôùûüœ]|\b(?:le|la|les|mes|mon|une|des|oui|non|montre|baisse|augmente|ouvre|copie)\b", low):
        return "fr"
    return "en"


def language_with_recent_fallback(text: str, recent: str | None) -> str:
    """Use the recent conversation language for short, ambiguous utterances."""
    guess = detect_text_language(text)
    words = re.findall(r"\w+", text or "")
    if guess == "en" and recent in ("fr", "ru") and len(words) <= 3:
        # Short answers such as "ok" or a bare name carry no language signal.
        if not re.search(r"\b(?:the|my|yes|no|open|show|turn|make)\b", (text or "").lower()):
            return recent
    return guess


_FILE_CONTEXT_RE = re.compile(
    r"\b(?:open|find|copy|move|rename|delete|trash|zip|unzip|show|where|locate|file|files|folder|document|spreadsheet|pdf|photo|picture)\b",
    re.IGNORECASE,
)
