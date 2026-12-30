"""Lightweight multilingual (EN/FR/RU) text normalization and typo tolerance (ADR 0185).

Provides fast, cached, pure-stdlib helpers for deterministic routing:
- Unicode NFKC + accent folding (French diacritics, Russian ё -> е)
- Conservative Damerau-Levenshtein typo correction against a curated OS-domain
  vocabulary (never mutates file paths, filenames with extensions, URLs, or numbers)
- Zero heavy imports so `import sios.cli` stays well under budget.
"""

from __future__ import annotations

from functools import lru_cache
import re
import unicodedata

# Curated distinctive OS-domain vocabulary (EN / FR / RU) for conservative typo correction.
# Words are >= 5 chars (or unambiguous 4-char domain nouns) to avoid false-positive collisions.
_DOMAIN_VOCAB: tuple[str, ...] = (
    # English
    "volume", "brightness", "screen", "display", "bluetooth", "screenshot",
    "battery", "notifications", "notification", "reminder", "reminders",
    "downloads", "documents", "pictures", "desktop", "folder", "directory",
    "install", "uninstall", "remove", "update", "upgrade", "rewind", "restore",
    "resume", "continue", "session", "workspace", "snapshot", "snapshots",
    "previous", "version", "setting", "settings", "printer", "printers",
    "archive", "extract", "unpack", "unzip", "speaker", "speakers",
    "headphone", "headphones", "earbuds", "storage", "duplicate", "duplicates",
    "password", "credentials", "privacy", "network", "silence", "disturb",
    # French (accent-folded canonical forms + accented forms where needed)
    "luminosite", "batterie", "telechargements", "dossier", "repertoire",
    "rappel", "rappeler", "rappelle", "installe", "installer", "desinstalle",
    "desinstaller", "supprime", "supprimer", "capture", "ecran", "ecouteurs",
    "reglage", "reglages", "parametre", "parametres", "restauration",
    "restaurer", "restaure", "precedent", "precedente", "ancienne", "rembobine",
    "reprends", "reprendre", "decompresse", "decompresser", "execute", "executer",
    "demarre", "demarrer", "affiche", "afficher", "montre", "montrer",
    "deplace", "deplacer", "economie", "energie", "filtre", "nocturne",
    "logiciel", "logiciels", "application", "applications", "heure",
    # Russian (ё folded to е)
    "громкость", "громкости", "яркость", "яркости", "блютуз", "батарея",
    "батареи", "скриншот", "уведомления", "уведомлений", "напоминание",
    "напомни", "загрузки", "загрузок", "загрузках", "документы", "документах",
    "изображения", "установи", "установить", "удали", "удалить", "обнови",
    "обновить", "восстанови", "восстановить", "откати", "откатить", "верни",
    "продолжи", "продолжить", "сессию", "сессия", "версию", "версия",
    "настройку", "настройки", "распакуй", "распаковать", "запусти", "запустить",
    "открой", "открыть", "покажи", "показать", "перенеси", "перенести",
    "перекинь", "создай", "создать", "времени", "время", "наушники",
    "наушников", "экономный", "ночной", "приложение", "программу", "программы",
    "браузер", "архив", "папку", "папка", "области", "экран", "экрана",
)

_DOMAIN_VOCAB_SET: frozenset[str] = frozenset(_DOMAIN_VOCAB)

# Common short/everyday non-domain words that must never be fuzzy-rewritten.
_STOPWORDS: frozenset[str] = frozenset({
    "about", "after", "again", "being", "below", "between", "bring", "check",
    "could", "doing", "every", "first", "found", "going", "great", "hello",
    "house", "later", "leave", "maybe", "might", "money", "music", "never",
    "night", "order", "other", "phone", "photo", "place", "please", "point",
    "quick", "quiet", "right", "saved", "shift", "short", "since", "small",
    "sound", "start", "still", "stuff", "thank", "thanks", "their", "there",
    "these", "thing", "think", "those", "today", "under", "using", "video",
    "water", "where", "which", "while", "whole", "world", "would", "write",
    "avant", "avoir", "baisse", "bonne", "cette", "comme", "coupe", "faire",
    "lance", "merci", "moins", "monte", "notre", "ouvre", "parce", "peut",
    "plus", "pour", "quand", "salut", "votre",
    "будет", "вчера", "делал", "делать", "домой", "завтра", "здесь", "когда",
    "можно", "назад", "нужен", "нужно", "очень", "подскажи", "после", "потом", "привет",
    "прямо", "сейчас", "снова", "спасибо", "также", "теперь", "только", "чтобы",
})

