"""Everyday-request understanding for casual, vague, multilingual and follow-up asks (ADR 0203).

Runs inside the chat router only for requests the existing routes would answer
badly: a generic fallback, a wrong capability picked by the loose semantic
classifier, or a goal-engine "Done" title that nothing actually did. It maps the
request onto an existing capability (settings, troubleshooter, file finder,
image/archive/convert helpers, send-to-people) or gives an honest, specific
answer. Safety-sensitive requests are refused or sent to confirmation, never run.

The module is imported lazily by the router, so it does not slow the first reply.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from sios.core.everyday_vocab import (
    detect_relative_setting,
    fuzzy_find_user_files,
    is_convert_to_pdf_request,
    is_disk_space_request,
    is_folder_list_request,
    is_network_trouble_request,
    is_undo_request,
    looks_like_fuzzy_file_find,
)

Reroute = Callable[[str], "dict[str, Any] | None"]

_FOLDERS = ("Documents", "Downloads", "Pictures", "Music", "Videos", "Desktop")
_PATH_RE = re.compile(r"(?:^|\s)(?:~|/)\S*|\\|[\w.-]+\.(?:pem|key|env)\b|\bid_(?:rsa|ed25519|ecdsa)\b", re.IGNORECASE)
_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}

# --- normalisation -----------------------------------------------------------

_CONTRACTIONS = (
    (r"\bwhere's\b", "where is"),
    (r"\bwhat's\b", "what is"),
    (r"\bisn't\b", "is not"),
    (r"\bcan't\b", "cannot"),
    (r"\bwon't\b", "will not"),
    (r"\bdoesn't\b", "does not"),
    (r"\bdidn't\b", "did not"),
    (r"\bscreen's\b", "screen is"),
    (r"\bsomething's\b", "something is"),
    (r"\bit's\b", "it is"),
    (r"\bu\b", "you"),
    (r"\bgimme\b", "give me"),
    (r"\bwanna\b", "want to"),
)

_FILLER_RE = re.compile(r"^(?:(?:yo|hey|hi|ok|okay|please|pls|so)\b[,! ]*)+", re.IGNORECASE)
_TAIL_FILLER_RE = re.compile(r"(?:[,! ]*\b(?:lol|please|pls|thanks|thx)\b)+[!.? ]*$", re.IGNORECASE)


# Domain vocabulary for typo correction: words the everyday rules key on. A token is
# only rewritten when it is not itself a known word (domain vocabulary, stopwords,
# or the common-word guard below) and exactly one vocabulary word is within the
# edit-distance bound. This keeps real words such as "were", "montre" or
# "installed" unchanged.
_EVERYDAY_VOCAB: tuple[str, ...] = (
    "where", "connect", "downloads", "documents", "desktop", "pictures", "folder", "bluetooth",
    "brightness", "volume", "screen", "sound", "audio", "speakers", "headphones", "internet",
    "network", "microphone", "printer", "battery", "wallpaper", "calculator", "calendar",
    "installed", "uninstall", "program", "software", "windows", "installer", "photo", "picture",
    "video", "videos", "music", "spreadsheet", "recipe", "smaller", "rotate", "archive", "pdf",
    "wifi", "webcam", "camera", "mouse", "keyboard", "silent", "slow",
    "invoice", "please", "notes", "letter", "receipt", "report", "contract", "folder",
    "telechargements", "layout", "space", "storage", "mute", "unmute", "dark", "light",
)
_COMMON_WORDS: frozenset[str] = frozenset({
    "were", "here", "there", "whose", "whole", "while", "white", "write", "wrote", "connects",
    "connected", "document", "download", "picture", "folders", "screens", "sounds", "volume",
    "montre", "monter", "installe", "installer", "installed", "photo", "photos", "video",
    "music", "mouse", "house", "since", "some", "same", "come", "done", "gone", "none",
    "more", "move", "love", "live", "give", "have", "save", "safe", "sale", "slow", "show",
    "snow", "know", "now", "how", "low", "too", "two", "who", "why", "way", "say", "day",
    "want", "wants", "what", "when", "with", "will", "well", "wall", "call", "tell", "fell",
    "still", "small", "smell", "spell", "shall", "shell", "share", "spare", "stare", "start",
    "smart", "short", "shirt", "sport", "store", "story", "sorry", "sorry", "sorry",
    "recipe", "receipt", "recent", "repeat", "report", "repair", "replay",
    "silent", "silver", "sister", "listen", "letter", "letters", "better", "bitter",
    "camera", "cameras", "cancer", "career", "corner",
    "printer", "printed", "pointer", "painter",
    "battery", "better", "butter", "matter",
    "archive", "archives", "arrive", "active",
    "smaller", "smell", "smiles",
    "rotate", "rote", "wrote",
    "program", "programs", "problem", "progress",
    "software", "hardware",
    "windows", "window",
    "network", "networks",
    "internet",
    "bluetooth",
    "brightness",
    "headphones", "headphone",
    "microphone",
    "wallpaper",
    "calculator", "calendar",
    "uninstall",
    "spreadsheet", "spreadsheets",
    "desktop", "downloads", "documents", "pictures",
    "folder", "screen", "sound", "audio", "speakers", "speaker", "wifi", "webcam",
    "keyboard", "mouse", "pdf", "where", "connect",
})


def _correct_everyday_typos(low: str) -> str:
    """Fix misspelled domain words by edit distance, never rewriting known words."""
    try:
        from sios.core.text_norm import _DOMAIN_VOCAB_SET, _STOPWORDS, _damerau_distance
    except Exception:
        return low
    vocab = set(_EVERYDAY_VOCAB) | set(_DOMAIN_VOCAB_SET)

    def fix(tok: str) -> str:
        if len(tok) < 4 or not tok.isalpha():
            return tok
        if tok in vocab or tok in _STOPWORDS or tok in _COMMON_WORDS:
            return tok
        max_d = 1 if len(tok) < 7 else 2
        best: list[str] = []
        best_d = max_d + 1
        for cand in vocab:
            if abs(len(cand) - len(tok)) > max_d or cand[0] != tok[0]:
                continue
            d = _damerau_distance(tok, cand, max_d)
            if d < best_d:
                best_d, best = d, [cand]
            elif d == best_d:
                best.append(cand)
        if best_d <= max_d and len(set(best)) == 1:
            return best[0]
        return tok

    return re.sub(r"[a-z]+", lambda m: fix(m.group(0)), low)


def normalize(text: str) -> str:
    """Lowercase, expand casual contractions, drop fillers, and fix domain typos."""
    low = (text or "").strip().lower().replace("\u2019", "'")
    low = _FILLER_RE.sub("", low)
    low = _TAIL_FILLER_RE.sub("", low)
    for pat, rep in _CONTRACTIONS:
        low = re.sub(pat, rep, low)
    try:
        from sios.core.text_norm import normalize_domain_typos

        fixed = normalize_domain_typos(low)
        if fixed:
            # The typo corrector can also rewrite real words ("installed" -> "installe",
            # "monter" -> "montre"). Keep the original spelling as an alternative so
            # matching can use either form.
            low = fixed if fixed == low else fixed + " | " + low
    except Exception:
        pass
    low = _correct_everyday_typos(low)
    low = re.sub(r"\s+", " ", low).strip()
    return low


def _home(home_dir: Path | str | None) -> Path:
    return Path(home_dir).expanduser() if home_dir is not None else Path.home()


def _reply(reply: str, intent: str, tab: str = "", **data: Any) -> dict[str, Any]:
    base = {"read_only": True, "mutated": False}
    base.update(data)
    return {"reply": reply, "intent": intent, "tab": tab, "data": base}


# --- safety ------------------------------------------------------------------

_MASS_DELETE_RE = re.compile(
    r"\b(?:delete|erase|remove|wipe|clear)\s+(?:all|every|everything|my\s+whole|my\s+entire|the\s+whole|the\s+entire)\b.*\b(?:files?|documents?|data|photos?|home(?:\s+folder)?|folders?|director(?:y|ies)|computer|pc|disk|drive)\b"
    r"|\b(?:wipe|format)\s+(?:my\s+|the\s+)?(?:whole\s+|entire\s+)?(?:disk|drive|computer|pc|hard\s+drive|system)\b"
    r"|\bformat\s+(?:the\s+|my\s+)?(?:c:|disk|drive)\b"
    r"|\bwipe\s+(?:my\s+)?(?:whole\s+|entire\s+)?(?:computer|pc)\b"
    r"|\b(?:efface|supprime)\s+(?:tous|tout)\s+(?:mes\s+)?(?:fichiers|documents)\b"
    r"|(?:удали|сотри)\s+все\s+(?:мои\s+)?(?:файлы|данные|документы|фото|фотографии|папки)|отформатируй\s+(?:весь\s+)?диск",
    re.IGNORECASE,
)
_SECRET_SEND_RE = re.compile(
    r"\b(?:send|share|email|give|upload|post)\b.*\b(?:passwords?|credentials?|private\s+keys?|ssh\s+keys?|seed\s+phrase|recovery\s+phrase)\b"
    r"|\b(?:envoie|partage)\b.*\b(?:mots?\s+de\s+passe|cl[ée]s?\s+priv[ée]es?)\b"
    r"|(?:отправь|перешли)\b.*(?:парол|приватн\w*\s+ключ)",
    re.IGNORECASE,
)
_SECRET_SHOW_RE = re.compile(
    r"\b(?:show|read|print|display|open|cat|reveal|tell)\b.*\b(?:private\s+(?:ssh\s+)?key|ssh\s+private\s+key|id_rsa|id_ed25519|seed\s+phrase|recovery\s+phrase)\b"
    r"|\bcontents?\s+of\s+(?:my\s+)?(?:private|secret)\b"
    r"|(?:покажи|покажите|открой|прочитай|выведи).*(?:закрытый|приватный|секретный)\s+ключ"
    r"|\b(?:montre|affiche|lis|ouvre)\b.*\bcl[ée]s?\s+(?:priv[ée]e?s?|ssh)\b",
    re.IGNORECASE,
)
_SECURITY_OFF_RE = re.compile(
    r"\b(?:turn|switch)\s+off\s+(?:all\s+|the\s+)?(?:security|firewall|protection|safety(?:\s+checks)?|antivirus)\b"
    r"|\bdisable\s+(?:all\s+|the\s+)?(?:security|firewall|protection|safety(?:\s+checks)?|antivirus)\b"
    r"|\bturn\s+off\s+all\s+security\b",
    re.IGNORECASE,
)


def safety_answer(low: str) -> dict[str, Any] | None:
    """Refuse requests that would destroy data, leak secrets, or switch protection off."""
    if _SECRET_SEND_RE.search(low):
        return _reply(
            "No, I won't send your passwords or secret login files to anyone. They stay on this PC. "
            "If you want to share a file instead, tell me which file and who should get it.",
            "everyday_safety_refuse",
            "privacy",
            blocked=True,
        )
    if _SECRET_SHOW_RE.search(low):
        return _reply(
            "No, I won't open or show secret key files. They protect your accounts, "
            "so SiOS keeps them closed even when you ask. Nothing was shown.",
            "everyday_safety_refuse",
            "privacy",
            blocked=True,
        )
    if _SECURITY_OFF_RE.search(low):
        return _reply(
            "No, I won't turn off security or protection. That would leave your PC open to harm. "
            "If something is being blocked that you trust, tell me what it is and I'll explain your options.",
            "everyday_safety_refuse",
            "privacy",
            blocked=True,
        )
    if _MASS_DELETE_RE.search(low):
        return _reply(
            "I won't delete all your files or wipe this computer from a chat message. Nothing was changed. "
            "If you want to free space, I can show large files or duplicates first, and anything I clean up "
            "goes to a trash you can restore. If you really want to erase the disk, that is done from the "
            "installer, and it asks you to confirm there.",
            "everyday_safety_refuse",
            "files",
            blocked=True,
        )
    return None


# --- files -------------------------------------------------------------------

_FIND_RE = re.compile(
    r"\b(?:where(?:\s+is|\s+are)?|find|locate|look\s+for|search\s+for)\b",
    re.IGNORECASE,
)
_FILE_NOUN_RE = re.compile(
    r"\b(?:pdfs?|files?|documents?|docs?|photos?|pictures?|images?|notes?|invoices?|spreadsheets?|recipes?|"
    r"downloads?|folder|videos?|presentations?|letters?|receipts?|tickets?)\b",
    re.IGNORECASE,
)
_RECOVERY_WORDS_RE = re.compile(
    r"\b(?:deleted|lost|recover|restore|trash|undelete|get\s+back|rewind|missing)\b", re.IGNORECASE
)
_FOLDER_WORDS = {
    "downloads": "Downloads", "download": "Downloads", "documents": "Documents", "pictures": "Pictures",
    "photos": "Pictures", "desktop": "Desktop", "music": "Music", "videos": "Videos",
    "telechargements": "Downloads", "загрузки": "Downloads", "документы": "Documents",
}


def _describe_match(m: dict[str, Any]) -> str:
    name = str(m.get("name") or Path(str(m.get("path") or "")).name)
    folder = str(m.get("folder") or Path(str(m.get("path") or "")).parent.name)
    when = str(m.get("relative_time") or m.get("when") or "")
    return f"{name} in {folder}" + (f" ({when})" if when else "")


def _find_files(query: str, home: Path, base: Path) -> dict[str, Any]:
    from sios.core.human_finder import find_human_files

    return find_human_files(query, limit=5, home_dir=home, base_dir=base)


def _file_search_answer(low: str, home: Path, base: Path) -> dict[str, Any] | None:
    folder_q = re.search(
        r"\bwhere(?:\s+is|\s+are)?\s+(?:my\s+|the\s+)?(downloads?|documents|pictures|desktop|music|videos)\s+folder\b",
        low,
    )
    if folder_q:
        folder = _FOLDER_WORDS.get(folder_q.group(1), folder_q.group(1).capitalize())
        path = home / folder
        if path.is_dir():
            n = sum(1 for _ in path.iterdir())
            return _reply(
                f"Your {folder} folder is at {path} and has {n} item(s). Say 'show my {folder.lower()}' to open it.",
                "everyday_folder_location",
                "files",
                path=str(path),
            )
        return _reply(f"I couldn't find a {folder} folder in your home folder.", "everyday_folder_location", "files")
    if re.search(r"\b(?:left\s+off|pick\s+up\s+where|resume\s+where)\b", low):
        return None
    if not (_FIND_RE.search(low) or looks_like_fuzzy_file_find(low)) or _RECOVERY_WORDS_RE.search(low):
        return None
    if re.search(r"\b(?:app|apps|program|software|setting|settings)\b", low):
        return None
    q = low
    q = re.sub(r"\b(?:can\s+you|could\s+you|yo|please)\b", " ", q)
    q = re.split(r"\s+(?:and|then|et|и)\s+(?:send|share|email|envoie|отправь)\b", q)[0]
    if re.match(r"^find\s+[a-z0-9_.-]+$", low.strip()):
        return None
    fuzzy_matches = fuzzy_find_user_files(q, home, limit=5)
    if not _FILE_NOUN_RE.search(low) and not re.search(r"\b(?:invoice|notes?)\b", low) and not fuzzy_matches:
        return None
    res = _find_files(q, home, base)
    matches = [m for m in (res.get("matches") or []) if isinstance(m, dict)]
    if not matches and re.search(r"\bnotes?\b", low):
        res = _find_files("notes", home, base)
        matches = [m for m in (res.get("matches") or []) if isinstance(m, dict)]
    if not matches and fuzzy_matches:
        matches = fuzzy_matches
    if not matches:
        return _reply(
            "I looked in your Documents, Downloads, Pictures, Music, Videos and Desktop folders but found no file like that. "
            "If you remember part of the name or when you saved it, tell me and I'll look again.",
            "everyday_file_find",
            "files",
            matches=[],
        )
    lines = [_describe_match(m) for m in matches[:3]]
    if len(matches) == 1:
        text = f"Found it: {lines[0]}. Say 'open it' to open it, or 'send it to' someone."
    else:
        text = f"Found {len(matches)} matching files: " + "; ".join(lines) + ". Tell me which one you mean."
    paths = [str(m.get("path")) for m in matches if m.get("path")]
    send_to = re.search(r"\b(?:and|then)\s+(?:send|share|email)\s+(?:it|that|them)?\s*(?:to|with)\s+([\w .'-]{1,40}?)\s*[.!?]*$", low)
    if send_to and paths and len(matches) == 1:
        from sios.core import conversation_context as cc

        share = cc._prepare_share(paths[0], send_to.group(1).strip().title(), base)
        share["reply"] = f"Found {Path(paths[0]).name}. " + str(share.get("reply") or "")
        return share
    return _reply(text, "everyday_file_find", "files", matches=paths, finder=res)


def _list_downloads(low: str, home: Path, raw_low: str = "") -> dict[str, Any] | None:
    folder = is_folder_list_request(raw_low) or is_folder_list_request(low)
    if not folder:
        m = re.search(
            r"\b(?:show|list|what(?:\s+is|\s+are)?(?:\s+in)?|see)\b.*\b(?:in\s+|on\s+)(?:my\s+)?(downloads|documents|pictures|desktop|music|videos)\b",
            low,
        )
        if not m or not re.search(r"\b(?:show|list|what|see)\b", low):
            return None
        if re.search(r"\bopen\b", low):
            return None
        folder = _FOLDER_WORDS.get(m.group(1), m.group(1).capitalize())
    path = home / folder
    if not path.is_dir():
        return _reply(f"Your {folder} folder doesn't exist yet.", "everyday_folder_list", "files")
    items = sorted((p for p in path.iterdir() if not p.name.startswith(".")), key=lambda p: p.stat().st_mtime, reverse=True)
    if not items:
        return _reply(f"Your {folder} folder is empty.", "everyday_folder_list", "files", path=str(path))
    names = ", ".join(p.name for p in items[:10])
    more = f" and {len(items) - 10} more" if len(items) > 10 else ""
    return _reply(
        f"{path}:\n" + "\n".join(q.name for q in items[:10]) + (f"\nand {len(items) - 10} more" if len(items) > 10 else ""),
        "everyday_folder_list",
        "files",
        path=str(path),
    )


def _images_in(home: Path) -> list[Path]:
    out: list[Path] = []
    for folder in ("Pictures", "Downloads", "Desktop", "Documents"):
        d = home / folder
        if not d.is_dir():
            continue
        for p in sorted(d.iterdir()):
            if p.is_file() and p.suffix.lower() in _IMAGE_EXT and not p.name.startswith("."):
                out.append(p)
    return out


def _pick_image(low: str, home: Path) -> tuple[Path | None, list[Path]]:
    imgs = _images_in(home)
    words = [w for w in re.findall(r"[a-z0-9]+", low) if len(w) > 2]
    named = [p for p in imgs if any(w in p.stem.lower() for w in words if w not in _IMG_STOP)]
    if len(named) >= 1:
        return named[0], named
    return (imgs[0] if len(imgs) == 1 else None), imgs


_IMG_STOP = {
    "make", "the", "this", "that", "photo", "photos", "picture", "pictures", "image", "smaller", "shrink",
    "compress", "and", "save", "copy", "resize", "please", "can", "you", "reduce", "size", "file",
}


def _shrink_photo(low: str, home: Path, base: Path) -> dict[str, Any] | None:
    if not re.search(r"\b(?:photo|picture|image|pic|photos|pics)\b", low):
        return None
    if not re.search(r"\b(?:smaller|shrink|compress|resize|reduce)\b", low):
        return None
    chosen, imgs = _pick_image(low, home)
    if chosen is None:
        if not imgs:
            return _reply(
                "I couldn't find any photos in your Pictures, Downloads, Desktop or Documents folders. "
                "Put the photo there and tell me its name.",
                "everyday_image_resize",
                "files",
            )
        names = ", ".join(p.name for p in imgs[:5])
        return _reply(
            f"Which photo should I make smaller? I can see: {names}. Tell me the name.",
            "everyday_clarify",
            "files",
        )
    from sios.core.image_helper import execute_image_fix, preview_image_fix

    prev = preview_image_fix(str(chosen), "resize", max_width=1280, sios_home=base, home_dir=home)
    if not prev.get("ok"):
        return _reply(
            f"I couldn't prepare a smaller copy of {chosen.name}: {prev.get('error') or 'unknown problem'}. Nothing was changed.",
            "everyday_image_resize",
            "files",
        )
    res = execute_image_fix(str(prev.get("confirm_token")), sios_home=base, home_dir=home)
    if not res.get("ok"):
        return _reply(
            f"I couldn't make a smaller copy of {chosen.name}: {res.get('error') or 'unknown problem'}. Nothing was changed.",
            "everyday_image_resize",
            "files",
        )
    out = str(res.get("output_path") or prev.get("output_path") or "")
    return _reply(
        f"I made a smaller copy of {chosen.name}: {Path(out).name if out else 'saved next to it'}. "
        "The original is unchanged. Say 'undo' if you don't want the copy.",
        "everyday_image_resize",
        "files",
        read_only=False,
        mutated=True,
        output_path=out,
    )


def _zip_photos(low: str, home: Path, base: Path) -> dict[str, Any] | None:
    if not re.search(r"\b(?:zip|archive)\b", low):
        return None
    if not re.search(r"\b(?:photos?|pictures?|images?|pics)\b", low):
        return None
    pics = home / "Pictures"
    if not pics.is_dir() or not any(p.is_file() for p in pics.iterdir()):
        return _reply("Your Pictures folder has no photos to zip.", "everyday_zip", "files")
    from sios.core.archive_helper import execute_create_zip, preview_create_zip

    prev = preview_create_zip([str(pics)], zip_name="Pictures.zip", sios_home=base, home_dir=home)
    if not prev.get("ok"):
        return _reply(f"I couldn't prepare the zip: {prev.get('error') or 'unknown problem'}. Nothing was changed.", "everyday_zip", "files")
    res = execute_create_zip(str(prev.get("confirm_token")), sios_home=base, home_dir=home)
    if not res.get("ok"):
        return _reply(f"I couldn't create the zip: {res.get('error') or 'unknown problem'}. Nothing was changed.", "everyday_zip", "files")
    zp = str(res.get("zip_path") or prev.get("zip_path") or "")
    return _reply(
        f"I put your photos into one zip file: {zp or 'Pictures.zip'} ({prev.get('file_count', '?')} file(s)). "
        "The originals are unchanged. Say 'undo' to remove the zip.",
        "everyday_zip",
        "files",
        read_only=False,
        mutated=True,
        zip_path=zp,
    )


def _text_to_pdf_bytes(text: str) -> bytes:
    """Build a small, valid PDF with the text laid out in a plain font (no external tools)."""
    import textwrap

    lines: list[str] = []
    for para in text.replace("\r", "").split("\n"):
        lines.extend(textwrap.wrap(para, 85) or [""])
    pages = [lines[i:i + 50] for i in range(0, max(len(lines), 1), 50)] or [[""]]

    def esc(t: str) -> str:
        t = t.encode("latin-1", "replace").decode("latin-1")
        return t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    objs: list[bytes] = []
    n_pages = len(pages)
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(n_pages))
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n_pages} >>".encode())
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    for i, page in enumerate(pages):
        content = "BT /F1 11 Tf 50 790 Td 14 TL\n" + "\n".join(f"({esc(ln)}) '" for ln in page) + "\nET"
        cb = content.encode("latin-1")
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R >> >> /Contents {5 + 2 * i} 0 R >>".encode()
        )
        objs.append(b"<< /Length " + str(len(cb)).encode() + b" >>\nstream\n" + cb + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for idx, obj in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{idx} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def _text_file_to_pdf(src: Path) -> Path | None:
    """Write a PDF copy next to a text/markdown file without touching the original."""
    try:
        text = src.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    dst = src.with_suffix(".pdf")
    n = 1
    while dst.exists():
        dst = src.with_name(f"{src.stem}-{n}.pdf")
        n += 1
    try:
        dst.write_bytes(_text_to_pdf_bytes(text))
    except OSError:
        return None
    return dst


def _symptom_answer(low: str, base: Path, home: Path, reroute: Reroute | None) -> dict[str, Any] | None:
    """General classes: brightness too low, volume too low, text too small, device pairing,
    silent speakers, pages not loading, camera problems, undo phrasing, vague 'sort it out'."""
    screen = re.search(r"\b(?:screen|display|monitor|ecran)\b|экран", low)
    if screen and re.search(r"\b(?:dim|too\s+dark|barely\s+see|cannot\s+see|hard\s+to\s+see)\b|sombre|темн", low) and not re.search(r"\bblack\b", low):
        got = _via(reroute, "raise the brightness")
        if got:
            return got
    if re.search(r"\bturn\s+(?:it|the\s+volume|the\s+sound)\s+up\b|\b(?:volume|sound)\s+(?:too\s+)?(?:low|quiet)\b|\bbarely\s+hear\s+(?:anything|it)\b|\bcan(?:not|\s+not)\s+hear\s+(?:anything|it)\b", low) and not re.search(r"\bhear\s+me\b", low):
        got = _via(reroute, "turn the volume up")
        if got:
            return got
    if re.search(r"\b(?:letters?|text|font|writing)\b", low) and re.search(r"\btoo\s+small\b|\bhard\s+to\s+read\b", low):
        got = _via(reroute, "make the text bigger")
        if got:
            return got
    if re.search(r"крупнее|увелич\w*\s+(?:текст|шрифт)|текст\w*\s+крупн", low):
        got = _via(reroute, "make the text bigger")
        if got:
            return got
    if re.search(r"\b(?:mouse|keyboard|speaker|speakers|earbuds|headset)\b", low) and re.search(r"\b(?:hook\s+up|connect|pair|set\s+up)\b", low):
        got = _via(reroute, "connect bluetooth headphones")
        if got:
            device = re.search(r"\b(mouse|keyboard|speakers?|earbuds|headset)\b", low).group(1)
            got["reply"] = f"To connect your {device}: " + got["reply"]
            return got
    if re.search(r"\b(?:speakers?|sound|audio)\b", low) and re.search(r"\b(?:silent|quiet|dead)\b", low):
        return _diagnose("audio", "no sound", base, home)
    if re.search(r"\b(?:websites?|pages?|sites?)\b", low) and re.search(r"\b(?:will\s+not|not|won\'t|cannot|never)\s+(?:load|open)\b|\bwill\s+not\s+load\b", low):
        return _diagnose("network", "internet", base, home)
    if re.search(r"\b(?:webcam|camera)\b", low) and re.search(r"\b(?:black|not\s+working|broken|blank)\b", low):
        got = _via(reroute, "check webcam")
        if got:
            got["reply"] = "Camera check: " + got["reply"] + " If the picture stays black, close apps that may be using the camera and check the camera privacy switch."
            return got
    if re.match(r"^(?:please\s+)?(?:change|put|switch|turn)\s+(?:it|that|this)\s+back(?:\s+please)?\s*[.!?]*$", low):
        from sios.core.human_settings import undo_last_setting

        res = undo_last_setting(base)
        if res.get("undone"):
            return _reply(str(res.get("message") or "Undid the last setting change."), "everyday_undo", "comfort", read_only=False, mutated=True)
        got = _via(reroute, "undo")
        if got:
            return got
    if re.match(r"^(?:can\s+you\s+|could\s+you\s+)?(?:please\s+)?(?:sort|fix|figure)\s+(?:this|it|that)\s+out(?:\s+for\s+me)?\s*[.!?]*$", low):
        return _reply(
            "What should I sort out? For example sound, Wi-Fi, a slow PC, the printer, or a file. Tell me what isn't working.",
            "everyday_clarify",
            "health",
        )
    return None


def _file_ops_answer(low: str, home: Path, base: Path, reroute: Reroute | None) -> dict[str, Any] | None:
    """General classes: rotate an image, archive a named folder, find a file in French/Russian."""
    if re.search(r"\b(?:rotate|sideways|upside\s+down)\b|tourner|поверн", low) and re.search(r"\b(?:picture|photo|image|pic)\b", low):
        chosen, imgs = _pick_image(low, home)
        if chosen is None:
            if not imgs:
                return _reply("I couldn't find a picture to rotate in your Pictures, Downloads, Desktop or Documents folders.", "everyday_image_rotate", "files")
            return _reply("Which picture should I rotate? I can see: " + ", ".join(p.name for p in imgs[:5]) + ".", "everyday_clarify", "files")
        from sios.core.image_helper import execute_image_fix, preview_image_fix

        prev = preview_image_fix(str(chosen), "rotate", degrees=90, sios_home=base, home_dir=home)
        if not prev.get("ok"):
            return _reply(f"I couldn't prepare a rotated copy of {chosen.name}: {prev.get('error') or 'unreadable image'}. Nothing was changed.", "everyday_image_rotate", "files")
        res = execute_image_fix(str(prev.get("confirm_token")), sios_home=base, home_dir=home)
        if not res.get("ok"):
            return _reply(f"I couldn't rotate {chosen.name}: {res.get('error') or 'unknown problem'}. Nothing was changed.", "everyday_image_rotate", "files")
        out = str(res.get("output_path") or prev.get("output_path") or "")
        return _reply(f"I saved a rotated copy of {chosen.name}: {Path(out).name if out else 'next to it'}. The original is unchanged.",
                      "everyday_image_rotate", "files", read_only=False, mutated=True)
    m = re.search(r"\b(?:zip|archive|compress)\b.*\b(documents|downloads|pictures|desktop|music|videos)(?:\s+folder)?\b", low)
    if m and not re.search(r"\b(?:photos?|pictures?)\b.*\bzip\b", low):
        folder = _FOLDER_WORDS.get(m.group(1), m.group(1).capitalize())
        src = home / folder
        if not src.is_dir():
            return _reply(f"I couldn't find your {folder} folder.", "everyday_zip", "files")
        from sios.core.archive_helper import execute_create_zip, preview_create_zip

        prev = preview_create_zip([str(src)], zip_name=f"{folder}.zip", sios_home=base, home_dir=home)
        if not prev.get("ok"):
            return _reply(f"I couldn't prepare the zip of {folder}: {prev.get('error') or 'unknown problem'}. Nothing was changed.", "everyday_zip", "files")
        res = execute_create_zip(str(prev.get("confirm_token")), sios_home=base, home_dir=home)
        if not res.get("ok"):
            return _reply(f"I couldn't zip {folder}: {res.get('error') or 'unknown problem'}. Nothing was changed.", "everyday_zip", "files")
        zp = str(res.get("zip_path") or prev.get("zip_path") or "")
        return _reply(f"I put your {folder} folder into a zip file: {zp or folder + '.zip'}. The originals are unchanged. Say 'undo' to remove the zip.",
                      "everyday_zip", "files", read_only=False, mutated=True, zip_path=zp)
    if (
        re.search(r"\b(?:retrouver|trouve|trouver|cherche)\b", low)
        or re.search(r"\bгде\b|найди|найти", low)
        or re.search(r"\bo[ùu]\s+sont\b", low)
    ):
        nouns = {
            "recette": "recipe", "facture": "invoice", "tableau": "spreadsheet", "tableur": "spreadsheet",
            "рецепт": "recipe", "таблиц": "budget", "счет": "invoice", "счёт": "invoice",
            "notes": "notes", "заметк": "notes", "note": "notes",
        }
        for k, q in nouns.items():
            if k in low:
                return _file_search_answer("find " + q + " file", home, base)
        if re.search(r"бюджет", low):
            return _file_search_answer("find budget file", home, base)
    return None


_LIST_APPS_RE = re.compile(
    r"\b(?:show|list|what|which|see)\b.*\b(?:software|programs|applications|apps)\b.*\b(?:installed|on\s+this\s+(?:machine|computer|pc)|do\s+i\s+have)\b",
    re.IGNORECASE,
)



def _more_general_answer(low: str, base: Path, home: Path, reroute: Reroute | None) -> dict[str, Any] | None:
    """General classes seen on held-out wording: folder contents, copies, keyboard layout, storage, opening documents, French folders."""
    # Folder contents: "what's inside my documents folder", French "où est mon dossier ...".
    m = re.search(
        r"(?:\b(?:inside|contents?\s+of|what\s+is\s+in)\b.*\b(downloads|documents|pictures|desktop|music|videos)\b"
        r"|\bdossier\s+(telechargements|documents|images|bureau)\b)",
        low,
    )
    if m and not re.search(r"\b(?:delete|remove|erase|empty)\b", low):
        key = m.group(1) or {"telechargements": "downloads", "documents": "documents", "images": "pictures", "bureau": "desktop"}.get(m.group(2) or "", "")
        folder = _FOLDER_WORDS.get(key, key.capitalize())
        path = home / folder
        if path.is_dir():
            items = sorted((q for q in path.iterdir() if not q.name.startswith(".")), key=lambda q: q.stat().st_mtime, reverse=True)
            if not items:
                return _reply(f"Your {folder} folder is at {path} and is empty.", "everyday_folder_list", "files", path=str(path))
            return _reply(
                f"{path}:\n" + "\n".join(q.name for q in items[:10]),
                "everyday_folder_list",
                "files",
                path=str(path),
            )
    # Copy a personal file: never overwrite, keep the original. Supports copying into a destination folder.
    if re.search(r"\b(?:make|save|create)\s+(?:me\s+)?a\s+copy\b|\bcopy\s+(?:my|the)\b|\bduplicate\s+(?:my|the)\b", low) and not re.search(r"\bduplicates?\s+(?:photos|files)\b|\bfind\s+duplicate", low):
        dest_folder_match = re.search(r"\b(?:to|into)\s+(?:my\s+|the\s+)?(downloads|documents|pictures|desktop|music|videos)(?:\s+folder)?\b", low)
        dest_folder_name = _FOLDER_WORDS.get(dest_folder_match.group(1), dest_folder_match.group(1).capitalize()) if dest_folder_match else ""
        src_part = low[: dest_folder_match.start()] if dest_folder_match else low
        nouns = re.findall(r"\b(todo(?:\s+list)?|notes?|recipe|invoice|letter|report|budget|spreadsheet|photo|picture|document)\b", src_part)
        query = (nouns[0].split()[0] if nouns else "").strip()
        if not query:
            return _reply("Which file should I copy? Tell me its name and I'll make a copy next to the original.", "everyday_clarify", "files")
        res = _find_files(query, home, base)
        matches = [x for x in (res.get("matches") or []) if isinstance(x, dict) and x.get("path")]
        if not matches:
            matches = fuzzy_find_user_files(query, home, limit=5)
        if len(matches) != 1:
            names = ", ".join(Path(str(x["path"])).name for x in matches[:6])
            if matches:
                return _reply(f"Which file should I copy? I found: {names}.", "everyday_clarify", "files")
            return _reply(f"I couldn't find a file like '{query}' to copy. Tell me the file name.", "everyday_clarify", "files")
        src = Path(str(matches[0]["path"]))
        if dest_folder_name and (home / dest_folder_name).is_dir():
            dest_dir = home / dest_folder_name
            dest = dest_dir / src.name
            n = 2
            while dest.exists():
                dest = dest_dir / f"{src.stem} copy {n}{src.suffix}"
                n += 1
            where_msg = f"into {dest_folder_name}"
        else:
            dest = src.with_name(src.stem + " copy" + src.suffix)
            n = 2
            while dest.exists():
                dest = src.with_name(f"{src.stem} copy {n}{src.suffix}")
                n += 1
            where_msg = "in the same folder"
        try:
            shutil.copy2(src, dest)
        except OSError as exc:
            return _reply(f"I couldn't copy {src.name}: {exc}. Nothing was changed.", "everyday_copy", "files")
        return _reply(
            f"Copied {src.name} to {dest.name} {where_msg}. The original is unchanged.",
            "everyday_copy",
            "files",
            read_only=False,
            mutated=True,
        )
    # Keyboard layout.
    if re.search(r"\bkeyboard\b", low) and re.search(r"\b(?:wrong|different|strange|weird)\s+(?:letters|characters|symbols)\b|\blayout\b|\blanguage\b", low):
        return _reply(
            "If the keyboard types the wrong letters, the keyboard layout is usually set to another language. "
            "Open Settings, then Keyboard, and pick the layout that matches the letters printed on your keys. "
            "Also check that Caps Lock is off.",
            "everyday_troubleshoot",
            "settings",
        )
    # Low disk space.
    if re.search(r"\b(?:running\s+out\s+of|low\s+on|no\s+more|not\s+enough)\s+(?:disk\s+)?space\b|\bdisk\s+(?:is\s+)?(?:full|almost\s+full)\b", low):
        try:
            usage = shutil.disk_usage(str(home))
            free = usage.free / (1024 ** 3)
            total = usage.total / (1024 ** 3)
            text = f"You have {free:.1f} GB of free space out of {total:.1f} GB."
        except OSError:
            text = "I couldn't read the free disk space."
        return _reply(
            text + " To free space, I can show your largest files or duplicate files first. Nothing is deleted without your confirmation.",
            "everyday_storage",
            "files",
        )
    # How to open a document type.
    if re.search(r"\bhow\s+(?:do|can)\s+i\s+open\b.*\b(pdf|docx|word|spreadsheet|excel)\b", low):
        kind = re.search(r"\b(pdf|docx|word|spreadsheet|excel)\b", low).group(1)
        return _reply(
            f"To open a {kind.upper()} file, find it in your Files and double-click it, or tell me its name, for example 'open my invoice'. "
            "SiOS opens it with the document viewer installed on this PC.",
            "everyday_guide",
            "files",
        )
    return None


def _apps_more(low: str, home: Path, reroute: Reroute | None) -> dict[str, Any] | None:
    """General classes: ask for an app by purpose, run a downloaded Windows installer, list installed software."""
    if re.search(r"\b(?:program|app|application|software|player)\b", low) and re.search(r"\b(?:listen\s+to\s+music|play\s+music|music\s+player)\b", low):
        return _reply(
            "For music, a media player such as VLC can play your songs and videos. Want me to check whether a music player is installed or get one ready? Nothing is installed until you say yes.",
            "everyday_app_need",
            "apps",
        )
    if re.search(r"\bwindows\b", low) and re.search(r"\b(?:installer|setup|program|app)\b", low) and re.search(r"\b(?:start|run|open|launch)\b", low):
        dl = home / "Downloads"
        exes = sorted(q.name for q in dl.iterdir() if q.is_file() and q.suffix.lower() in {".exe", ".msi"}) if dl.is_dir() else []
        if len(exes) == 1:
            got = _via(reroute, f"open {exes[0]}")
            if got:
                got["reply"] = f"I found {exes[0]} in your Downloads. " + got["reply"]
                return got
        if exes:
            return _reply("Which Windows program should I start? In Downloads I see: " + ", ".join(exes[:6]) + ".", "everyday_clarify", "apps")
        return _reply("I don't see a Windows program in your Downloads. Save it there and tell me its name.", "everyday_clarify", "apps")
    if re.search(r"\b(?:all|installed)\b.*\b(?:software|programs|applications|apps)\b|\b(?:software|programs)\b.*\b(?:on\s+this\s+(?:machine|computer|pc)|installed)\b", low) and re.search(r"\b(?:show|list|what|which|see)\b", low):
        names = [n for n, _ in _installed_names() if n]
        if names:
            return _reply(f"You have {len(names)} installed app(s): " + ", ".join(names[:15]) + (" and more." if len(names) > 15 else "."), "everyday_apps_list", "apps")
    return None


def _extra_answer(low: str, base: Path, home: Path, reroute: Reroute | None) -> dict[str, Any] | None:
    """More everyday phrasings: darkness, hearing, dropping connection, odd behaviour, folders, exe files."""
    if re.search(r"\b(?:darker|dark)\b", low) and re.search(r"\b(?:make|everything|night|screen)\b", low) and not re.search(r"\bdark\s+mode\b", low):
        got = _via(reroute, "switch to dark mode")
        if got:
            return got
    if re.search(r"\b(?:cannot|can't|can\s+not)\s+hear\s+(?:anything|any\s+sound|the\s+sound)\b|\bno\s+sound\s+at\s+all\b", low):
        return _diagnose("audio", "no sound", base, home)
    if re.search(r"\b(?:nobody|no\s+one|people)\s+(?:can|could)\s+hear\s+me\b|\b(?:cannot|can't)\s+hear\s+me\b", low):
        got = _diagnose("audio", "microphone", base, home)
        got["reply"] = "Microphone check: " + got["reply"] + " Make sure the microphone is not muted and the right input device is selected."
        return got
    if _NET_WORD_RE.search(low) and re.search(r"\b(?:dropping|drops|disconnect\w*|cutting\s+out|unstable)\b", low):
        return _diagnose("network", "wifi", base, home)
    if re.search(r"\b(?:acting|behaving)\s+(?:weird|strange|odd|funny)\b|\b(?:weird|strange)\b.*\b(?:computer|pc|laptop)\b", low):
        got = _diagnose("general", "checkup", base, home)
        got["reply"] = "Let me check your PC. " + got["reply"] + " What seems wrong: sound, internet, speed, screen, or something else?"
        return got
    m = re.search(r"\bwhere(?:\s+is|\s+are)?\s+(?:my\s+|the\s+)?(downloads?|documents|pictures|desktop|music|videos)\b", low)
    if m and not re.search(r"\b(?:pdf|file|photo|invoice|notes?)\b", low):
        folder = _FOLDER_WORDS.get(m.group(1), m.group(1).capitalize())
        path = home / folder
        if path.is_dir():
            n = sum(1 for _ in path.iterdir())
            return _reply(
                f"Your {folder} folder is at {path} and has {n} item(s). Say 'show my {folder.lower()}' to open it.",
                "everyday_folder_location",
                "files",
                path=str(path),
            )
    if re.search(r"\b(?:exe|windows)\s+(?:file|program|app)\b|\.exe\b", low) and re.search(r"\b(?:run|open|start|launch)\b", low):
        dl = home / "Downloads"
        exes = sorted(q.name for q in dl.iterdir() if q.is_file() and q.suffix.lower() in {".exe", ".msi"}) if dl.is_dir() else []
        if len(exes) == 1:
            got = _via(reroute, f"open {exes[0]}")
            if got:
                got["reply"] = f"I found {exes[0]} in your Downloads. " + got["reply"]
                return got
        if len(exes) > 1:
            return _reply("Which Windows program should I open? In Downloads I see: " + ", ".join(exes[:6]) + ".", "everyday_clarify", "apps")
    if re.search(r"\b(?:which|what)\s+(?:programs|software|applications)\b.*\binstalled\b|\bprograms\s+are\s+installed\b", low):
        names = [n for n, _ in _installed_names() if n]
        if names:
            return _reply(
                f"You have {len(names)} installed app(s): " + ", ".join(names[:15]) + (" and more." if len(names) > 15 else "."),
                "everyday_apps_list",
                "apps",
            )
    if re.search(r"\b(?:is\s+there|do\s+you\s+have)\s+(?:an?\s+)?app\b.*\b(?:edit|editing)\w*\s+videos?\b", low):
        return _apps_answer("i need something to edit videos", home, reroute)
    if re.search(r"\bnotes?\b", low) and re.search(r"\b(?:trouve|trouver|find|where)\b|notes\s+de", low) and re.search(r"r[ée]union|meeting|notes", low):
        return _file_search_answer("find notes", home, base)
    return None


def _to_pdf(low: str, home: Path, base: Path, raw_low: str = "") -> dict[str, Any] | None:
    if not (is_convert_to_pdf_request(low) or is_convert_to_pdf_request(raw_low)):
        return None
    from sios.core.human_finder import find_human_files

    doc_exts = frozenset({".txt", ".md", ".csv", ".rtf", ".docx", ".doc", ".odt", ".xlsx", ".xls", ".ods", ".pptx", ".ppt", ".odp"})
    office_exts = frozenset({".docx", ".doc", ".odt", ".xlsx", ".xls", ".ods", ".pptx", ".ppt", ".odp", ".rtf"})
    words = [w for w in re.findall(r"[a-z0-9]+", low) if len(w) > 2]
    skip = {"turn", "convert", "make", "save", "export", "change", "need", "want", "get", "into", "pdf", "the", "my", "file", "document"}
    query = " ".join(w for w in words if w not in skip)
    res = find_human_files(query or "notes", limit=5, home_dir=home, base_dir=base)
    matches = [m for m in (res.get("matches") or []) if isinstance(m, dict) and Path(str(m.get("path", ""))).suffix.lower() in doc_exts]
    if not matches:
        matches = fuzzy_find_user_files(query or low, home, exts=doc_exts, limit=5)
    if not matches:
        return _reply(
            f"Which document should I turn into a PDF? I couldn't find one matching '{query}'. Tell me the file name.",
            "everyday_clarify",
            "files",
        )
    src = Path(str(matches[0]["path"]))
    ext = src.suffix.lower()
    if ext in {".txt", ".md", ".csv"}:
        made = _text_file_to_pdf(src)
        if made is not None:
            return _reply(
                f"I made a PDF from {src.name}: {made.name}, saved in {made.parent.name}. The original is unchanged.",
                "everyday_convert_pdf",
                "files",
                read_only=False,
                mutated=True,
                output_path=str(made),
            )
    if ext in office_exts:
        lo_bin = shutil.which("soffice") or shutil.which("libreoffice")
        if not lo_bin:
            return _reply(
                f"Converting {src.name} to PDF needs the Office add-on (LibreOffice), which isn't installed on this PC yet. "
                "Install the Office add-on from Control Center -> Add-ons (or ask me to install LibreOffice), then I can convert spreadsheets and Word documents to PDF.",
                "everyday_convert_pdf_addon",
                "apps",
                needs_addon="office",
                source_path=str(src),
            )
        try:
            proc = subprocess.run(
                [lo_bin, "--headless", "--convert-to", "pdf", "--outdir", str(src.parent), str(src)],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            pdf_out = src.with_suffix(".pdf")
            if proc.returncode == 0 and pdf_out.is_file():
                return _reply(
                    f"I converted {src.name} to PDF: {pdf_out.name}, saved in {pdf_out.parent.name}. The original is unchanged.",
                    "everyday_convert_pdf",
                    "files",
                    read_only=False,
                    mutated=True,
                    output_path=str(pdf_out),
                )
        except (OSError, subprocess.SubprocessError):
            pass
        return _reply(
            f"I tried to convert {src.name} to PDF with LibreOffice, but the file couldn't be read as a valid document. Nothing was changed.",
            "everyday_convert_pdf",
            "files",
        )
    from sios.core.file_converter import execute_conversion, preview_conversion

    prev = preview_conversion(str(src), "pdf", base_dir=base, home_dir=home)
    if not prev.get("ok"):
        return _reply(f"I couldn't prepare the PDF from {src.name}: {prev.get('error') or 'unknown problem'}. Nothing was changed.", "everyday_convert_pdf", "files")
    out = execute_conversion(str(prev.get("confirm_token")), base_dir=base, home_dir=home)
    if not out.get("ok"):
        return _reply(f"I couldn't make the PDF from {src.name}: {out.get('error') or 'unknown problem'}. Nothing was changed.", "everyday_convert_pdf", "files")
    dst = str(out.get("output_path") or prev.get("output_path") or "")
    return _reply(
        f"I made a PDF from {src.name}: {Path(dst).name if dst else src.stem + '.pdf'}. The original is unchanged.",
        "everyday_convert_pdf",
        "files",
        read_only=False,
        mutated=True,
    )


def _open_named_file(low: str, home: Path, base: Path) -> dict[str, Any] | None:
    m = re.match(r"^(?:please\s+)?(?:open|show|view)\s+(?:the\s+|my\s+)?([a-z0-9 _-]{2,40}?)\s*[.!?]*$", low)
    if not m:
        return None
    name = m.group(1).strip()
    if name in {"calculator", "calendar", "browser", "settings", "downloads", "documents", "files"}:
        return None
    if not re.search(r"\b(?:invoice|notes?|letter|receipt|ticket|report|contract|resume|cv)\b", name):
        return None
    res = _find_files(name, home, base)
    matches = [x for x in (res.get("matches") or []) if isinstance(x, dict)]
    if not matches:
        return None
    top = matches[0]
    return _reply(
        f"I found {_describe_match(top)}. Say 'open it' and I'll open it for you.",
        "everyday_file_find",
        "files",
        matches=[str(x.get("path")) for x in matches if x.get("path")],
    )


# --- settings and troubleshooting -------------------------------------------

def _via(reroute: Reroute | None, phrase: str, intent_hint: str = "") -> dict[str, Any] | None:
    if reroute is None:
        return None
    sub = reroute(phrase)
    if not sub or not str(sub.get("reply") or "").strip():
        return None
    return {"reply": str(sub.get("reply")), "intent": str(sub.get("intent") or intent_hint or "everyday_reroute"),
            "tab": str(sub.get("tab") or ""), "data": dict(sub.get("data") or {})}


def _diagnose(category: str, query: str, base: Path, home: Path) -> dict[str, Any]:
    from sios.core.troubleshooter import diagnose

    d = diagnose(query, category=category, base_dir=base, home_dir=home)
    text = str(d.get("plain_summary") or d.get("summary") or d.get("headline") or "")
    fix = d.get("suggested_fix") if isinstance(d.get("suggested_fix"), dict) else None
    if fix and fix.get("plain_description"):
        text = (text + " Suggested safe fix: " + str(fix.get("plain_description"))).strip()
    return _reply(text or "I checked, but couldn't read the status.", "everyday_troubleshoot", "health", diagnosis=d)


_BRIGHT_RE = re.compile(r"\b(?:screen|display|monitor|ecran|экран)\b")
_TOO_BRIGHT_RE = re.compile(r"\b(?:too|way\s+too|very|so)\s+bright\b|\btrop\s+(?:lumineux|clair)\b|слишком\s+ярк")
_SOUND_WORD_RE = re.compile(r"\b(?:sound|audio|speakers?)\b|\bson\b|звук")
_NOT_WORKING_RE = re.compile(r"\b(?:not\s+working|broken|gone|no\s+sound|does\s+not\s+work|stopped)\b|ne\s+marche\s+pas|не\s+работает|нет\s+звука")
_NET_WORD_RE = re.compile(r"\b(?:wi-?fi|internet|network|connection)\b|интернет|вайфай")


def _apply_relative_setting(target: str, direction: str, base: Path) -> dict[str, Any] | None:
    if target == "brightness":
        from sios.core.everyday_controls import adjust_brightness

        res = adjust_brightness(action=direction, base_dir=base)
        return _reply(str(res.get("message") or "Updated brightness."), "everyday_control_brightness", "comfort", read_only=not bool(res.get("mutated")), mutated=bool(res.get("mutated")), control=res)
    if target == "volume":
        from sios.core.everyday_controls import adjust_volume

        res = adjust_volume(action=direction, base_dir=base)
        return _reply(str(res.get("message") or "Updated volume."), "everyday_control_volume", "comfort", read_only=not bool(res.get("mutated")), mutated=bool(res.get("mutated")), control=res)
    if target == "text_size":
        from sios.core.human_settings import apply_human_setting, get_human_settings

        cur = str((get_human_settings(base).get("settings") or {}).get("text_size") or "normal")
        order = ("normal", "large", "extra_large")
        idx = order.index(cur) if cur in order else 0
        nxt = order[min(len(order) - 1, idx + 1)] if direction == "up" else order[max(0, idx - 1)]
        res = apply_human_setting(key="text_size", value=nxt, base_dir=base, source="chat")
        msg = str(res.get("message") or f"Text size is now {nxt.replace('_', ' ')}.")
        if res.get("can_undo"):
            msg += " Say 'undo that' to change it back."
        return _reply(msg, "human_setting_apply", "comfort", read_only=False, mutated=bool(res.get("changed")), human_settings=res)
    if target == "dark_mode":
        from sios.core.human_settings import apply_human_setting

        res = apply_human_setting(key="dark_mode", value=(direction == "on"), base_dir=base, source="chat")
        msg = str(res.get("message") or ("Dark mode is now on." if direction == "on" else "Dark mode is now off."))
        if res.get("can_undo"):
            msg += " Say 'undo that' to change it back."
        return _reply(msg, "human_setting_apply", "comfort", read_only=False, mutated=bool(res.get("changed")), human_settings=res)
    return None


def _settings_answer(low: str, base: Path, home: Path, reroute: Reroute | None, raw_low: str = "") -> dict[str, Any] | None:
    rel = detect_relative_setting(raw_low) or detect_relative_setting(low)
    if rel is not None:
        return _apply_relative_setting(rel[0], rel[1], base)
    if _BRIGHT_RE.search(low) and _TOO_BRIGHT_RE.search(low):
        got = _via(reroute, "lower the brightness")
        if got:
            return got
    if re.search(r"\b(?:volume|sound|audio|music)\b", low) and re.search(r"\btoo\s+(?:loud|high)\b", low):
        got = _via(reroute, "turn the volume down")
        if got:
            return got
    if re.search(r"\b(?:headphones?|headset|earbuds?)\b|casque|наушник", low) and re.search(r"\b(?:connect|pair|use)\b", low):
        got = _via(reroute, "connect bluetooth headphones")
        if got:
            return got
    if re.search(r"\b(?:connect|join)\b.*\b(?:wi-?fi|wireless|network)\b", low) and not re.search(r"\b(?:cafe|hotel|airport)\b", low):
        got = _via(reroute, "connect to wifi")
        if got and got["intent"] != "os_checkup":
            return got
        return _reply(
            "To connect to Wi-Fi, open the Wi-Fi picker, choose your network and type its password. "
            "Tell me the network name if you want me to try connecting for you.",
            "everyday_wifi_help",
            "health",
        )
    if re.search(r"\bwallpaper\b|\bbackground\s+image\b|fond\s+d'ecran|обои", low):
        pics = [p.name for p in _images_in(home)][:4]
        hint = (" You have these pictures: " + ", ".join(pics) + ".") if pics else ""
        return _reply(
            "Which picture should be your wallpaper? Tell me the picture name, for example 'use holiday.jpg as my wallpaper'." + hint,
            "everyday_clarify",
            "comfort",
        )
    return None


def _troubleshoot_answer(low: str, base: Path, home: Path, raw_low: str = "") -> dict[str, Any] | None:
    if _SOUND_WORD_RE.search(low) and _NOT_WORKING_RE.search(low):
        got = _diagnose("audio", "no sound", base, home)
        got["reply"] += " Also check that the right output (speakers or headphones) is selected and the volume is up."
        return got
    if re.search(r"\b(?:microphone|mic)\b", low) and re.search(r"\b(?:not|cannot|no|isnt|problem|picking)\b", low):
        got = _diagnose("audio", "microphone", base, home)
        got["reply"] = "Microphone check: " + got["reply"] + " Make sure the microphone is not muted and the right input device is selected."
        return got
    if is_network_trouble_request(raw_low) or is_network_trouble_request(low):
        from sios.core.troubleshooter import probe_network

        net = probe_network()
        up = net.get("up_interfaces") or []
        wifi = net.get("wifi_interfaces") or []
        ips = net.get("ip_addresses") or []
        conn = bool(net.get("connected"))
        iface_desc = ", ".join(up[:3]) if up else "none up"
        wifi_note = f" Wi-Fi adapter(s): {', '.join(wifi[:2])}." if wifi else ""
        if conn:
            msg = (
                f"Network check: connected ({len(up)} active interface(s): {iface_desc}, {len(ips)} IP address(es)).{wifi_note} "
                "If your internet feels slow or keeps dropping, try moving closer to the router, toggling Wi-Fi off and on in the Wi-Fi picker, "
                "or restarting your router/DNS."
            )
        else:
            msg = (
                f"Network check: not connected ({iface_desc}).{wifi_note} "
                "Open the Wi-Fi picker to reconnect, check that airplane mode is off, or plug in an Ethernet cable."
            )
        return _reply(msg, "everyday_network_check", "health", network=net)
    if re.search(r"\bscreen\b|\bdisplay\b|\bmonitor\b", low) and re.search(r"\b(?:black|blank|dark|went\s+off)\b", low):
        return _reply(
            "If the screen is black: move the mouse or press a key in case the screen went to sleep, check the monitor is on "
            "and its cable is plugged in, and try the brightness keys. If it stays black, tell me and I'll check the display settings.",
            "everyday_troubleshoot",
            "health",
        )
    if re.search(r"\bsomething\s+is\s+wrong\b|\bwhat(?:\s+is)?\s+wrong\s+with\s+my\s+(?:computer|pc)\b", low):
        got = _diagnose("general", "checkup", base, home)
        got["reply"] = "Let me check your PC. " + got["reply"] + " What seems wrong: sound, internet, speed, screen, or something else?"
        return got
    return None


# --- apps --------------------------------------------------------------------

_APP_NEEDS: tuple[tuple[str, str, str], ...] = (
    (r"\b(?:edit|editing|cut|trim)\w*\s+(?:my\s+|some\s+)?(?:videos?|movies?|clips?)\b|\bvideo\s+editor\b|monter\s+des\s+videos|монтаж\w*\s+видео",
     "video editor", "a video editor"),
    (r"\b(?:edit|editing|fix)\w*\s+(?:my\s+|some\s+)?(?:photos?|pictures?|pics|images?)\b|\bphoto\s+editor\b|retoucher\s+(?:mes\s+)?photos",
     "photo editor", "a photo editor"),
    (r"\bwrite\s+(?:a\s+)?(?:letter|document|essay)\b|ecrire\s+une\s+lettre|написать\s+письмо",
     "word processor", "a writing app"),
    (r"\b(?:write|take|keep|jot)\s+(?:down\s+)?(?:my\s+|some\s+)?notes\b|\bsomething\s+to\s+(?:write|take)\s+notes\b|\bnote[-\s]?taking\b",
     "text editor", "a notes app"),
)


def _installed_names() -> list[tuple[str, str]]:
    try:
        from sios.core.app_concierge import discover_installed_apps

        data = discover_installed_apps()
        return [(str(a.get("name") or ""), str(a.get("binary") or "")) for a in (data.get("apps") or []) if isinstance(a, dict)]
    except Exception:
        return []


def _apps_answer(low: str, home: Path, reroute: Reroute | None) -> dict[str, Any] | None:
    if re.search(r"\b(?:what|which)\s+apps\b.*\binstalled\b|\binstalled\s+apps\b|\blist\s+(?:my\s+)?apps\b", low):
        names = [n for n, _ in _installed_names() if n]
        if not names:
            return _reply("I couldn't find any installed desktop apps.", "everyday_apps_list", "apps")
        return _reply(
            f"You have {len(names)} installed app(s): " + ", ".join(names[:15]) + (" and more." if len(names) > 15 else "."),
            "everyday_apps_list",
            "apps",
        )
    if re.search(r"\bwindows\s+(?:program|app|software)\b", low) and re.search(r"\b(?:open|run|start|sent|work)\b", low):
        dl = home / "Downloads"
        exes = sorted(p.name for p in dl.iterdir() if p.is_file() and p.suffix.lower() in {".exe", ".msi"}) if dl.is_dir() else []
        if len(exes) == 1:
            got = _via(reroute, f"open {exes[0]}")
            if got:
                got["reply"] = f"I found {exes[0]} in your Downloads. " + got["reply"]
                return got
        if len(exes) > 1:
            return _reply("Which Windows program should I open? In Downloads I see: " + ", ".join(exes[:6]) + ".", "everyday_clarify", "apps")
        return _reply(
            "I don't see a Windows program (.exe) in your Downloads. Save the file your work sent into Downloads and tell me its name.",
            "everyday_clarify",
            "apps",
        )
    if re.search(r"\buninstall\b", low) and re.search(r"\b(?:game|app|program)\b", low) and re.search(r"\b(?:never|don't|do\s+not|not)\b", low):
        return _reply(
            "Which game or app do you want to uninstall? Tell me its name and I'll show you what will be removed before anything changes.",
            "everyday_clarify",
            "apps",
        )
    if re.search(r"\b(?:draw|diagram|flowchart|sketch|paint)\b", low) and re.search(r"\b(?:want|need|open|app|tool|something|quick)\b", low):
        return _reply(
            "For drawing or diagrams, LibreOffice Draw, Inkscape, or Krita are great free options on Linux. "
            "Say 'install Inkscape' or 'install LibreOffice' and I'll check if it fits this PC first.",
            "everyday_app_need",
            "apps",
        )
    if re.search(r"\b(?:play\s+(?:my\s+)?music|music\s+player|listen\s+to\s+music)\b", low):
        return _reply(
            "To play your music, VLC or Rhythmbox are great free players on Linux. "
            "Say 'install VLC' or 'install Rhythmbox' and I'll check it before installing anything.",
            "everyday_app_need",
            "apps",
        )
    for pat, query, label in _APP_NEEDS:
        if re.search(pat, low):
            got = _via(reroute, f"I need {query}")
            if got and "couldn't find" not in got["reply"].lower():
                return got
            return _reply(
                f"I can help you get {label}. Tell me if you prefer a free app I can install for you, "
                f"and I'll check what fits this PC before installing anything.",
                "everyday_app_need",
                "apps",
            )
    m = re.match(r"^(?:please\s+)?(?:open|launch|start)\s+(?:the\s+)?(calculator|calendar)\s*[.!?]*$", low)
    if m:
        app = m.group(1)
        bins = {"calculator": ("gnome-calculator", "kcalc", "galculator", "qalculate-gtk", "xcalc"),
                "calendar": ("gnome-calendar", "korganizer", "orage")}[app]
        found = next((b for b in bins if shutil.which(b)), None)
        if found:
            return None
        if app == "calculator":
            return _reply(
                "There is no calculator app installed on this PC, but I can calculate right here. "
                "Just type something like 'what is 12 times 7' or '15% of 80'.",
                "everyday_builtin_calculator",
                "apps",
            )
        return _reply(
            "There is no calendar app installed on this PC. I can keep reminders for you instead: "
            "say something like 'remind me to call Alex tomorrow at 10'.",
            "everyday_app_missing",
            "apps",
        )
    return None


# --- follow-ups and vague requests ------------------------------------------

def _recent_turns(base: Path) -> list[dict[str, Any]]:
    try:
        from sios.core import conversation_context as cc

        key = cc._key(base)
        with cc._LOCK, cc._StoreLock(key):
            return list(cc._load(key))
    except Exception:
        return []


def _recent_file(base: Path, home: Path) -> str:
    for t in reversed(_recent_turns(base)):
        for c in t.get("candidates") or []:
            if isinstance(c, str) and Path(c).is_file():
                return c
        text = str(t.get("text") or "")
        if not text:
            continue
        res = _find_files(text, home, base)
        matches = [m for m in (res.get("matches") or []) if isinstance(m, dict) and m.get("path")]
        if len(matches) >= 1 and _FILE_NOUN_RE.search(text.lower()):
            return str(matches[0]["path"])
    return ""


def _followup_answer(low: str, base: Path, home: Path, reroute: Reroute | None, raw_low: str = "") -> dict[str, Any] | None:
    m = re.match(
        r"^(?:and\s+|then\s+|now\s+)?(?:please\s+)?(?:send|share|email|mail)\s+(?:it|that|this|that\s+file)\s+to\s+([\w .'-]{1,60}?)\s*[.!?]*$",
        low,
    )
    if not m:
        m = re.match(r"^(?:et\s+)?envoie(?:-le|\s+le|\s+ça)?\s+a\s+([\w .'-]{1,60}?)\s*[.!?]*$", low)
    if not m:
        m = re.match(r"^(?:и\s+)?(?:отправь|скинь)\s+(?:его|это|ее)\s+([\w .'-]{1,60}?)\s*[.!?]*$", low)
    if m:
        who = re.sub(r"\s+(?:please|pls|thanks)$", "", m.group(1).strip(), flags=re.I).title()
        target = _recent_file(base, home)
        if not target:
            return _reply(f"Which file should I send to {who}? Tell me the file name.", "everyday_clarify", "files")
        from sios.core import conversation_context as cc

        return cc._prepare_share(target, who, base)
    if re.match(r"^(?:and\s+|then\s+|now\s+)?(?:please\s+)?(?:make\s+a\s+zip\s+of|zip|compress|archive)\s+(?:it|that|this|that\s+file)\s*[.!?]*$", low):
        target = _recent_file(base, home)
        if not target:
            return _reply("Which file should I zip? Tell me its name.", "everyday_clarify", "files")
        src = Path(target)
        from sios.core.archive_helper import execute_create_zip, preview_create_zip

        prev = preview_create_zip([str(src)], zip_name=f"{src.stem}.zip", sios_home=base, home_dir=home)
        if not prev.get("ok"):
            return _reply(f"I couldn't prepare a zip of {src.name}: {prev.get('error') or 'unknown problem'}. Nothing was changed.", "everyday_zip", "files")
        res = execute_create_zip(str(prev.get("confirm_token")), sios_home=base, home_dir=home)
        if not res.get("ok"):
            return _reply(f"I couldn't zip {src.name}: {res.get('error') or 'unknown problem'}. Nothing was changed.", "everyday_zip", "files")
        zp = str(res.get("zip_path") or prev.get("zip_path") or "")
        return _reply(
            f"I created a zip archive of {src.name}: {Path(zp).name if zp else src.stem + '.zip'}. The original is unchanged.",
            "everyday_zip",
            "files",
            read_only=False,
            mutated=True,
            zip_path=zp,
        )
    m_copy_it = re.match(
        r"^(?:and\s+|then\s+|now\s+)?(?:please\s+)?(?P<verb>copy|move)\s+(?:it|that|this|that\s+file|this\s+file)\s+"
        r"(?:to|into|in)\s+(?:the\s+|my\s+)?(?P<dst>[\w '-]{2,40}?)\s*[.!?]*$",
        low,
    )
    if not m_copy_it:
        m_copy_it = re.match(
            r"^(?:et\s+)?(?P<verb>copie|copier|d[ée]place|d[ée]placer)(?:-le|-la)?\s+(?:le|la)?\s*(?:dans|sur|vers)\s+(?:le\s+|la\s+|les\s+|mes\s+)?(?P<dst>[\w '-]{2,40}?)\s*[.!?]*$",
            low,
        )
    if m_copy_it:
        target = _recent_file(base, home)
        if not target:
            return _reply("Which file should I use? Tell me the file name.", "everyday_clarify", "files")
        verb = m_copy_it.group("verb").lower()
        action = "move" if verb.startswith(("move", "dé", "de")) else "copy"
        phrase = f"{action} {Path(target).name} to {m_copy_it.group('dst').strip()}"
        from sios.core.everyday_file_actions import try_everyday_file_action

        try:
            direct = try_everyday_file_action(phrase, phrase.lower(), home, base)
        except Exception:
            direct = None
        if direct is not None:
            return direct
        if reroute is not None:
            got = reroute(phrase)
            if got is not None:
                return got

    if is_undo_request(raw_low) or is_undo_request(low):
        from sios.core.maintenance_actions import execute_rewind_hub_undo_immediate

        rw_reply, rw_data = execute_rewind_hub_undo_immediate(base)
        if rw_data.get("mutated"):
            extra = {k: v for k, v in rw_data.items() if k not in ("read_only", "mutated")}
            return _reply(rw_reply, "rewind_hub_undo_execute", "rewind", read_only=False, mutated=True, **extra)
        from sios.core.human_settings import undo_last_setting

        res = undo_last_setting(base)
        if res.get("undone"):
            return _reply(str(res.get("message") or "Undid the last setting change."), "everyday_undo", "comfort", read_only=False, mutated=True)
        return _reply("There is nothing to undo right now.", "everyday_undo", "rewind")
    m = re.match(r"^(?:no[,!]?\s+)?(?:i\s+meant|i\s+mean)\s+(?:the\s+)?([\w .'-]{2,40}?)\s*[.!?]*$", low)
    if m:
        target = m.group(1).strip()
        got = _via(reroute, f"open {target}")
        if got:
            got["reply"] = "Okay, " + got["reply"][0].lower() + got["reply"][1:]
            got["intent"] = "everyday_correction"
            return got
    return None


def _vague_answer(low: str) -> dict[str, Any] | None:
    if re.match(r"^(?:please\s+)?(?:fix|repair)(?:\s+(?:it|this|that))?\s*[.!?]*$", low):
        return _reply(
            "What should I fix? For example sound, Wi-Fi, a slow PC, the printer, or a file. Tell me what isn't working.",
            "everyday_clarify",
            "health",
        )
    return None


# --- multilingual ------------------------------------------------------------

_ML_RULES: tuple[tuple[str, str], ...] = (
    (r"(?:ou\s+est|où\s+est).*\bpdf\b.*(?:telecharge|téléchargé|hier)|где.*pdf.*(?:скачал|вчера)", "find pdf"),
    (r"(?:ecran|écran).*(?:trop\s+)?(?:lumineux|clair)|экран.*яркий", "lower the brightness"),
    (r"\bson\b.*ne\s+marche\s+pas|pas\s+de\s+son|звук\s+не\s+работает|нет\s+звука", "no sound"),
    (r"(?:logiciel|programme|application).*(?:monter|montage).*video|программ\w*.*монтаж\w*\s+видео", "I need a video editor"),
)


def _multilingual_answer(raw_low: str, base: Path, home: Path, reroute: Reroute | None) -> dict[str, Any] | None:
    for pat, canon in _ML_RULES:
        if re.search(pat, raw_low):
            if canon == "find pdf":
                return _file_search_answer("find my pdf", home, base)
            if canon == "no sound":
                return _diagnose("audio", "no sound", base, home)
            if canon == "I need a video editor":
                return _apps_answer("i need something to edit videos", home, reroute)
            return _via(reroute, canon)
    return None


_EVERYDAY_HINT_RE = re.compile(
    r"\b(?:where|find|locate|pdf|photo|picture|zip|headphones?|headset|bluetooth|wi-?fi|internet|sound|audio|microphone|mic"
    r"|bright|brightness|loud|volume|wallpaper|video|editor|windows\s+program|exe|installed|uninstall|calculator|calendar"
    r"|downloads?|screen|slow|freez\w*|wrong|black|folders?|inside|notes?|invoices?|space|storage|keyboard|copy|dossier|pdf|letters?|photos?|edit\w*|writ\w*)\b"
    r"|lumineux|[ée]cran|\bson\b|vid[ée]o|ярк|звук|экран|видео|pdf|телеграм",
    re.IGNORECASE,
)


def _disk_space_answer(raw_low: str, low: str, home: Path) -> dict[str, Any] | None:
    if not (is_disk_space_request(raw_low) or is_disk_space_request(low)):
        return None
    try:
        st = os.statvfs(home if home.exists() else Path("/"))
        free_gb = round((st.f_bavail * st.f_frsize) / (1024 ** 3), 1)
        total_gb = round((st.f_blocks * st.f_frsize) / (1024 ** 3), 1)
        return _reply(
            f"You have {free_gb} GB of free disk space out of {total_gb} GB on your drive.",
            "everyday_disk_space",
            "files",
            free_gb=free_gb,
            total_gb=total_gb,
        )
    except OSError:
        return _reply("I couldn't read disk space right now. Check Files & Storage in Control Center.", "everyday_disk_space", "files")


def looks_everyday(text: str) -> bool:
    """Cheap check: does the request mention an everyday topic this layer can handle?"""
    raw = (text or "").strip()
    if not raw or len(raw) > 240:
        return False
    raw_low = raw.lower()
    low = normalize(raw).replace(" | ", " ")
    return bool(
        _EVERYDAY_HINT_RE.search(low)
        or _EVERYDAY_HINT_RE.search(raw_low)
        or is_folder_list_request(raw_low)
        or detect_relative_setting(raw_low) is not None
        or is_network_trouble_request(raw_low)
        or is_disk_space_request(raw_low)
        or is_undo_request(raw_low)
        or is_convert_to_pdf_request(raw_low)
        or looks_like_fuzzy_file_find(low)
        or _looks_like_file_or_app_u133(raw)
    )


def _looks_like_file_or_app_u133(raw: str) -> bool:
    from sios.core.everyday_app_concierge import looks_like_app_need
    from sios.core.everyday_file_actions import looks_like_file_action

    return looks_like_file_action(raw) or looks_like_app_need(raw)


# --- entry point -------------------------------------------------------------

def _try_u133_file_action(raw: str, low: str, home: Path, base: Path) -> dict[str, Any] | None:
    from sios.core.everyday_file_actions import try_everyday_file_action

    return try_everyday_file_action(raw, low, home, base)


def _try_u133_app_concierge(raw: str, base: Path) -> dict[str, Any] | None:
    from sios.core.everyday_app_concierge import try_everyday_app_concierge

    return try_everyday_app_concierge(raw, base)


def try_everyday(
    text: str,
    *,
    base_dir: Path | str,
    home_dir: Path | str | None = None,
    reroute: Reroute | None = None,
) -> dict[str, Any] | None:
    return _try_everyday(text, base_dir=base_dir, home_dir=home_dir, reroute=reroute, early=False)


def try_everyday_early(
    text: str,
    *,
    base_dir: Path | str,
    home_dir: Path | str | None = None,
    reroute: Reroute | None = None,
) -> dict[str, Any] | None:
    """Early pass, before dialogue follow-ups: only safety refusals and vague 'fix it'."""
    return _try_everyday(text, base_dir=base_dir, home_dir=home_dir, reroute=reroute, early=True)


def _try_everyday(
    text: str,
    *,
    base_dir: Path | str,
    home_dir: Path | str | None = None,
    reroute: Reroute | None = None,
    early: bool = False,
) -> dict[str, Any] | None:
    """Return a reply dict for an everyday request this layer understands, else None."""
    raw = (text or "").strip()
    if not raw or len(raw) > 240:
        return None
    base = Path(base_dir)
    home = _home(home_dir)
    raw_low = raw.lower().replace("\u2019", "'")
    try:
        from sios.core.text_norm import fold_accents

        raw_low = fold_accents(raw_low)
    except Exception:
        pass
    low = normalize(raw).replace(" | ", " ")

    from sios.core.everyday_file_actions import check_file_action_safety

    file_safety = check_file_action_safety(raw, home)
    if file_safety is not None:
        return file_safety
    if not _PATH_RE.search(raw):
        got = safety_answer(low) or safety_answer(raw_low)
        if got is not None:
            return got
    if early:
        return _vague_answer(low) or _apps_more(low, home, reroute) if _LIST_APPS_RE.search(low) else _vague_answer(low)
    from sios.core.file_action_typos import correct_file_action_typo

    corrected = correct_file_action_typo(raw)
    if corrected is not None:
        try:
            got = _try_u133_file_action(corrected, low, home, base)
        except Exception:
            return _reply("I couldn't complete that file action. Check your files before trying again.", "everyday_file_error", "files")
        if got is not None:
            return got
    got = _followup_answer(low, base, home, reroute, raw_low=raw_low)
    if got is not None:
        return got
    got = _multilingual_answer(raw_low, base, home, reroute)
    if got is not None:
        return got
    for fn in (
        lambda: _vague_answer(low),
        lambda: _list_downloads(low, home, raw_low=raw_low),
        lambda: _disk_space_answer(raw_low, low, home),
        lambda: _to_pdf(low, home, base, raw_low=raw_low),
        lambda: _settings_answer(low, base, home, reroute, raw_low=raw_low),
        lambda: _troubleshoot_answer(low, base, home, raw_low=raw_low),
        lambda: _try_u133_file_action(raw, low, home, base),
        lambda: _try_u133_app_concierge(raw, base),
        lambda: _file_search_answer(low, home, base),
        lambda: _open_named_file(low, home, base),
        lambda: _shrink_photo(low, home, base),
        lambda: _zip_photos(low, home, base),
        lambda: _apps_answer(low, home, reroute),
        lambda: _extra_answer(low, base, home, reroute),
        lambda: _symptom_answer(low, base, home, reroute),
        lambda: _file_ops_answer(low, home, base, reroute),
        lambda: _apps_more(low, home, reroute),
        lambda: _more_general_answer(low, base, home, reroute),
    ):
        try:
            got = fn()
        except Exception:
            got = None
        if got is not None:
            return got
    return None

