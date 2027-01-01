"""Multilingual intent vocabulary and typo-tolerant matching for everyday requests (ADR 0204).

Keeps everyday understanding maintainable via small, structured EN/FR/RU synonym
tables and edit-distance / fuzzy filename matching rather than sprawling per-phrase
regular expressions. Pure stdlib, fast import, zero network or shell calls.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

STANDARD_FOLDERS: tuple[str, ...] = (
    "Documents",
    "Downloads",
    "Pictures",
    "Music",
    "Videos",
    "Desktop",
)

# Canonical folder -> EN / FR / RU synonyms and common inflections (lowercase, accent-folded where needed).
FOLDER_SYNONYMS: dict[str, tuple[str, ...]] = {
    "Documents": (
        "documents", "document", "docs", "mes documents", "dossier documents",
        "документы", "документах", "документов", "документам",
    ),
    "Downloads": (
        "downloads", "download", "telechargements", "téléchargements", "telechargement",
        "загрузки", "загрузках", "загрузок", "скачанные", "скачанных",
    ),
    "Pictures": (
        "pictures", "picture", "photos", "photo", "images", "image", "pics",
        "mes images", "mes photos",
        "картинки", "картинках", "фотографии", "фотографиях", "фото", "изображения", "изображениях",
    ),
    "Desktop": (
        "desktop", "bureau", "mon bureau",
        "рабочий стол", "рабочем столе", "рабочего стола", "рабочему столу",
    ),
    "Music": (
        "music", "musique", "ma musique",
        "музыка", "музыке", "музыки",
    ),
    "Videos": (
        "videos", "video", "movies", "vidéos", "vidéo", "mes videos",
        "видео", "фильмы", "фильмах",
    ),
}

_LIST_FOLDER_VERBS: tuple[str, ...] = (
    "show", "list", "what is in", "what's in", "whats in", "what are in",
    "inside", "contents of", "files in", "files on", "see what", "see my",
    "montre", "affiche", "qu'il y a dans", "ce qu'il y a", "contenu", "liste",
    "покажи", "покажите", "что лежит", "что находится", "что в", "что на",
    "файлы в", "файлы на", "список",
)

_DESTRUCTIVE_VERBS_RE = re.compile(
    r"\b(?:delete|erase|remove|wipe|empty|clear|clean|move|copy|zip|archive|compress|rename|format)\b"
    r"|\b(?:efface|supprime|vide|copie|deplace|compresse)\b"
    r"|удали|сотри|очисти|скопируй|перемести|заархивируй",
    re.IGNORECASE,
)

# Relative setting vocabulary: target -> (target_terms, up_terms, down_terms).
RELATIVE_SETTINGS: dict[str, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = {
    "brightness": (
        ("brightness", "screen", "display", "monitor", "backlight",
         "luminosite", "luminosité", "ecran", "écran",
         "яркость", "яркости", "экран", "дисплей", "подсветк"),
        ("brighter", "increase", "raise", "turn up", "higher", "more", "up", "too dark", "so dark", "very dark",
         "augmente", "augmenter", "monte", "monter", "plus lumineux", "plus clair", "trop sombre",
         "поярче", "ярче", "увеличь", "прибавь", "выше", "темно", "слишком темно"),
        ("darker", "dimmer", "dim", "decrease", "lower", "turn down", "less", "down", "too bright", "so bright", "very bright",
         "baisse", "baisser", "diminue", "diminuer", "moins lumineux", "moins clair", "trop lumineux", "trop clair",
         "потемнее", "темнее", "уменьши", "убавь", "ниже", "ярко", "слишком ярко", "яркий"),
    ),
    "volume": (
        ("volume", "sound", "audio", "speakers", "speaker",
         "son", "haut-parleur",
         "громкость", "громкости", "звук", "звука", "колонки"),
        ("louder", "increase", "raise", "turn up", "turn the sound up", "boost", "higher", "more", "up", "too quiet", "so quiet",
         "augmente", "augmenter", "monte", "monter", "plus fort", "trop bas",
         "погромче", "громче", "увеличь", "прибавь", "выше", "тихо", "слишком тихо"),
        ("quieter", "softer", "decrease", "lower", "turn down", "turn the sound down", "reduce", "less", "down", "too loud", "so loud",
         "baisse", "baisser", "diminue", "diminuer", "moins fort", "trop fort",
         "потише", "тише", "уменьши", "убавь", "ниже", "громко", "слишком громко"),
    ),
    "text_size": (
        ("text", "font", "letters", "words", "type", "writing", "print",
         "texte", "police", "caracteres", "caractères", "lettres",
         "текст", "шрифт", "буквы"),
        ("bigger", "larger", "increase", "enlarge", "huge", "too small", "so small", "tiny", "hard to read", "can't read", "cannot read",
         "plus grand", "plus gros", "agrandis", "agrandir", "trop petit",
         "крупнее", "покрупнее", "больше", "побольше", "увеличь", "мелкий", "слишком мелкий"),
        ("smaller", "decrease", "reduce", "shrink", "normal", "default", "too big", "too large",
         "plus petit", "reduis", "réduis", "reduire", "réduire", "trop grand",
         "мельче", "помельче", "меньше", "поменьше", "уменьши", "обычный"),
    ),
}

_DARK_MODE_TERMS = ("dark mode", "dark theme", "mode sombre", "theme sombre", "thème sombre",
                    "темный режим", "тёмный режим", "темная тема", "тёмная тема", "ночной режим")
_LIGHT_MODE_TERMS = ("light mode", "light theme", "mode clair", "theme clair", "thème clair",
                     "светлый режим", "светлая тема", "дневной режим")
_ON_TERMS = ("turn on", "enable", "switch to", "activate", "use", "set", "active", "activer", "mets", "mettez", "включи", "включить", "поставь")
_OFF_TERMS = ("turn off", "disable", "deactivate", "exit", "desactive", "désactive", "desactiver", "выключи", "выключить", "отключи")

_NET_TARGETS = (
    "wi-fi", "wifi", "internet", "network", "connection", "router", "dns", "ethernet", "online",
    "reseau", "réseau", "connexion",
    "интернет", "вайфай", "вай-фай", "сеть", "сети", "соединение", "роутер",
)
_NET_TROUBLE = (
    "slow", "sluggish", "lag", "lagging", "drop", "dropping", "disconnect", "disconnecting",
    "unstable", "crawl", "crawling", "down", "broken", "not working", "does not work",
    "cannot connect", "can't connect", "won't connect", "no internet", "offline", "check", "troubleshoot",
    "lent", "lente", "coupe", "deconnecte", "déconnecte", "marche pas", "fonctionne pas", "probleme", "problème",
    "тормозит", "медленн", "отвалива", "пропада", "обрыва", "не работает", "нет интернета", "плохо ловит", "лагает",
)

_DISK_SPACE_TERMS = (
    "disk space", "free space", "storage space", "space left", "drive space", "hard drive",
    "place il reste", "espace disque", "espace libre", "place sur mon disque", "place sur le disque",
    "свободного места", "места на диске", "место на диске", "сколько места",
)

_UNDO_EXACT_RE = re.compile(
    r"^(?:(?:actually|wait|no|oh|please|pls|ok|okay)[,!]?\s+)*"
    r"(?:(?:undo|revert|reverse|cancel)\s+(?:that|it|this|the\s+last(?:\s+change|\s+setting)?)"
    r"|(?:change|put|switch|set|turn)\s+(?:it|that|this)\s+back"
    r"|go\s+back(?:\s+to\s+(?:before|how\s+it\s+was))?"
    r"|annule(?:z)?\s+(?:ca|ça|cela|ceci)"
    r"|remets?(?:-le)?\s+comme\s+avant"
    r"|reviens\s+en\s+arriere|reviens\s+en\s+arrière"
    r"|отмени(?:те)?(?:\s+(?:это|его))?"
    r"|верни(?:те)?\s+(?:как\s+было|обратно|назад))"
    r"(?:\s+(?:please|pls|s'il\s+te\s+plait|s'il\s+te\s+plaît|пожалуйста))?\s*[.!?]*$",
    re.IGNORECASE,
)

_CONVERT_PDF_RE = re.compile(
    r"(?:\b(?:as|to|into)\s+(?:a\s+)?pdf\b|\b(?:en|в)\s+pdf\b|\bmake\s+(?:a\s+)?pdf\b|\bpdf\s+(?:of|from|version)\b)",
    re.IGNORECASE,
)
_CONVERT_VERB_RE = re.compile(
    r"\b(?:convert|turn|save|export|make|create|change|need|want|get)\b"
    r"|\b(?:convertis|convertir|transforme|enregistre|sauvegarde|exporte)\b"
    r"|конвертируй|переведи|сохрани|сделай|экспортируй",
    re.IGNORECASE,
)

# File-kind synonyms -> matching extensions (for fuzzy file search and conversion).
KIND_EXT_MAP: dict[str, tuple[str, ...]] = {
    "spreadsheet": (".xlsx", ".xls", ".ods", ".csv"),
    "excel": (".xlsx", ".xls", ".ods", ".csv"),
    "tableur": (".xlsx", ".xls", ".ods", ".csv"),
    "таблица": (".xlsx", ".xls", ".ods", ".csv"),
    "pdf": (".pdf",),
    "photo": (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"),
    "picture": (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"),
    "image": (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"),
    "document": (".txt", ".md", ".docx", ".doc", ".odt", ".rtf", ".pdf"),
    "doc": (".txt", ".md", ".docx", ".doc", ".odt", ".rtf"),
    "note": (".txt", ".md"),
    "notes": (".txt", ".md"),
    "text": (".txt", ".md"),
    "list": (".txt", ".md"),
}

_SEARCH_STOPWORDS: frozenset[str] = frozenset({
    "where", "wheres", "is", "are", "was", "were", "did", "do", "does", "go", "gone",
    "my", "the", "a", "an", "that", "this", "some", "any", "me", "find", "locate",
    "search", "for", "look", "file", "files", "folder", "called", "named", "please",
    "can", "you", "could", "i", "need", "want", "to", "as", "into", "in", "on", "of",
    "from", "save", "turn", "convert", "make", "copy", "pdf", "saved", "yesterday",
    "today", "downloaded", "recent", "last", "show", "open", "get",
})

_FILE_FIND_CUES: tuple[str, ...] = (
    "where", "wheres", "find", "locate", "search", "missing", "lost",
)


def _contains_term(low: str, term: str) -> bool:
    if " " in term or "-" in term:
        return term in low
    if term.isascii():
        return re.search(r"\b" + re.escape(term) + r"\b", low) is not None
    return term in low


def detect_folder_mention(low: str) -> str | None:
    """Return canonical standard folder name if *low* mentions one (EN/FR/RU)."""
    for canonical, syns in FOLDER_SYNONYMS.items():
        for syn in syns:
            if _contains_term(low, syn):
                return canonical
    return None


def is_folder_list_request(low: str) -> str | None:
    """Return canonical folder name if *low* asks to list/view a standard folder's contents."""
    if _DESTRUCTIVE_VERBS_RE.search(low):
        return None
    if re.search(r"\b(?:open|launch|start)\b", low) and not re.search(r"\b(?:files|inside|contents|what)\b", low):
        return None
    folder = detect_folder_mention(low)
    if not folder:
        return None
    if any(_contains_term(low, v) for v in _LIST_FOLDER_VERBS):
        has_folder_context = bool(
            re.search(
                r"\b(?:folder|directory|inside|contents?|files?\s+(?:in|on)|in\s+(?:my\s+|the\s+)?|on\s+(?:my\s+|the\s+)?|desktop|downloads)\b"
                r"|\b(?:dossier|dans\s+(?:mes|mon|le|la)|contenu)\b"
                r"|папк|лежит|находится|рабочем\s+столе|загрузках|документах|картинках|файлы\s+(?:в|на)",
                low,
            )
        )
        if has_folder_context:
            return folder
    return None


