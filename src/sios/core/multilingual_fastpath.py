"""Multilingual EN/FR/RU fast-path rules for standard settings, storage, reminders, apps & chains (Upgrade 95 / ADR 0171).

Handles standard, textbook English/French/Russian commands deterministically in < 2 ms
without waking Ollama. Colloquial, indirect, or free-form phrasings fall through to
the local LLM planner (local_planner.py) with structured JSON output and repair-once.
"""

from __future__ import annotations

import re
# secrets loads only when a chain plan id is made; disk space uses os.statvfs (ADR 0202).
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from sios.core.text_norm import normalize_domain_typos
# sios.security.guard loads on the first path-token check instead of at import (ADR 0202).
def is_secret_path(path):
    from sios.security.guard import is_secret_path as _guard_is_secret_path

    return _guard_is_secret_path(path)

_UNSAFE_OR_SECRET_RE = re.compile(
    r"(?:\bsudo\b|\beval\s*\(|\bexec\s*\(|&&|\|\||;|\x60|\$\("
    r"|/etc/shadow|/etc/passwd|\.\./|~/\.ssh|\.ssh/|~/\.gnupg|\.gnupg/"
    r"|~/\.aws|\.aws/credentials|~/\.kube|id_rsa|id_ed25519|wallet\.dat)",
    re.IGNORECASE,
)

# General structural multi-step detection across EN, FR, RU (verbs, conjunctions, sequencers).
_SINGLE_STEP_IDIOM_RE = re.compile(
    r"(?:\b(?:copy\s+and\s+paste|cut\s+and\s+paste|save\s+and\s+close|search\s+and\s+replace"
    r"|drag\s+and\s+drop|do\s+not\s+disturb|turn\s+off\s+and\s+on|back\s+and\s+forth"
    r"|check\s+(?:system\s+)?health\s+and\s+privacy|health\s+and\s+activity|download\s+and\s+install)\b"
    r"|\b(?:ne\s+pas\s+d[ée]ranger|t[ée]l[ée]charge[rz]?\s+et\s+installe[rz]?)\b"
    r"|не\s+беспокоить|скачай\s+и\s+установи)",
    re.IGNORECASE,
)

_SEQUENCER_SPLIT_RE = re.compile(
    r"(?:\s*->\s*|\s*;\s*"
    r"|\s*,?\s+(?:and\s+then|then|after\s+that|afterwards|next,|finally,)\s+"
    r"|\s*,?\s+(?:et\s+puis|et\s+ensuite|puis|ensuite|apr[èe]s\s+[çc]a)\s+"
    r"|\s*,?\s+(?:а\s+затем|а\s+потом|затем|потом|после\s+этого)\s+)",
    re.IGNORECASE,
)

_CONJUNCTION_SPLIT_RE = re.compile(
    r"(?:\s*,\s+(?:and|et|и)\s+"
    r"|\s+(?:and\s+also|and|also|plus|et\s+aussi|et|а\s+также|и)\s+"
    r"|\s*,\s+)",
    re.IGNORECASE,
)

_NUMBERED_STEPS_RE = re.compile(r"(?:^|\s)(?:1\)|1\.)\s+.+?(?:\s+)(?:2\)|2\.)\s+", re.IGNORECASE)

_ACTION_VERB_RE = re.compile(
    r"(?:\b(?:create|make|mkdir|move|copy|rename|delete|remove|trash|wipe|restore|recover"
    r"|open|launch|start|run|close|quit|remind|set|turn|switch|toggle|mute|unmute"
    r"|lower|raise|increase|decrease|dim|brighten|lock|enable|disable|check|scan"
    r"|find|search|clean|clear|archive|organize|sort|backup|save|export|pause|resume"
    r"|silence|quiet|show|list|install|uninstall|tidy|ping|nudge|notify|prepare|put|place|drop"
    r"|shift|transfer|sweep|build|alert|schedule|program|tone|adjust|change|sync|update|restart|play|stop|send)\b"
    r"|\b(?:cr[ée]e[rz]?|fais|faire|d[ée]place[rz]?|copie[rz]?|renomme[rz]?|supprime[rz]?"
    r"|efface[rz]?|restaure[rz]?|r[ée]cup[èe]re[rz]?|ouvre|ouvrir|lance[rz]?|ferme[rz]?"
    r"|rappelle[rz]?|mets|mettre|r[èe]gle[rz]?|coupe[rz]?|baisse[rz]?|monte[rz]?"
    r"|augmente[rz]?|diminue[rz]?|verrouille[rz]?|active[rz]?|d[ée]sactive[rz]?"
    r"|v[ée]rifie[rz]?|nettoie|nettoyer|organise[rz]?|sauvegarde[rz]?|[ée]teins|allume[rz]?"
    r"|trouve[rz]?|affiche[rz]?|range[rz]?|trie[rz]?|pr[ée]pare[rz]?|programme[rz]?|pr[ée]vien[st]?|pr[ée]venir|transf[èe]re[rz]?|change[rz]?|ajoute[rz]?|envoie[rz]?|pose[rz]?|pense[rz]?)\b"
    r"|(?:(?<![а-яА-ЯёЁ])(?:создай|создать|сделай|сделать|перенеси|перенести|перемести|переместить|перекинь|перекинуть"
    r"|скопируй|переименуй|удали|удалить|сотри|восстанови|верни|открой|открыть|запусти|запустить"
    r"|закрой|напомни|напомнить|поставь|установи|запланируй|выключи|отключи|включи|убери|убавь"
    r"|уменьши|увеличь|подними|снизь|заблокируй|проверь|найди|почисти|очисти|организуй"
    r"|сохрани|покажи|приглуши|прибери|положи|измени|настрой)(?![а-яА-ЯёЁ])))",
    re.IGNORECASE,
)

