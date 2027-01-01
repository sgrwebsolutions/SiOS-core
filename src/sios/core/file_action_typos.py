"""Lightweight typo correction for the leading verb of a conversational file action."""

from __future__ import annotations

import re


_COMMAND_VERBS = (
    "copy", "move", "rename", "duplicate", "delete", "remove", "trash",
    "unzip", "extract", "unpack", "compress", "archive",
    "copie", "copier", "déplace", "deplace", "déplacer", "renomme", "renommer",
    "duplique", "dupliquer", "supprime", "supprimer",
    "скопируй", "скопировать", "перемести", "переместить", "перенеси", "переименуй",
    "переименовать", "удали", "заархивируй", "распакуй", "распаковать",
)
_EXACT_COMMAND_VERBS = frozenset(_COMMAND_VERBS + (
    "zip", "put", "place", "send", "cp", "mv", "create", "make", "del", "efface", "compresse",
    "range", "положи", "выбрось", "сжми", "архивируй",
))
# Real words one typo away from a file-action verb must keep their own meaning.
_NOT_VERB_TYPOS = frozenset(
    (
        'archived', 'archives', 'attract', 'complete', 'compresses', 'contract', 'cope', 'copied',
        'copies', 'cove', 'crash', 'delegate', 'deleted', 'deletes', 'duplicated', 'duplicates',
        'extracted', 'extracts', 'love', 'mode', 'more', 'morel', 'moved', 'mover',
        'moves', 'movie', 'package', 'relay', 'release', 'remote', 'removed', 'removes',
        'select', 'selects', 'trace', 'track', 'tracks', 'unlock', 'мотор', 'удалить',
        'укажи',
    )
)
_COMMAND_PREFIX_RE = re.compile(
    r"^(?:(?:please|pls|now|hey|ok|okay|sios|can\s+you|could\s+you|would\s+you|"
    r"s'il\s+te\s+pla[îi]t|s'il\s+vous\s+pla[îi]t|пожалуйста|теперь)[,!\s]+)*",
    re.IGNORECASE,
)


def _typo_distance(a: str, b: str) -> int:
    """Optimal string alignment distance: insertion, deletion, substitution, adjacent swap."""
    prev2: list[int] = []
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return prev[-1]


def correct_file_action_typo(raw: str) -> str | None:
    """Return the request with a misspelled leading file-action verb corrected, else None."""
    text = (raw or "").strip()
    if not text or len(text) > 240:
        return None
    prefix = _COMMAND_PREFIX_RE.match(text)
    start = prefix.end() if prefix else 0
    m = re.match(r"([^\W\d_]+)(\s+\S.*)$", text[start:], re.DOTALL)
    if not m:
        return None
    word = m.group(1).lower()
    if word in _EXACT_COMMAND_VERBS or word in _NOT_VERB_TYPOS or len(word) < 3:
        return None
    candidates = list(_COMMAND_VERBS)
    rest = m.group(2)
    if re.match(r"\s+(?:a\s+|an\s+|new\s+|un\s+|nouveau\s+|новую\s+|новый\s+)*(?:folder|directory|dossier|папку|папка)\b", rest, re.IGNORECASE):
        candidates.extend(("create", "crée", "создай"))
    best: list[tuple[int, str]] = []
    for verb in candidates:
        limit = 2 if len(verb) >= 7 and word[:1] == verb[:1] and min(len(word), len(verb)) >= 6 else 1
        if abs(len(word) - len(verb)) > limit:
            continue
        dist = _typo_distance(word, verb)
        if dist <= limit:
            best.append((dist, verb))
    if not best:
        return None
    best.sort()
    top = best[0][0]
    winners = [v for d, v in best if d == top]
    verb = winners[0]
    # Several translations may be equally close (copy/copie); accept only equivalent actions.
    groups = (
        {"copy", "copie", "copier", "скопируй", "скопировать"},
        {"move", "déplace", "deplace", "déplacer", "перемести", "переместить", "перенеси"},
        {"rename", "renomme", "renommer", "переименуй", "переименовать"},
        {"duplicate", "duplique", "dupliquer"},
        {"delete", "remove", "trash", "supprime", "supprimer", "удали"},
        {"unzip", "extract", "unpack", "распакуй", "распаковать"},
        {"compress", "archive", "заархивируй"},
        {"create", "crée", "создай"},
    )
    if any(not any(verb in g and w in g for g in groups) for w in winners[1:]):
        return None
    return text[:start] + verb + rest