def detect_relative_setting(low: str) -> tuple[str, str] | None:
    """Detect relative setting changes (brightness/volume/text_size/dark_mode) across EN/FR/RU."""
    has_theme = any(t in low for t in _DARK_MODE_TERMS) or any(t in low for t in _LIGHT_MODE_TERMS)
    matched_targets = [
        t for t, (t_terms, _, _) in RELATIVE_SETTINGS.items()
        if any(_contains_term(low, term) for term in t_terms)
    ]
    total_targets = len(matched_targets) + (1 if has_theme else 0)
    if total_targets >= 2 and re.search(r"\b(?:and|et|и)\b", low):
        return None
    if re.search(r"\b(?:and|et|и)\b", low) and re.search(r"\b(?:mute|unmute|wi-?fi|wifi|bluetooth|focus|disturb|d[eé]ranger|concentration|remind|open|create|move|lock|screenshot|ouvre|cr[eé]e|d[eé]place|открой|создай|перемести|беспокоить)\b", low):
        return None

    # Dark/light mode first
    if any(t in low for t in _DARK_MODE_TERMS):
        if any(_contains_term(low, t) for t in _OFF_TERMS):
            return ("dark_mode", "off")
        if any(_contains_term(low, t) for t in _ON_TERMS) or low.strip() in _DARK_MODE_TERMS:
            return ("dark_mode", "on")
    if any(t in low for t in _LIGHT_MODE_TERMS):
        if any(_contains_term(low, t) for t in _ON_TERMS) or low.strip() in _LIGHT_MODE_TERMS:
            return ("dark_mode", "off")
    for target, (targets, ups, downs) in RELATIVE_SETTINGS.items():
        has_target = any(_contains_term(low, t) for t in targets)
        # Allow standalone unambiguous comparatives like "make it brighter" / "louder" / "quieter" / "dimmer"
        standalone_up = (target == "brightness" and any(_contains_term(low, w) for w in ("brighter", "поярче", "ярче"))) or (
            target == "volume" and any(_contains_term(low, w) for w in ("louder", "погромче", "громче"))
        )
        standalone_down = (target == "brightness" and any(_contains_term(low, w) for w in ("dimmer", "dim", "потемнее", "темнее"))) or (
            target == "volume" and any(_contains_term(low, w) for w in ("quieter", "потише", "тише"))
        )
        if not (has_target or standalone_up or standalone_down):
            continue
        # Avoid matching audio troubleshooting ("no sound", "sound not working") as volume change
        if target == "volume" and re.search(r"\b(?:no sound|not working|broken|cannot hear|can't hear|hear me)\b|нет звука|не работает|pas de son", low):
            continue
        # Check explicit action verb / comparative direction; down-terms checked carefully when complaint+action both appear
        # e.g. "the screen is too bright, dim it down" -> "too bright" and "dim" are both in downs!
        # e.g. "lower the volume please, it's too loud" -> "lower" and "too loud" are both in downs!
        is_down = any(_contains_term(low, w) for w in downs)
        is_up = any(_contains_term(low, w) for w in ups)
        if is_down and not is_up:
            return (target, "down")
        if is_up and not is_down:
            return (target, "up")
        if is_down and is_up:
            # Prefer explicit comparative/action word if both matched (e.g. "turn down" vs generic "more")
            for w in ("dim", "dimmer", "darker", "lower", "quieter", "smaller", "baisse", "потемнее", "потише", "уменьши", "убавь"):
                if _contains_term(low, w):
                    return (target, "down")
            for w in ("brighter", "louder", "bigger", "larger", "raise", "increase", "augmente", "поярче", "погромче", "крупнее", "увеличь"):
                if _contains_term(low, w):
                    return (target, "up")
    return None