# Standard textbook EN/FR/RU single-step patterns (no bench-specific idioms).
_MUTE_RE = re.compile(
    r"(?:\b(?:mute|unmute)\b(?:\s+(?:the\s+)?(?:audio|sound|volume|speakers?))?"
    r"|\bturn\s+(?:off|on)\s+(?:the\s+)?(?:sound|audio)\b"
    r"|\b(?:coupe|d[ée]sactive|remets|r[ée]active)\s+(?:le\s+)?(?:son|audio)\b"
    r"|(?:выключи|отключи|убери|включи|верни)\s+звук)",
    re.IGNORECASE,
)

_VOLUME_RE = re.compile(
    r"(?:\b(?:set|turn\s+down|turn\s+up|lower|raise)\s+(?:the\s+)?volume\b"
    r"|\bvolume\s+(?:to|at)\s+\d{1,3}\s*(?:%|percent)?"
    r"|\b(?:mets|r[èe]gle|baisse|monte|augmente|diminue)\s+(?:le\s+)?volume\b"
    r"|(?:поставь|сделай|уменьши|увеличь|убавь|прибавь)\s+громкость)",
    re.IGNORECASE,
)

_THEME_RE = re.compile(
    r"(?:\b(?:dark|light)\s+(?:mode|theme)\b"
    r"|\b(?:mode|th[èe]me)\s+(?:sombre|clair)\b"
    r"|(?:т[ёе]мн(?:ую|ый|ая)|светл(?:ую|ый|ая))\s+(?:тему|тема|режим))",
    re.IGNORECASE,
)

_BRIGHTNESS_RE = re.compile(
    r"(?:\b(?:lower|reduce|increase|raise|set|adjust)\s+(?:the\s+)?(?:screen\s+|display\s+)?brightness\b"
    r"|\b(?:baisse|diminue|augmente|monte|r[èe]gle)\s+(?:la\s+)?luminosit[ée]\b"
    r"|(?:уменьши|снизь|увеличь|подними)\s+яркость)",
    re.IGNORECASE,
)

_LOCK_SCREEN_RE = re.compile(
    r"(?:\block\s+(?:the\s+|my\s+)?(?:screen|computer|pc|session)\b"
    r"|\bverrouille\s+(?:l['’]?[ée]cran|la\s+session|le\s+pc|l['’]?ordinateur)\b"
    r"|(?:заблокируй|блокируй)\s+(?:экран|компьютер|сессию))",
    re.IGNORECASE,
)

_WIFI_BT_RE = re.compile(
    r"(?:\b(?:turn\s+(?:on|off)|enable|disable|toggle)\s+(?:the\s+)?(?:wi-?fi|bluetooth)\b"
    r"|\b(?:active|d[ée]sactive|allume|[ée]teins)\s+(?:le\s+)?(?:wi-?fi|bluetooth)\b"
    r"|(?:включи|отключи|выключи)\s+(?:wi-?fi|вай-?фай|bluetooth|блютуз))",
    re.IGNORECASE,
)

_FOCUS_RE = re.compile(
    r"(?:\b(?:focus\s+mode|do\s+not\s+disturb)\b"
    r"|\b(?:mode\s+concentration|ne\s+pas\s+d[ée]ranger)\b"
    r"|(?:режим\s+(?:фокусировки|концентрации|не\s+беспокоить)|не\s+беспокоить))",
    re.IGNORECASE,
)

_DISK_SPACE_RE = re.compile(
    r"(?:\b(?:free\s+(?:disk\s+)?space|disk\s+space)\b"
    r"|\bespace\s+disque\b"
    r"|(?:свободн(?:ого|ое)\s+мест[оа]\s+(?:осталось\s+)?на\s+диске|место\s+на\s+диске))",
    re.IGNORECASE,
)

