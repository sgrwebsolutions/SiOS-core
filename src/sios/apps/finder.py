"""Step 1 of Ask-for-an-App: find proven existing apps (native/Flatpak/web) first.

Always checks proven apps before building a custom mini-app, returning the best
1-2 recommendations with a plain-language one-line "why", plus whether the user's
need is small/custom enough that building a tailored mini-app makes sense.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class ProvenApp:
    id: str
    name: str
    source: str  # "apt" | "flatpak" | "web"
    install_ref: str  # apt package, flatpak id, or URL
    why: str
    categories: tuple[str, ...]
    keywords: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AppDiscoveryResult:
    prompt: str
    proven_apps: list[ProvenApp] = field(default_factory=list)
    recommend_custom_build: bool = False
    suggested_template: str = "tracker"
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt": self.prompt,
            "proven_apps": [a.to_dict() for a in self.proven_apps],
            "recommend_custom_build": self.recommend_custom_build,
            "suggested_template": self.suggested_template,
            "reason": self.reason,
        }


PROVEN_CATALOG: tuple[ProvenApp, ...] = (
    ProvenApp(
        id="losslesscut",
        name="LosslessCut",
        source="flatpak",
        install_ref="no.mifi.losslesscut",
        why="Fast, zero-quality-loss video trimming and cutting without re-encoding.",
        categories=("video", "media"),
        keywords=("cut video", "trim video", "cut my videos", "split video", "couper", "découper", "vidéo", "обрезать видео", "нарезать видео"),
    ),
    ProvenApp(
        id="kdenlive",
        name="Kdenlive",
        source="apt",
        install_ref="kdenlive",
        why="Full-featured native Linux video editor for cutting, titles, and effects.",
        categories=("video", "media"),
        keywords=("edit video", "video editor", "cut video", "cut my videos", "montage vidéo", "éditer vidéo", "видеоредактор", "монтаж видео"),
    ),
    ProvenApp(
        id="gimp",
        name="GIMP",
        source="apt",
        install_ref="gimp",
        why="Powerful free native image editor for retouching, layers, and export.",
        categories=("image", "design"),
        keywords=("photoshop", "edit photo", "image editor", "retouch", "retoucher photo", "редактор фото", "фотошоп"),
    ),
    ProvenApp(
        id="photopea",
        name="Photopea",
        source="web",
        install_ref="https://www.photopea.com",
        why="Instant Photoshop-compatible web editor with zero install.",
        categories=("image", "design"),
        keywords=("photoshop", "psd", "edit photo", "retoucher"),
    ),
    ProvenApp(
        id="audacity",
        name="Audacity",
        source="apt",
        install_ref="audacity",
        why="Proven native audio editor and recorder for cutting, noise removal, and podcasts.",
        categories=("audio", "media"),
        keywords=("edit audio", "cut audio", "podcast", "record audio", "montage audio", "редактор звука", "записать аудио"),
    ),
    ProvenApp(
        id="okular",
        name="Okular",
        source="apt",
        install_ref="okular",
        why="Fast native PDF viewer with annotations and built-in read-aloud support.",
        categories=("documents", "pdf"),
        keywords=("pdf", "read pdf", "annotate pdf", "lire pdf", "читать pdf"),
    ),
    ProvenApp(
        id="obs-studio",
        name="OBS Studio",
        source="apt",
        install_ref="obs-studio",
        why="Industry-standard screen recorder and streaming studio.",
        categories=("video", "recorder"),
        keywords=("record screen", "screen recorder", "stream", "enregistrer écran", "запись экрана"),
    ),
    ProvenApp(
        id="libreoffice-calc",
        name="LibreOffice Calc",
        source="apt",
        install_ref="libreoffice-calc",
        why="Full spreadsheet app compatible with Excel .xlsx files.",
        categories=("office", "finance"),
        keywords=("excel", "spreadsheet", "tableur", "таблицы"),
    ),
    ProvenApp(
        id="vlc",
        name="VLC Media Player",
        source="apt",
        install_ref="vlc",
        why="Plays virtually every audio and video format natively.",
        categories=("media", "video", "audio"),
        keywords=("media player", "play video", "lecteur vidéo", "видеоплеер"),
    ),
    ProvenApp(
        id="handbrake",
        name="HandBrake",
        source="apt",
        install_ref="handbrake",
        why="Reliable native video transcoder for compressing and converting formats.",
        categories=("video", "converter"),
        keywords=("compress video", "transcode video", "convert video", "compresser vidéo", "сжать видео"),
    ),
)


# Signals that a user wants a small, tailored custom mini-app built on the spot
_CUSTOM_TEMPLATE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("timer", (
        "timer", "pomodoro", "countdown", "stopwatch", "beep every", "beeps every", "remind me every",
        "minuteur", "chronomètre", "bip toutes les", "таймер", "секундомер", "пищит каждые",
    )),
    ("converter", (
        "convert ", "heic", "to jpg", "to png", "to mp3", "to wav", "to pdf", "batch convert",
        "convertir", "convertis", "конвертер", "конвертировать", "перевести в jpg",
    )),
    ("tracker", (
        "track ", "tracker", "expense", "expenses", "fuel", "checklist", "habit", "trades", "log my",
        "budget", "todo", "to-do", "inventory", "suivre", "suivi", "dépenses", "carburant", "liste",
        "трекер", "расходы", "топливо", "чеклист", "список дел", "учёт", "учет",
    )),
    ("viewer", (
        "read pdf", "pdfs aloud", "read aloud", "text to speech", "tts reader", "markdown viewer",
        "lire pdf", "à voix haute", "читать pdf", "вслух", "просмотрщик",
    )),
    ("recorder", (
        "voice memo", "voice note", "quick recorder", "record memo", "dictaphone",
        "mémo vocal", "enregistreur vocal", "диктофон", "голосовая заметка",
    )),
    ("file_batch", (
        "rename files", "batch rename", "organize folder", "clean downloads", "find duplicates",
        "renommer fichiers", "trier dossier", "переименовать файлы", "разобрать папку",
    )),
    ("dashboard", (
        "dashboard", "monitor", "calculator", "unit converter", "live stats", "system stats",
        "tableau de bord", "calculatrice", "дашборд", "калькулятор", "монитор",
    )),
)


def detect_template_with_confidence(prompt: str) -> tuple[str, bool]:
    """Return (template, is_confident). When confident, acts as a guard over small LLMs."""
    low = (prompt or "").lower()
    for tmpl, cues in _CUSTOM_TEMPLATE_RULES:
        if any(c in low for c in cues):
            return tmpl, True
    return "tracker", False


def detect_template(prompt: str) -> str:
    tmpl, _conf = detect_template_with_confidence(prompt)
    return tmpl


def discover_apps(prompt: str, *, max_results: int = 2) -> AppDiscoveryResult:
    """Step 1: Match proven apps first, and determine if a custom mini-app is a better fit."""
    raw = (prompt or "").strip()
    low = raw.lower()
    tmpl = detect_template(raw)

    scored: list[tuple[int, ProvenApp]] = []
    for app in PROVEN_CATALOG:
        score = 0
        for kw in app.keywords:
            if kw in low:
                score += 3 if " " in kw else 2
        if app.name.lower() in low:
            score += 5
        if score > 0:
            scored.append((score, app))

    scored.sort(key=lambda item: (-item[0], item[1].name))
    top_apps = [a for _, a in scored[:max_results]]

    # Small/custom needs (timer with custom interval, expense/fuel tracker, HEIC->JPG mini tool,
    # explicit "make me an app / build an app", or no proven app match) recommend custom build.
    explicit_build = bool(
        re.search(
            r"(?:make me|build me|create an? app|custom app|mini-?app|fais-moi|crée une app|сделай мне|создай приложение)",
            low,
        )
    )
    is_tailored_micro = tmpl in ("timer", "tracker", "converter", "file_batch", "dashboard") and (
        not top_apps or explicit_build or any(k in low for k in ("every ", "fuel", "expense", "heic", "checklist", "trades", "aloud", "vоix haute", "вслух"))
    )
    recommend_custom = explicit_build or (not top_apps) or is_tailored_micro

    if top_apps and not recommend_custom:
        reason = f"Found {len(top_apps)} proven app(s) that fit well; install one or ask SiOS to build a custom mini-app."
    elif top_apps and recommend_custom:
        reason = f"Proven app(s) exist ({', '.join(a.name for a in top_apps)}), and a tailored '{tmpl}' mini-app can also be built on the spot."
    else:
        reason = f"No exact prebuilt app needed — SiOS can build a sandboxed '{tmpl}' mini-app tailored to your request."

    return AppDiscoveryResult(
        prompt=raw,
        proven_apps=top_apps,
        recommend_custom_build=recommend_custom,
        suggested_template=tmpl,
        reason=reason,
    )