def is_network_trouble_request(low: str) -> bool:
    """True when *low* describes slow, dropping, or broken Wi-Fi / internet / network (EN/FR/RU)."""
    has_net = any(_contains_term(low, t) for t in _NET_TARGETS)
    if not has_net:
        return False
    return any(_contains_term(low, t) for t in _NET_TROUBLE)


def is_disk_space_request(low: str) -> bool:
    """True when *low* asks how much free disk/storage space is left (EN/FR/RU)."""
    return any(t in low for t in _DISK_SPACE_TERMS)


def is_undo_request(low: str) -> bool:
    """True when *low* asks to undo or revert the last change (EN/FR/RU)."""
    return _UNDO_EXACT_RE.match((low or "").strip()) is not None


def is_convert_to_pdf_request(low: str) -> bool:
    """True when *low* asks to convert/save/turn a file/spreadsheet/document into a PDF."""
    return bool(_CONVERT_PDF_RE.search(low) and _CONVERT_VERB_RE.search(low))


def edit_distance_le(a: str, b: str, limit: int) -> bool:
    """True when Levenshtein distance between *a* and *b* is <= *limit*."""
    if abs(len(a) - len(b)) > limit:
        return False
    if a == b:
        return True
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i] + [0] * len(b)
        row_min = i
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            val = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
            curr[j] = val
            if val < row_min:
                row_min = val
        if row_min > limit:
            return False
        prev = curr
    return prev[-1] <= limit