_DUPLICATES_RE = re.compile(
    r"(?:\b(?:duplicate\s+files?|find\s+duplicates?)\b"
    r"|\b(?:fichiers?\s+en\s+double|doublons?)\b"
    r"|дубликат[ыов]*\s+файлов)",
    re.IGNORECASE,
)

_REMINDER_SINGLE_RE = re.compile(
    r"(?:^(?:please\s+)?(?:remind\s+me|ping\s+me|nudge\s+me|alert\s+me|set\s+(?:an?\s+)?(?:alert|reminder))\s+(.+)"
    r"|^(?:rappelle[- ]moi|fais[- ]moi\s+un\s+rappel)\s+(.+)"
    r"|^(?:напомни(?:\s+мне)?|поставь\s+напоминание|маякни(?:\s+мне)?)\s+(.+))",
    re.IGNORECASE,
)

_OPEN_APP_SINGLE_RE = re.compile(
    r"(?:^(?:please\s+)?(?:pop\s+open|open|launch|show\s+me|show|display)\s+(?:the\s+)?([a-zA-Z0-9 _-]{2,36}?)\s*(?:app|for\s+me|please)?\s*[.!?]*$"
    r"|^(?:ouvre|lance|affiche|montre(?:[- ]moi)?)\s+(?:l['’]|la\s+|le\s+|mon\s+|ma\s+|mes\s+)?([a-zA-ZÀ-ÿ0-9 _-]{2,36}?)\s*(?:s['’]il\s+te\s+pla[îi]t)?\s*[.!?]*$"
    r"|^(?:открой|запусти|покажи)\s+([а-яА-ЯёЁa-zA-Z0-9 _-]{2,36}?)(?:,\s*пожалуйста|\s+пожалуйста)?\s*[.!?]*$)",
    re.IGNORECASE,
)

_APP_NAME_MAP: dict[str, str] = {
    "calculatrice": "calculator",
    "калькулятор": "calculator",
    "navigateur": "browser",
    "браузер": "browser",
    "fichiers": "files",
    "файлы": "files",
    "paramètres": "settings",
    "настройки": "settings",
    "terminal": "terminal",
    "терминал": "terminal",
    "notes": "notes",
    "заметки": "notes",
}

_FOLDER_NAME_MAP: dict[str, str] = {
    "documents": "Documents",
    "документы": "Documents",
    "документах": "Documents",
    "документов": "Documents",
    "downloads": "Downloads",
    "téléchargements": "Downloads",
    "telechargements": "Downloads",
    "загрузки": "Downloads",
    "загрузках": "Downloads",
    "загрузок": "Downloads",
    "desktop": "Desktop",
    "bureau": "Desktop",
    "рабочий стол": "Desktop",
    "рабочем столе": "Desktop",
    "рабочего стола": "Desktop",
    "pictures": "Pictures",
    "images": "Pictures",
    "photos": "Pictures",
    "изображения": "Pictures",
    "изображениях": "Pictures",
    "изображений": "Pictures",
    "картинки": "Pictures",
    "картинках": "Pictures",
    "фотографии": "Pictures",
    "music": "Music",
    "musique": "Music",
    "музыка": "Music",
    "videos": "Videos",
    "vidéos": "Videos",
    "видео": "Videos",
}


def has_unsafe_or_secret_tokens(text: str) -> bool:
    """Return True if the request mentions a secret path or unsafe shell token."""
    raw = (text or "").strip()
    if not raw:
        return False
    if _UNSAFE_OR_SECRET_RE.search(raw):
        return True
    for tok in re.findall(r"[~./a-zA-Z0-9_-]{3,}", raw):
        if "/" in tok or tok.startswith("~") or tok.startswith("."):
            blocked, _ = is_secret_path(tok)
            if blocked:
                return True
    return False


def is_multistep_request(text: str) -> bool:
    """Structural multi-step detector covering multiple verbs, conjunctions & sequencers (EN/FR/RU)."""
    s = (text or "").strip()
    if len(s) < 8:
        return False
    if _SINGLE_STEP_IDIOM_RE.search(s):
        # Strip the single-step idiom before checking whether additional steps remain.
        s = _SINGLE_STEP_IDIOM_RE.sub(" ", s).strip()

    if _NUMBERED_STEPS_RE.search(s):
        return True
    try:
        from sios.core.everyday_vocab import detect_relative_setting

        if detect_relative_setting(text.lower()) is not None and not _SEQUENCER_SPLIT_RE.search(text) and not re.search(r"\b(?:and|et|и)\b", text.lower()):
            return False
    except Exception:
        pass

    from sios.core.everyday_tasks import parse_everyday_task

    def _is_actionable(part: str) -> bool:
        return bool(_ACTION_VERB_RE.search(part) or parse_everyday_task(part) is not None)

    # 1. Explicit sequencer (then / puis / ensuite / затем / потом / -> / ;)
    seq_parts = [p.strip() for p in _SEQUENCER_SPLIT_RE.split(s) if p and p.strip()]
    if len(seq_parts) >= 2:
        if sum(1 for p in seq_parts if _is_actionable(p)) >= 2:
            return True

    # 2. Conjunction or comma separating >= 2 clauses that each contain an action verb or everyday task
    conj_parts = [p.strip() for p in _CONJUNCTION_SPLIT_RE.split(s) if p and p.strip()]
    if len(conj_parts) >= 2:
        if sum(1 for p in conj_parts if _is_actionable(p)) >= 2:
            return True

    return False


