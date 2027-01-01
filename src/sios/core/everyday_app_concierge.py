"""Data-driven everyday-needs app concierge (ADR 0205).

Maps plain-language everyday needs (EN/FR/RU) to the best app already installed
on this PC. If none is installed, offers one clear Linux distro-repo install
choice through the existing approved app-install path (app_goal_concierge +
pending_confirm), always asking first before installing anything.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

# Each entry: id, label, EN/FR/RU synonyms, ordered installed candidates
# (display_name, binaries), and one recommended distro-repo install choice
# (display_name, apt_package, short_reason).
NEEDS_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "id": "play_music",
        "label": "music player",
        "synonyms": (
            "play music", "play my music", "music player", "listen to music", "audio player",
            "écouter de la musique", "ecouter de la musique", "lire de la musique", "lecteur de musique",
            "слушать музыку", "воспроизводить музыку", "музыкальный плеер", "проигрыватель музыки", "включить музыку",
        ),
        "installed": (
            ("VLC", ("vlc",)),
            ("Rhythmbox", ("rhythmbox",)),
            ("Audacious", ("audacious",)),
            ("MPV", ("mpv",)),
            ("Celluloid", ("celluloid",)),
            ("Lollypop", ("lollypop",)),
        ),
        "install": ("VLC", "vlc", "plays MP3, FLAC, and almost every music format from the Linux software repo"),
    },
    {
        "id": "watch_video",
        "label": "video player",
        "synonyms": (
            "watch video", "watch a video", "watch videos", "watch movies", "play video", "play a video", "video player",
            "regarder une vidéo", "regarder une video", "lire une vidéo", "lecteur vidéo", "lecteur video",
            "смотреть видео", "посмотреть видео", "видеоплеер", "смотреть фильм", "проигрыватель видео",
        ),
        "installed": (
            ("VLC", ("vlc",)),
            ("MPV", ("mpv",)),
            ("Celluloid", ("celluloid",)),
            ("Videos (Totem)", ("totem",)),
        ),
        "install": ("VLC", "vlc", "plays MP4, MKV, and almost every video format from the Linux software repo"),
    },
    {
        "id": "edit_photos",
        "label": "photo editor",
        "synonyms": (
            "edit photo", "edit photos", "photo editor", "edit image", "edit images", "image editor", "retouch photo",
            "éditer des photos", "editer des photos", "modifier des photos", "retoucher des photos", "éditeur photo",
            "редактировать фото", "редактор фото", "обработать фото", "редактировать фотографии",
        ),
        "installed": (
            ("GIMP", ("gimp",)),
            ("Krita", ("krita",)),
            ("Pinta", ("pinta",)),
            ("Darktable", ("darktable",)),
            ("Shotwell", ("shotwell",)),
        ),
        "install": ("GIMP", "gimp", "free photo editor from the Linux software repo"),
    },
    {
        "id": "open_rar",
        "label": "RAR archive tool",
        "synonyms": (
            "open a rar", "open rar", "extract rar", "rar file", "rar archive", "unrar", "unpack rar",
            "ouvrir un rar", "ouvrir un fichier rar", "fichier rar", "extraire rar",
            "открыть rar", "распаковать rar", "файл rar", "архив rar",
        ),
        "installed": (
            ("File Roller", ("file-roller",)),
            ("Ark", ("ark",)),
            ("Engrampa", ("engrampa",)),
            ("7-Zip", ("7z", "7za")),
            ("unar", ("unar", "unrar")),
        ),
        "install": ("File Roller", "file-roller", "opens RAR, ZIP, and 7z archives from the Linux software repo"),
    },
    {
        "id": "read_ebook",
        "label": "ebook reader",
        "synonyms": (
            "read an ebook", "read ebook", "read ebooks", "ebook reader", "epub reader", "read epub", "e-book",
            "lire un ebook", "lire un livre numérique", "liseuse", "fichier epub",
            "читать электронную книгу", "читать книги", "читалка", "открыть epub", "электронные книги",
        ),
        "installed": (
            ("Foliate", ("foliate",)),
            ("Calibre", ("calibre", "ebook-viewer")),
            ("Okular", ("okular",)),
            ("Evince", ("evince",)),
        ),
        "install": ("Calibre", "calibre", "reads EPUB, MOBI, and PDF ebooks from the Linux software repo"),
    },
    {
        "id": "video_call",
        "label": "video calling",
        "synonyms": (
            "video call", "video calls", "video chat", "video meeting", "video conference", "call someone on video",
            "appel vidéo", "appel video", "visioconférence", "visioconference",
            "видеозвонок", "видеозвонки", "видеосвязь", "видеоконференция",
        ),
        "installed": (
            ("Zoom", ("zoom",)),
            ("Firefox", ("firefox", "firefox-esr")),
            ("Chromium", ("chromium", "chromium-browser", "google-chrome")),
        ),
        "install": ("Firefox", "firefox-esr", "works with Jitsi Meet, Google Meet, and Zoom video calls in the browser"),
        "browser_note": "You can start a video call right away using Jitsi Meet, Google Meet, or Zoom inside",
    },
    {
        "id": "write_letter",
        "label": "word processor",
        "synonyms": (
            "write a letter", "write letter", "write a document", "word processor", "write documents", "type a letter",
            "écrire une lettre", "ecrire une lettre", "traitement de texte", "rédiger une lettre",
            "написать письмо", "написать документ", "текстовый редактор", "текстовый процессор",
        ),
        "installed": (
            ("LibreOffice Writer", ("lowriter", "libreoffice")),
            ("AbiWord", ("abiword",)),
            ("FocusWriter", ("focuswriter",)),
            ("Text Editor", ("gnome-text-editor", "gedit", "mousepad", "xed")),
        ),
        "install": ("LibreOffice Writer", "libreoffice-writer", "writes and prints letters and Word documents from the Linux software repo"),
    },
    {
        "id": "calculator",
        "label": "calculator",
        "synonyms": (
            "calculator", "calculatrice", "калькулятор",
        ),
        "installed": (
            ("GNOME Calculator", ("gnome-calculator",)),
            ("Galculator", ("galculator",)),
            ("KCalc", ("kcalc",)),
            ("Qalculate!", ("qalculate-gtk", "qalc")),
            ("xcalc", ("xcalc",)),
        ),
        "install": ("GNOME Calculator", "gnome-calculator", "clean everyday calculator from the Linux software repo"),
    },
    {
        "id": "screen_recorder",
        "label": "screen recorder",
        "synonyms": (
            "screen recorder", "record my screen", "record the screen", "record screen", "screen capture video",
            "enregistrer mon écran", "enregistrer l'écran", "enregistreur d'écran",
            "записать экран", "запись экрана", "снять экран",
        ),
        "installed": (
            ("OBS Studio", ("obs",)),
            ("SimpleScreenRecorder", ("simplescreenrecorder",)),
            ("VokoscreenNG", ("vokoscreenNG", "vokoscreen")),
            ("Kazam", ("kazam",)),
        ),
        "install": ("OBS Studio", "obs-studio", "records your screen and audio from the Linux software repo"),
    },
    {
        "id": "pdf_editor",
        "label": "PDF editor",
        "synonyms": (
            "pdf editor", "edit pdf", "edit a pdf", "edit pdfs", "modify pdf", "annotate pdf", "sign pdf",
            "éditer un pdf", "editer un pdf", "modifier un pdf", "éditeur pdf",
            "редактор pdf", "редактировать pdf", "изменить pdf",
        ),
        "installed": (
            ("PDF Arranger", ("pdfarranger",)),
            ("Xournal++", ("xournalpp",)),
            ("LibreOffice Draw", ("lodraw", "libreoffice")),
            ("Okular", ("okular",)),
        ),
        "install": ("PDF Arranger", "pdfarranger", "merges, splits, and edits PDF pages from the Linux software repo"),
    },
    {
        "id": "draw_diagram",
        "label": "drawing and diagram app",
        "synonyms": (
            "draw a diagram", "diagram", "flowchart", "draw something", "sketch",
            "faire un schéma", "dessiner", "рисовать", "схему",
        ),
        "installed": (
            ("Inkscape", ("inkscape",)),
            ("LibreOffice Draw", ("lodraw", "libreoffice")),
            ("Krita", ("krita",)),
        ),
        "install": ("Inkscape", "inkscape", "draws diagrams, flowcharts, and vector graphics from the Linux software repo"),
    },
)

_NEED_CUE_RE = re.compile(
    r"\b(?:need|want\s+(?:an?\s+|some|something|to\s+use)|looking\s+for|recommend|suggest|give\s+me|what\s+can\s+i\s+use|what\s+app|which\s+app|"
    r"is\s+there\s+an?\s+app|open\s+something|something\s+(?:to|for)|app\s+(?:to|for)|tool\s+(?:to|for)|"
    r"program\s+(?:to|for)|software\s+(?:to|for))\b"
    r"|besoin\s+d['’]?une?\s+(?:application|appli|app|logiciel|outil)|pour\s+(?:éditer|editer|lire|regarder|écouter|écrire)"
    r"|нужно\s+приложение|нужна\s+программа|чем\s+(?:открыть|смотреть|слушать|редактировать)|приложение\s+чтобы",
    re.IGNORECASE,
)


def match_app_need(raw: str) -> dict[str, Any] | None:
    """Return the matching catalog entry if *raw* asks for an everyday app need."""
    low = (raw or "").strip().lower()
    if not low:
        return None
    if not _NEED_CUE_RE.search(low):
        return None
    for entry in NEEDS_CATALOG:
        for syn in entry["synonyms"]:
            if syn in low:
                return entry
    return None


def looks_like_app_need(raw: str) -> bool:
    return match_app_need(raw) is not None


def _find_installed(entry: dict[str, Any]) -> tuple[str, str] | None:
    for display_name, bins in entry["installed"]:
        for b in bins:
            if shutil.which(b):
                return (display_name, b)
    return None


def try_everyday_app_concierge(raw: str, base: Path) -> dict[str, Any] | None:
    """Recommend best installed app for an everyday need, or propose one clear distro install."""
    entry = match_app_need(raw)
    if entry is None:
        return None

    label = str(entry["label"])
    found = _find_installed(entry)
    if found is not None:
        app_name, binary = found
        browser_note = str(entry.get("browser_note") or "")
        if browser_note and binary in {"firefox", "firefox-esr", "chromium", "chromium-browser", "google-chrome"}:
            reply = f"{browser_note} {app_name} (already installed on this PC). Want me to open {app_name}? Just say yes or no."
        else:
            reply = f"You already have {app_name} installed for a {label}. Want me to open {app_name}? Just say yes or no."
        try:
            from sios.core.app_goal_concierge import plan_app_goal
            from sios.core.pending_confirm import set_pending_proposal

            plan = plan_app_goal(app_name, save=False, sios_home=base)
            set_pending_proposal(
                base,
                action="app_goal_open",
                target_id=str(plan.get("id") or plan.get("goal_id") or binary),
                summary=f"open {app_name}",
                meta={"save_on_confirm": True, "raw_text": app_name, "app_name": app_name, "binary": binary},
            )
        except Exception:
            pass
        return {
            "reply": reply,
            "intent": "app_goal_concierge",
            "tab": "apps",
            "data": {
                "read_only": True,
                "mutated": False,
                "need_id": entry["id"],
                "installed": True,
                "app_name": app_name,
                "binary": binary,
            },
        }

    # Not installed: propose ONE clear distro-repo install choice via existing approved app-install path.
    rec_name, rec_pkg, rec_reason = entry["install"]
    extra_tip = ""
    if entry["id"] == "calculator":
        extra_tip = " (Or just type any calculation like '15% of 80' right here.)"
    try:
        from sios.core.app_goal_concierge import plan_app_goal
        from sios.core.pending_confirm import set_pending_proposal

        plan = plan_app_goal(rec_name, save=False, sios_home=base)
        is_heavy = str(plan.get("hardware_fit") or "") in {"heavy", "too_heavy", "heavy_for_this_pc"}
        set_pending_proposal(
            base,
            action="app_goal_install",
            target_id=str(plan.get("id") or plan.get("goal_id") or rec_pkg),
            summary=f"install {rec_name}",
            meta={
                "save_on_confirm": True,
                "raw_text": rec_name,
                "app_name": rec_name,
                "package_hint": rec_pkg,
                "heavy": is_heavy,
            },
        )
    except Exception:
        pass

    reply = (
        f"You don't have a {label} installed yet. I recommend {rec_name} ({rec_reason}). "
        f"Want me to install {rec_name} for you? Just say yes or no.{extra_tip}"
    )
    return {
        "reply": reply,
        "intent": "app_goal_concierge",
        "tab": "apps",
        "data": {
            "read_only": True,
            "mutated": False,
            "requires_confirm": True,
            "need_id": entry["id"],
            "installed": False,
            "recommended_app": rec_name,
            "package": rec_pkg,
        },
    }