def fuzzy_token_score(q_tok: str, cand_tok: str) -> float:
    """Return match score in [0.0, 1.0] between a query token and a candidate token."""
    if not q_tok or not cand_tok:
        return 0.0
    if q_tok == cand_tok:
        return 1.0
    if len(q_tok) >= 3 and (q_tok in cand_tok or cand_tok in q_tok):
        return 0.88
    if len(q_tok) >= 4 and len(cand_tok) >= 4:
        max_dist = 1 if min(len(q_tok), len(cand_tok)) <= 5 else 2
        if edit_distance_le(q_tok, cand_tok, max_dist):
            return 0.82
        ratio = SequenceMatcher(None, q_tok, cand_tok).ratio()
        if ratio >= 0.74:
            return ratio
    return 0.0


def looks_like_fuzzy_file_find(low: str) -> bool:
    """True when *low* looks like a file-finding query, even with typos (e.g. 'weres', 'whre', 'fnd')."""
    if re.search(r"\b(?:left\s+off|pick\s+up\s+where|resume\s+where)\b", low):
        return False
    if re.search(r"\b(?:where|find|locate|search|did\s+my)\b|où\s+est|ou\s+est|где|найди", low):
        return True
    tokens = re.findall(r"[a-z]{3,}", low)
    for tok in tokens[:4]:
        if tok in {"were", "here", "there", "what", "when", "with", "will", "want"}:
            continue
        for cue in _FILE_FIND_CUES:
            if len(tok) >= 4 and edit_distance_le(tok, cue, 2 if len(cue) >= 5 else 1):
                return True
    return False