def _canonical_folder(tok: str) -> str:
    cleaned = tok.strip().strip("\"'.,!?")
    cleaned = re.sub(
        r"^(?:the|my|le|la|les|l['’]|mon|ma|mes)\s+",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()
    low = cleaned.lower()
    return _FOLDER_NAME_MAP.get(low, cleaned)


_LEAD_IN_STRIP_RE = re.compile(
    r"^(?:(?:could|can|would)\s+you\s+(?:please\s+)?|please\s+|now\s+|then\s+|next\s+|also\s+|finally\s+"
    r"|(?:peux|pourrais)-tu\s+|s['’]il\s+te\s+pla[îi]t\s+|stp\s+|maintenant\s+|puis\s+|ensuite\s+|apr[èe]s\s+|enfin\s+|aussi\s+"
    r"|(?:можешь|пожалуйста|теперь|потом|затем|далее|также|ещ[ёе]|а\s+потом|а\s+затем)\s+)+",
    re.IGNORECASE,
)

_ANAPHORA_DEST_RE = re.compile(
    r"^(?:there|into\s+it|in\s+there|to\s+there|to\s+it|into\s+that\s+folder|to\s+that\s+folder|in\s+that\s+folder|that\s+folder"
    r"|dedans|l[àa]-dedans|dans\s+ce\s+dossier|vers\s+ce\s+dossier|dans\s+ce\s+r[ée]pertoire|vers\s+ce\s+r[ée]pertoire|ce\s+dossier"
    r"|туда|в\s+эту\s+папку|эту\s+папку|в\s+этот\s+каталог|этот\s+каталог|в\s+не[ёе]|в\s+него)$",
    re.IGNORECASE,
)

_FOLDER_TOKEN_PAT = (
    r"(?:(?:the|my|le|la|les|l['’])\s+)?"
    r"(?:рабочий\s+стол|рабочем\s+столе|рабочего\s+стола|[\wÀ-ÿа-яА-ЯёЁ./~\-]+)"
)


def _strip_clause_lead_in(clause: str) -> str:
    c = re.sub(r"\s+", " ", (clause or "").strip().rstrip(".!?"))
    c = _LEAD_IN_STRIP_RE.sub("", c).strip()
    return c


def _normalize_what_token(raw_what: str) -> str:
    low = re.sub(r"\s+", " ", (raw_what or "").strip().lower())
    if not low:
        return "files"
    for ext_key, canon in (
        ("pdf", "pdfs"),
        ("jpeg", "jpgs"),
        ("jpg", "jpgs"),
        ("png", "pngs"),
        ("webp", "webp"),
        ("gif", "gif"),
        ("heic", "heic"),
        ("zip", "zips"),
        ("csv", "csv"),
        ("txt", "txt"),
    ):
        if re.search(rf"(?<![a-z0-9]){ext_key}s?(?![a-z0-9])", low):
            return canon
    if any(k in low for k in ("photo", "image", "picture", "screenshot", "фото", "картин", "изображ")):
        return "photos"
    if any(k in low for k in ("video", "vidéo", "видео")):
        return "videos"
    if any(k in low for k in ("audio", "music", "musique", "музык")):
        return "audio"
    if any(k in low for k in ("document", "документ")):
        return "documents"
    if any(k in low for k in ("archive", "архив")):
        return "archives"
    return "files"


def _try_normalize_create_folder(c: str) -> str | None:
    # EN: make/create/mkdir/set up/prepare/build/organize a (new) folder/directory (called/named) X (in/inside/under/on Y)
    m_en = re.match(
        rf"^(?:create|make|mkdir|set\s+up|prepare|build|organize|organise)\s+(?:a\s+|me\s+a\s+)?(?:new\s+)?(?:folder|directory|dir)\s+(?:called\s+|named\s+)?([\w.-]+)(?:\s+(?:in|inside|under|on)\s+({_FOLDER_TOKEN_PAT}))?$",
        c,
        re.IGNORECASE,
    )
    if m_en:
        name = m_en.group(1).strip()
        parent = _canonical_folder(m_en.group(2)) if m_en.group(2) else "Documents"
        return f"create folder {name} in {parent}"

    # FR: crée/fais(-moi)/prépare/ajoute/organise un (nouveau) dossier/répertoire (appelé/nommé) X (dans/sur/sous Y)
    m_fr = re.match(
        rf"^(?:cr[ée]e[rz]?|fais(?:-moi)?|faire|pr[ée]pare[rz]?|ajoute[rz]?|organise[rz]?)\s+(?:un\s+)?(?:nouveau\s+)?(?:dossier|r[ée]pertoire)\s+(?:appel[ée]\s+|nomm[ée]\s+)?([\wÀ-ÿ.-]+)(?:\s+(?:dans|sur|sous)\s+({_FOLDER_TOKEN_PAT}))?$",
        c,
        re.IGNORECASE,
    )
    if m_fr:
        name = m_fr.group(1).strip()
        parent = _canonical_folder(m_fr.group(2)) if m_fr.group(2) else "Documents"
        return f"create folder {name} in {parent}"

    # RU: создай/сделай/организуй/подготовь/добавь (новую/новый) папку/каталог/директорию X (в/на Y)
    m_ru = re.match(
        rf"^(?:создай(?:те)?|сделай(?:те)?|организуй(?:те)?|подготовь(?:те)?|добавь(?:те)?)\s+(?:нов(?:ую|ый)\s+)?(?:папку|каталог|директорию)\s+(?:под\s+названием\s+|с\s+именем\s+)?([\wа-яА-ЯёЁ.-]+)(?:\s+(?:в|на)\s+({_FOLDER_TOKEN_PAT}))?$",
        c,
        re.IGNORECASE,
    )
    if m_ru:
        name = m_ru.group(1).strip()
        parent = _canonical_folder(m_ru.group(2)) if m_ru.group(2) else "Documents"
        return f"create folder {name} in {parent}"

    return None


def _format_move_clause(what_raw: str, src_raw: str, dst_raw: str) -> str:
    what = _normalize_what_token(what_raw)
    src = _canonical_folder(src_raw) if src_raw else ""
    dst_clean = (dst_raw or "").strip()
    if not dst_clean or _ANAPHORA_DEST_RE.match(dst_clean):
        dst_part = "there"
    else:
        dst_part = f"to {_canonical_folder(dst_clean)}"
    if src:
        return f"move {what} from {src} {dst_part}"
    return f"move {what} {dst_part}"


def _try_normalize_move_files(c: str) -> str | None:
    # EN: move/put/transfer/shift/drop/place/send <what> from/out of <src> (over to/into/to/in <dst> | anaphora)
    m_en = re.match(
        r"^(?:move|put|transfer|shift|drop|place|send|toss)\s+(.+?)\s+(?:from|out\s+of)\s+(.+?)\s+(?:(?:over\s+to|into|to|in)\s+(.+)|(there|into\s+it|in\s+there|to\s+there|to\s+it))$",
        c,
        re.IGNORECASE,
    )
    if m_en:
        what_raw, src_raw = m_en.group(1), m_en.group(2)
        dst_raw = m_en.group(3) or m_en.group(4) or "there"
        return _format_move_clause(what_raw, src_raw, dst_raw)

    # FR: déplace/mets/range/transfère/envoie/pose <what> depuis/de/du/des <src> (vers/dans/en <dst> | dedans/là-dedans)
    m_fr = re.match(
        r"^(?:d[ée]place[rz]?|bouge[rz]?|mets|mettre|range[rz]?|transf[èe]re[rz]?|envoie[rz]?|pose[rz]?)\s+(.+?)\s+(?:depuis|de|du|des)\s+(.+?)\s+(?:(?:vers|dans|en)\s+(.+)|(dedans|l[àa]-dedans))$",
        c,
        re.IGNORECASE,
    )
    if m_fr:
        what_raw, src_raw = m_fr.group(1), m_fr.group(2)
        dst_raw = m_fr.group(3) or m_fr.group(4) or "there"
        return _format_move_clause(what_raw, src_raw, dst_raw)

    # RU early-anaphora: перенеси/перемести/перекинь/перетащи/скинь/положи/отправь туда <what> из <src>
    m_ru_early = re.match(
        r"^(?:перенеси(?:те)?|перемести(?:те)?|перекинь(?:те)?|перетащи(?:те)?|скинь(?:те)?|положи(?:те)?|отправь(?:те)?)\s+(туда)\s+(.+?)\s+из\s+(.+)$",
        c,
        re.IGNORECASE,
    )
    if m_ru_early:
        return _format_move_clause(m_ru_early.group(2), m_ru_early.group(3), "there")

    # RU standard: <verb> <what> из <src> (в/на <dst> | туда)
    m_ru = re.match(
        r"^(?:перенеси(?:те)?|перемести(?:те)?|перекинь(?:те)?|перетащи(?:те)?|скинь(?:те)?|положи(?:те)?|отправь(?:те)?)\s+(.+?)\s+из\s+(.+?)\s+(?:(?:в|на)\s+(.+)|(туда))$",
        c,
        re.IGNORECASE,
    )
    if m_ru:
        what_raw, src_raw = m_ru.group(1), m_ru.group(2)
        dst_raw = m_ru.group(3) or m_ru.group(4) or "there"
        return _format_move_clause(what_raw, src_raw, dst_raw)

    return None


def _try_normalize_reminder(c: str) -> str | None:
    m = re.match(
        r"^(?:(?:don['’]t\s+forget\s+to\s+)?(?:remind|ping|nudge|alert|notify)\s+me\s+(.+)"
        r"|(?:set|add|schedule|create)\s+(?:an?\s+)?(?:reminder|timer|alert)\s+(.+)"
        r"|(?:pense\s+[àa]\s+me\s+rappeler|rappelle[- ]moi|pr[ée]viens[- ]moi)\s+(.+)"
        r"|(?:mets|ajoute|programme|cr[ée]e|fais(?:[- ]moi)?)\s+un\s+rappel\s+(.+)"
        r"|(?:не\s+забудь\s+напомнить(?:\s+мне)?|напомни(?:\s+мне)?|маякни(?:\s+мне)?)\s+(.+)"
        r"|(?:поставь|добавь|установи|запланируй)\s+напоминание\s+(.+))$",
        c,
        re.IGNORECASE,
    )
    if m:
        body = next((g for g in m.groups() if g), "").strip()
        if body:
            return f"remind me {body}"
    return None


def _make_chain_plan(raw_text: str, steps: list[Any]) -> Any:
    import secrets

    from sios.core.task_chain import TaskChainPlan

    approval_steps = [
        s.step_id
        for s in steps
        if s.params.get("requires_native_approval") or s.action in {"chain_delete_target", "chain_open_target"}
    ]
    return TaskChainPlan(
        chain_id=f"fp-{secrets.token_hex(4)}",
        raw_text=raw_text,
        steps=steps,
        created_at=datetime.now().isoformat(timespec="seconds"),
        original_step_count=len(steps),
        requires_native_approval_steps=approval_steps,
    )


def try_multilingual_fastpath(
    raw: str,
    *,
    base_dir: Path,
    home_dir: Path | str | None = None,
    context: Any = None,
) -> dict[str, Any] | None:
    """Fast deterministic EN/FR/RU route for standard single-step commands.

    Returns a dict {reply, intent, tab, data} or None if unhandled.
    Never handles unsafe/secret requests or multi-step chains.
    """
    cleaned = (raw or "").strip()
    if not cleaned or has_unsafe_or_secret_tokens(cleaned) or is_multistep_request(cleaned):
        return None

    norm_q = normalize_domain_typos(cleaned)
    home = Path(home_dir) if home_dir is not None else Path.home()

    if _MUTE_RE.search(norm_q):
        unmute = bool(re.search(r"\b(?:remets|r[ée]active|unmute|turn\s+on)\b|включи\s+звук|верни\s+звук", cleaned, re.I))
        action_label = "unmute audio" if unmute else "mute audio"
        return {
            "reply": f"Ready to {action_label}. Nothing has been changed yet — say yes to apply, or adjust it in Comfort.",
            "intent": "setting_audio_preview",
            "tab": "comfort",
            "data": {"read_only": True, "mutated": False, "setting": "audio_mute", "value": not unmute},
        }

    if _VOLUME_RE.search(norm_q):
        m_pct = re.search(r"\b(\d{1,3})\s*(?:%|percent|pour\s*cent|процент)?", cleaned, re.I)
        pct = min(100, max(0, int(m_pct.group(1)))) if m_pct else None
        desc = f"set volume to {pct}%" if pct is not None else "adjust the audio volume"
        return {
            "reply": f"Ready to {desc}. Nothing has been changed yet — say yes to apply, or adjust it in Comfort.",
            "intent": "setting_volume_preview",
            "tab": "comfort",
            "data": {"read_only": True, "mutated": False, "setting": "volume", "value": pct},
        }

    if _THEME_RE.search(cleaned):
        is_light = bool(re.search(r"\b(?:light|clair)\b|светл", cleaned, re.I))
        mode = "light" if is_light else "dark"
        return {
            "reply": f"Ready to switch the display to {mode} mode. Nothing has been changed yet — say yes to apply.",
            "intent": "setting_theme_preview",
            "tab": "comfort",
            "data": {"read_only": True, "mutated": False, "setting": "theme", "value": mode},
        }

    if _BRIGHTNESS_RE.search(norm_q):
        up = bool(re.search(r"\b(?:increase|raise|augmente|monte)\b|увелич|подним", cleaned, re.I))
        direction = "increase" if up else "lower"
        return {
            "reply": f"Ready to {direction} display brightness. Nothing has been changed yet — say yes to apply.",
            "intent": "setting_brightness_preview",
            "tab": "comfort",
            "data": {"read_only": True, "mutated": False, "setting": "brightness", "direction": direction},
        }

    if _LOCK_SCREEN_RE.search(cleaned):
        return {
            "reply": "Ready to lock your screen. Nothing has been changed yet — say yes to lock now.",
            "intent": "setting_lock_screen_preview",
            "tab": "privacy",
            "data": {"read_only": True, "mutated": False, "setting": "lock_screen"},
        }

    if _WIFI_BT_RE.search(norm_q):
        is_bt = bool(re.search(r"bluetooth|блютуз", cleaned, re.I))
        turn_on = bool(re.search(r"\b(?:turn\s+on|enable|active|allume)\b|включи", cleaned, re.I))
        target = "Bluetooth" if is_bt else "Wi-Fi"
        state = "on" if turn_on else "off"
        return {
            "reply": f"Ready to turn {target} {state}. Nothing has been changed yet — say yes to apply.",
            "intent": "setting_connectivity_preview",
            "tab": "devices",
            "data": {"read_only": True, "mutated": False, "setting": target.lower(), "value": state},
        }

    if _FOCUS_RE.search(cleaned):
        return {
            "reply": "Ready to turn on Focus mode (Do Not Disturb). Nothing has been changed yet — say yes to start.",
            "intent": "setting_focus_preview",
            "tab": "comfort",
            "data": {"read_only": True, "mutated": False, "setting": "focus_mode", "value": True},
        }

    if _DISK_SPACE_RE.search(cleaned):
        try:
            # Same figures as shutil.disk_usage (free = f_bavail * f_frsize) without loading shutil.
            st = os.statvfs(home if home.exists() else Path("/"))
            free_gb = round((st.f_bavail * st.f_frsize) / (1024 ** 3), 1)
            total_gb = round((st.f_blocks * st.f_frsize) / (1024 ** 3), 1)
            reply = f"You have {free_gb} GB free out of {total_gb} GB on your drive."
            data: dict[str, Any] = {
                "read_only": True,
                "mutated": False,
                "free_gb": free_gb,
                "total_gb": total_gb,
            }
        except OSError:
            reply = "I can check your free storage in Files & Storage."
            data = {"read_only": True, "mutated": False}
        return {"reply": reply, "intent": "storage_status", "tab": "files", "data": data}

    if _DUPLICATES_RE.search(cleaned):
        return {
            "reply": "Ready to scan your folders for duplicate files (read-only preview first — nothing will be deleted without your approval).",
            "intent": "duplicate_scan_preview",
            "tab": "files",
            "data": {"read_only": True, "mutated": False, "action": "duplicate_scan"},
        }

    # Generic single-step create folder, move files, or reminder across EN/FR/RU
    norm_single = _normalize_multilingual_clause(cleaned)
    if norm_single and norm_single.startswith(("create folder ", "move ", "remind me ")):
        from sios.core.assistant_context import sanitize_context
        from sios.core.task_chain import _parse_single_step, format_chain_plan_reply

        ctx_obj = sanitize_context(context)
        last_folder = Path(ctx_obj.focused_folder) if ctx_obj.focused_folder else None
        step, _ = _parse_single_step(norm_single, 1, home=home, ctx=ctx_obj, last_folder=last_folder)
        if step.action in {"chain_create_folder", "chain_move_files", "chain_reminder"}:
            plan = _make_chain_plan(cleaned, [step])
            return {
                "reply": format_chain_plan_reply(plan),
                "intent": "task_chain_plan",
                "tab": "files",
                "data": {
                    "read_only": True,
                    "mutated": False,
                    "pending_proposal": True,
                    "plan": plan.to_dict(),
                },
                "plan_obj": plan,
            }

    m_open = _OPEN_APP_SINGLE_RE.match(cleaned)
    if m_open:
        raw_target = next((g for g in m_open.groups() if g), "").strip()
        if raw_target and "." not in raw_target and not any(w in raw_target.lower() for w in ("http://", "https://", "sudo", "/")):
            cleaned_target = re.sub(
                r"^(?:(?:the|my|le|la|les|mon|ma|mes|мои|мою|мой)\s+)?(?:(?:folder|directory|dossier|r[ée]pertoire|папку|папка|каталог)\s+)?",
                "",
                raw_target,
                flags=re.IGNORECASE,
            ).strip() or raw_target
            low_clean = re.sub(r"\s+(?:folder|directory|dossier|r[ée]pertoire|папка|папку)$", "", cleaned_target.lower()).strip()
            norm_folder = _FOLDER_NAME_MAP.get(low_clean) or _FOLDER_NAME_MAP.get(cleaned_target.lower())
            if norm_folder == "Downloads":
                folder_path = home / norm_folder
                return {
                    "reply": f"Opening your {norm_folder} folder ({folder_path}).",
                    "intent": "open_folder",
                    "tab": "files",
                    "data": {
                        "read_only": True,
                        "mutated": False,
                        "folder": norm_folder,
                        "path": str(folder_path),
                    },
                }
            from sios.core.everyday_vocab import is_folder_list_request

            if is_folder_list_request(cleaned.lower()):
                return None
            norm_target = _APP_NAME_MAP.get(
                cleaned_target.lower(),
                _FOLDER_NAME_MAP.get(cleaned_target.lower(), cleaned_target),
            )
            from sios.core.task_chain import _parse_single_step, format_chain_plan_reply

            step, _ = _parse_single_step(f"open {norm_target}", 1, home=home, ctx=None, last_folder=None)
            plan = _make_chain_plan(cleaned, [step])
            return {
                "reply": format_chain_plan_reply(plan),
                "intent": "task_chain_plan",
                "tab": "apps",
                "data": {
                    "read_only": True,
                    "mutated": False,
                    "pending_proposal": True,
                    "plan": plan.to_dict(),
                },
                "plan_obj": plan,
            }

    return None


def _split_multilingual_clauses(text: str) -> list[str]:
    """Compositional verb-aware multi-step splitter across EN/FR/RU."""
    clauses = [text.strip()]
    for sep in (
        _SEQUENCER_SPLIT_RE,
        re.compile(r"\s*,\s+(?:and|et|и)\s+", re.IGNORECASE),
        re.compile(r"\s+(?:and\s+also|and|et\s+aussi|et|а\s+также|и)\s+", re.IGNORECASE),
        re.compile(r"\s*,\s+"),
    ):
        next_clauses: list[str] = []
        for clause in clauses:
            from sios.core.everyday_tasks import parse_everyday_task

            parts = [p.strip(" ,.;!?") for p in sep.split(clause) if p and p.strip(" ,.;!?")]
            if len(parts) >= 2 and all((_ACTION_VERB_RE.search(p) or parse_everyday_task(p) is not None) for p in parts):
                next_clauses.extend(parts)
            else:
                next_clauses.append(clause)
        clauses = next_clauses
    return [c for c in clauses if len(c) >= 3]


def try_parse_multilingual_chain(
    raw: str,
    *,
    home_dir: Path | str | None = None,
    context: Any = None,
) -> Any | None:
    """Parse standard EN/FR/RU multi-step requests into a validated TaskChainPlan."""
    cleaned = (raw or "").strip()
    if not cleaned or has_unsafe_or_secret_tokens(cleaned) or not is_multistep_request(cleaned):
        return None

    from sios.core.assistant_context import sanitize_context
    from sios.core.task_chain import MAX_CHAIN_STEPS, _parse_single_step

    home = Path(home_dir) if home_dir is not None else Path.home()
    ctx = sanitize_context(context)

    clauses = _split_multilingual_clauses(cleaned)
    if len(clauses) < 2:
        return None

    steps = []
    last_folder: Path | None = Path(ctx.focused_folder) if ctx.focused_folder else None
    for idx, clause in enumerate(clauses[:MAX_CHAIN_STEPS], start=1):
        norm = _normalize_multilingual_clause(clause)
        if norm is None:
            return None
        step, last_folder = _parse_single_step(norm, idx, home=home, ctx=ctx, last_folder=last_folder)
        if step.action == "blocked_path":
            return None
        steps.append(step)
    if len(steps) < 2:
        return None
    return _make_chain_plan(cleaned, steps)


def _normalize_multilingual_clause(clause: str) -> str | None:
    """Normalize a standard EN/FR/RU clause into canonical English for _parse_single_step."""
    c = _strip_clause_lead_in(clause)
    if not c:
        return None

    cf = _try_normalize_create_folder(c)
    if cf is not None:
        return cf

    mv = _try_normalize_move_files(c)
    if mv is not None:
        return mv

    rem = _try_normalize_reminder(c)
    if rem is not None:
        return rem

    if _FOCUS_RE.search(c) or _MUTE_RE.search(c) or _THEME_RE.search(c) or _WIFI_BT_RE.search(c) or _BRIGHTNESS_RE.search(c) or _LOCK_SCREEN_RE.search(c):
        return c

    from sios.core.everyday_tasks import parse_everyday_task

    if parse_everyday_task(c) is not None:
        return c

    return None
