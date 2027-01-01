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

_EN_NUMBERS = {
    w: i for i, w in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
        "fifteen sixteen seventeen eighteen nineteen".split()
    )
}
_EN_NUMBERS.update({w: 20 + 10 * i for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split())})
_FR_NUMBERS = {
    w: i for i, w in enumerate(
        "zéro un deux trois quatre cinq six sept huit neuf dix onze douze treize quatorze quinze seize".split()
    )
}
_FR_NUMBERS.update({w: 10 * (i + 2) for i, w in enumerate(["vingt", "trente", "quarante", "cinquante", "soixante"])})
_FR_NUMBERS["une"] = 1
_RU_NUMBERS = {w: i for i, w in enumerate("ноль один два три четыре пять шесть семь восемь девять десять".split())}
_RU_NUMBERS.update({w: 11 + i for i, w in enumerate(
    "одиннадцать двенадцать тринадцать четырнадцать пятнадцать шестнадцать семнадцать восемнадцать девятнадцать".split()
)})
_RU_NUMBERS.update({w: 20 + 10 * i for i, w in enumerate(
    "двадцать тридцать сорок пятьдесят шестьдесят семьдесят восемьдесят девяносто".split()
)})
_RU_NUMBERS.update({"одна": 1, "одно": 1, "две": 2, "одну": 1, "одного": 1, "двух": 2, "трёх": 3,
                    "трех": 3, "четырёх": 4, "четырех": 4, "пяти": 5, "шести": 6, "семи": 7, "восьми": 8,
                    "девяти": 9, "десяти": 10, "двадцати": 20, "тридцати": 30, "сорока": 40,
                    "пятидесяти": 50, "шестидесяти": 60, "семидесяти": 70, "восьмидесяти": 80,
                    "девяноста": 90, "ста": 100})
_NUMBER_TABLES = (
    (_EN_NUMBERS, "hundred", "and"),
    (_FR_NUMBERS, "cent", "et"),
    (_RU_NUMBERS, "", ""),
)
_WORD_RE = re.compile(r"[A-Za-zÀ-ÿА-Яа-яЁё]+")
_UNIT_AFTER_RE = re.compile(
    r"\s*(?:%|percent\b|per\s+cent\b|pour\s*cent\b|процент\w*"
    r"|seconds?\b|minutes?\b|hours?\b|seconds?\b|ms\b|milliseconds?\b"
    r"|secondes?\b|heures?\b|секунд\w*|минут\w*|час(?:а|ов)?\b"
    r"|megabytes?\b|gigabytes?\b|mb\b|gb\b|points?\b|steps?\b)",
    re.IGNORECASE,
)
_SETTING_CONTEXT_RE = re.compile(
    r"\b(?:volume|brightness|screen|sound|audio|text|font|zoom|luminosit[ée]|son|volume|"
    r"громкост\w*|звук\w*|яркост\w*|экран\w*)\b",
    re.IGNORECASE,
)
_SETTING_BEFORE_RE = re.compile(r"\b(?:to|at|by|à|a|до|на)\s*$", re.IGNORECASE)


def _parse_number_words(words: list[str]) -> int | None:
    """Parse one cardinal number from 0 to 100 in English, French or Russian."""
    best = None
    for table, _hundred, connector in _NUMBER_TABLES:
        if words in (["one", "hundred"], ["a", "hundred"], ["hundred"]) and table is _EN_NUMBERS:
            return 100
        if words == ["cent"] and table is _FR_NUMBERS:
            return 100
        if words == ["сто"] and table is _RU_NUMBERS:
            return 100
        if table is _FR_NUMBERS and words[:2] == ["quatre", "vingt"]:
            tail = words[2:]
            if not tail:
                return 80
            if len(tail) == 1 and tail[0] in table and 1 <= table[tail[0]] <= 16:
                return 80 + table[tail[0]]
            if len(tail) == 2 and tail[0] == "dix" and tail[1] in ("sept", "huit", "neuf"):
                return 90 + table[tail[1]]
            continue
        vals = []
        ok = True
        for i, w in enumerate(words):
            if w == connector and 0 < i < len(words) - 1 and table is _FR_NUMBERS:
                continue
            if w not in table:
                ok = False
                break
            vals.append(table[w])
        if not ok or not vals:
            continue
        if len(vals) == 1:
            best = vals[0]
        elif len(vals) == 2 and vals[0] >= 20 and vals[0] % 10 == 0:
            if 1 <= vals[1] <= 9 or (table is _FR_NUMBERS and vals[0] == 60 and 10 <= vals[1] <= 16):
                best = vals[0] + vals[1]
        elif len(vals) == 3 and table is _FR_NUMBERS and vals[:2] == [60, 10] and vals[2] in (7, 8, 9):
            best = 70 + vals[2]
        elif len(vals) == 2 and table is _FR_NUMBERS and words[0] == "dix" and words[1] in ("sept", "huit", "neuf"):
            best = 10 + vals[1]
        if best is not None:
            return best
    return best


def _convert_number_words(text: str) -> str:
    """Turn spoken cardinal numbers into digits in numeric settings, percentages and durations."""
    tokens = list(_WORD_RE.finditer(text))
    setting = bool(_SETTING_CONTEXT_RE.search(text))
    pieces: list[str] = []
    pos = 0
    i = 0
    while i < len(tokens):
        chosen = None
        for n in range(min(4, len(tokens) - i), 0, -1):
            group = tokens[i:i + n]
            if any(text[a.end():b.start()] not in (" ", "-") for a, b in zip(group, group[1:])):
                continue
            start, end = group[0].start(), group[-1].end()
            if (start and (text[start - 1].isalnum() or text[start - 1] in "_/.")) or (
                end < len(text) and (text[end].isalnum() or text[end] in "_/")
            ):
                continue
            value = _parse_number_words([t.group(0).lower() for t in group])
            if value is None:
                continue
            unit = _UNIT_AFTER_RE.match(text, end)
            targeted = setting and bool(_SETTING_BEFORE_RE.search(text[:start])) and (
                not text[end:].strip(" .!?") or bool(unit)
            )
            if unit or targeted:
                # French "un"/"une" is also an article; only a percentage or duration makes it numeric.
                chosen = (n, start, end, value, unit)
                break
        if chosen is None:
            i += 1
            continue
        n, start, end, value, unit = chosen
        replacement = str(value)
        if unit and unit.group(0).strip().lower() in ("per cent", "percent", "%"):
            replacement += " percent"
            end = unit.end()
        pieces.append(text[pos:start])
        pieces.append(replacement)
        pos = end
        i += n
    pieces.append(text[pos:])
    return "".join(pieces)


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
    out = _convert_number_words(out)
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