# Small explicit map for ultra-common colloquial/short typos (<5 chars or slang)
_COLLOQUIAL_CANON: dict[str, str] = {
    "heur": "heure",
    "volme": "volume",
    "volum": "volume",
    "notifs": "notifications",
    "notif": "notifications",
    "blutooth": "bluetooth",
    "bluetoth": "bluetooth",
    "blutoth": "bluetooth",
    "screan": "screen",
    "scren": "screen",
    "скока": "сколько",
    "щас": "сейчас",
    "прогу": "программу",
    "скрин": "скриншот",
}

_TOKEN_RE = re.compile(r"([A-Za-zÀ-ÿа-яА-ЯёЁ0-9._/~:-]+)")


@lru_cache(maxsize=1024)
def fold_accents(text: str) -> str:
    """Fold French diacritics and Russian ё -> е while preserving Cyrillic & Latin letters."""
    if not text:
        return ""
    norm = unicodedata.normalize("NFKC", text)
    out: list[str] = []
    for ch in norm:
        if ch == "ё":
            out.append("е")
        elif ch == "Ё":
            out.append("Е")
        elif "À" <= ch <= "ÿ" or "Ā" <= ch <= "ɏ":
            decomp = unicodedata.normalize("NFD", ch)
            base = "".join(c for c in decomp if unicodedata.category(c) != "Mn")
            out.append(base or ch)
        else:
            out.append(ch)
    return "".join(out)


def _damerau_distance(a: str, b: str, max_dist: int) -> int:
    """Bounded Damerau-Levenshtein distance (returns max_dist + 1 if exceeded)."""
    la, lb = len(a), len(b)
    if abs(la - lb) > max_dist:
        return max_dist + 1
    if a == b:
        return 0
    prev2: list[int] | None = None
    prev1 = list(range(lb + 1))
    for i in range(1, la + 1):
        curr = [i] + [0] * lb
        row_min = i
        ai = a[i - 1]
        for j in range(1, lb + 1):
            cost = 0 if ai == b[j - 1] else 1
            val = min(prev1[j] + 1, curr[j - 1] + 1, prev1[j - 1] + cost)
            if (
                prev2 is not None
                and i > 1
                and j > 1
                and ai == b[j - 2]
                and a[i - 2] == b[j - 1]
            ):
                trans = prev2[j - 2] + 1
                if trans < val:
                    val = trans
            curr[j] = val
            if val < row_min:
                row_min = val
        if row_min > max_dist:
            return max_dist + 1
        prev2 = prev1
        prev1 = curr
    return prev1[lb]


def _is_cyrillic(word: str) -> bool:
    return bool(word) and ("Ѐ" <= word[0] <= "ӿ")


_LATIN_VOCAB: tuple[str, ...] = tuple(w for w in _DOMAIN_VOCAB if not _is_cyrillic(w))
_CYRILLIC_VOCAB: tuple[str, ...] = tuple(w for w in _DOMAIN_VOCAB if _is_cyrillic(w))


@lru_cache(maxsize=1024)
def correct_domain_token(token: str) -> str:
    """Return canonical domain word if `token` is a close typo, else `token` unchanged."""
    folded = fold_accents(token).lower()
    if not folded or folded in _DOMAIN_VOCAB_SET or folded in _STOPWORDS:
        return token
    if folded in _COLLOQUIAL_CANON:
        return _COLLOQUIAL_CANON[folded]
    # Never touch paths, filenames with extensions, numbers, or short words
    if len(folded) < 5 or any(ch in folded for ch in "./~:-0123456789"):
        return token
    vocab = _CYRILLIC_VOCAB if _is_cyrillic(folded) else _LATIN_VOCAB
    max_d = 1 if len(folded) < 8 else 2
    best_word: str | None = None
    best_dist = max_d + 1
    first = folded[0]
    for cand in vocab:
        if abs(len(cand) - len(folded)) > max_d:
            continue
        # Require same first letter for distance 2, or same first/second letter for distance 1
        if max_d == 2 and cand[0] != first:
            continue
        if max_d == 1 and cand[0] != first and (len(cand) < 2 or cand[1] != first):
            continue
        d = _damerau_distance(folded, cand, min(max_d, best_dist - 1))
        if d < best_dist:
            best_dist = d
            best_word = cand
            if d == 1 and len(folded) < 8:
                break
    return best_word if best_word is not None else token


@lru_cache(maxsize=1024)
def normalize_domain_typos(text: str) -> str:
    """Normalize domain-keyword typos and fold accents in a lowercased routing copy.

    Preserves file paths, filenames with extensions, URLs, and numbers untouched.
    """
    if not text:
        return ""
    folded = fold_accents(text).lower()

    def _repl(m: re.Match[str]) -> str:
        tok = m.group(1)
        if any(ch in tok for ch in "./~:-") or any(ch.isdigit() for ch in tok):
            return tok
        return correct_domain_token(tok)

    return _TOKEN_RE.sub(_repl, folded)