def fuzzy_find_user_files(
    query: str,
    home: Path,
    *,
    exts: frozenset[str] | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Typo-tolerant search across standard user folders (no symlinks, no hidden files)."""
    raw_tokens = [t.lower() for t in re.findall(r"[a-zA-Z0-9а-яА-ЯёЁ]{2,}", query or "")]
    q_tokens = [t for t in raw_tokens if t not in _SEARCH_STOPWORDS]
    # Also detect requested file-kind extensions (including typo'd kind names like 'spredsheet')
    kind_exts: set[str] = set()
    content_tokens: list[str] = []
    for tok in q_tokens:
        matched_kind = False
        for kname, kexts in KIND_EXT_MAP.items():
            if tok == kname or (len(tok) >= 5 and len(kname) >= 5 and edit_distance_le(tok, kname, 2)):
                kind_exts.update(kexts)
                matched_kind = True
                break
        if not matched_kind or tok in {"todo", "list", "notes", "note", "recipe", "budget", "invoice"}:
            content_tokens.append(tok)

    if not content_tokens and not kind_exts:
        return []

    scored: list[tuple[float, Path, str]] = []
    seen = 0
    for folder in STANDARD_FOLDERS:
        root = home / folder
        if not root.is_dir() or root.is_symlink():
            continue
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            seen += 1
            if seen > 500:
                break
            if entry.name.startswith(".") or entry.is_symlink() or not entry.is_file():
                continue
            ext = entry.suffix.lower()
            if exts is not None and ext not in exts:
                continue
            stem_tokens = [t.lower() for t in re.findall(r"[a-zA-Z0-9а-яА-ЯёЁ]{2,}", entry.stem)]
            name_low = entry.name.lower()

            token_score = 0.0
            matched_tokens = 0
            for qt in content_tokens:
                best = 0.0
                if qt in name_low:
                    best = 0.95 if qt in stem_tokens else 0.85
                else:
                    for st in stem_tokens:
                        s = fuzzy_token_score(qt, st)
                        if s > best:
                            best = s
                if best >= 0.72:
                    token_score += best
                    matched_tokens += 1

            ext_bonus = 0.6 if (kind_exts and ext in kind_exts) else 0.0
            # Require at least one content token match (or ext match if query only named a kind)
            if content_tokens and matched_tokens == 0:
                continue
            total = token_score + ext_bonus
            if total >= 0.72:
                scored.append((total, entry, folder))

    scored.sort(key=lambda item: (-item[0], item[1].name.lower()))
    out: list[dict[str, Any]] = []
    for score, path, folder in scored[:limit]:
        out.append({
            "path": str(path),
            "name": path.name,
            "folder": folder,
            "score": round(score, 3),
        })
    return out
