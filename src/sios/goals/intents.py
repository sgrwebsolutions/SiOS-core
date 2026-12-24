"""Multilingual goal intent parser (English, French, Russian + fuzzy matching)."""

from __future__ import annotations

import re
from pathlib import Path

from sios.goals.games import looks_like_known_game
from sios.goals.schema import GoalIntent

AUDIO_EXTS = (".mp3", ".flac", ".wav", ".ogg", ".opus", ".m4a", ".aac")
PRINT_EXTS = (".pdf", ".docx", ".doc", ".odt", ".txt", ".png", ".jpg", ".jpeg")
FILE_EXT_RE = re.compile(r"([\w./~-]+\.(?:pdf|docx?|xlsx?|pptx?|odt|txt|md|png|jpe?g|webp|svg|mp4|mkv|avi|mp3|flac|wav|ogg|exe|msi|dmg|appimage|deb|zip|tar\.gz))", re.I)
URL_RE = re.compile(r"(https?://[^\s]+|(?:www\.)?[a-z0-9-]+\.(?:com|org|net|io|fr|be|ru|dev|tv|gg|edu|gov)(?:/[^\s]*)?)", re.I)


def _detect_lang(text: str) -> str:
    if re.search(r"[а-яА-ЯёЁ]", text):
        return "ru"
    if re.search(r"\b(je|veux|jouer|joues?|mets|musique|chanson|son|imprime|appel|vidéo|ouvre|répare|écouter)\b", text, re.I):
        return "fr"
    return "en"


def parse_goal_intent(sentence: str) -> GoalIntent | None:
    """Turn a user sentence into a concrete GoalIntent, or None if not a goal."""
    raw = (sentence or "").strip()
    if not raw:
        return None
    lower = raw.lower()
    lang = _detect_lang(raw)

    # 1. Fix sound / audio issues (EN / FR / RU)
    if re.search(
        r"\b(fix (my )?(sound|audio)|no (sound|audio)|sound (is )?(broken|muted|not working|from hdmi)|"
        r"audio (is )?(muted|not working)|unmute|switch (audio|sound) to|connect (my )?(bluetooth|headphones|headset)|"
        r"pas de son|répare le son|son coupé|son ne marche pas|"
        r"нет звука|почини звук|включи звук|звук не работает)\b",
        lower,
    ):
        want_sink = ""
        if any(k in lower for k in ("bluetooth", "headphone", "headset", "casque", "наушник")):
            want_sink = "bluetooth-headset"
        elif any(k in lower for k in ("speaker", "haut-parleur", "колонк", "динамик")):
            want_sink = "speakers"
        elif "hdmi" in lower and "instead of" not in lower:
            want_sink = "hdmi-0"
        return GoalIntent(
            goal_id="fix_sound",
            raw_text=raw,
            target=want_sink or "audio",
            language=lang,
            params={"preferred_sink": want_sink},
            end_state="Audio output is active, unmuted, and audible on the right device",
            required_capabilities=["audio_ready"],
            ready_title="Done. Your sound is fixed.",
            ready_primary_label="Done",
            ready_secondary_label="Test sound",
        )

    # 2. Print a document (EN / FR / RU)
    m_print = re.search(
        r"\b(?:print|imprime|imprimer|распечатай|печатай)\s+(?:this\s+|the\s+|ce\s+|le\s+|этот\s+)?(.+)",
        raw,
        re.I,
    )
    if m_print:
        target = m_print.group(1).strip().rstrip(".!?")
        m_file = FILE_EXT_RE.search(raw)
        if m_file:
            target = m_file.group(1)
        return GoalIntent(
            goal_id="print_document",
            raw_text=raw,
            target=target,
            language=lang,
            params={"document": target},
            end_state=f"'{target}' is sent to the printer",
            required_capabilities=["cups_service", "printer_ready", "print_job"],
            ready_title=f"Done. Sent {Path(target).name} to your printer.",
            ready_primary_label="Done",
            ready_secondary_label="Later",
        )

    # 3. Video call (EN / FR / RU)
    m_call = re.search(
        r"\b(?:video\s*call|call\s+.+\s+on\s+video|zoom\s+call|google\s+meet|appel\s+vidéo|видеозвонок|позвони\s+по\s+видео)\b",
        lower,
    )
    if m_call:
        who = ""
        m_who = re.search(r"(?:with|avec|с|to|à)\s+([\w .-]{1,40})", raw, re.I)
        if m_who:
            who = m_who.group(1).strip().rstrip(".!?")
        elif re.search(r"видеозвонок\s+([\w .-]{1,40})", raw, re.I):
            who = re.search(r"видеозвонок\s+([\w .-]{1,40})", raw, re.I).group(1).strip()  # type: ignore[union-attr]
        target = who or "video call"
        return GoalIntent(
            goal_id="video_call",
            raw_text=raw,
            target=target,
            language=lang,
            params={"contact": who},
            end_state=f"Camera, microphone, and audio are ready for a video call with {target}",
            required_capabilities=["browser", "audio_ready", "camera_ready", "mic_ready", "video_call_launch"],
            ready_title=f"Camera and mic are ready for {target}.",
            ready_primary_label="Join call",
            ready_secondary_label="Later",
            suppress_helper_while_active=True,
        )

    # 4. Open / watch a web page or video URL (EN / FR / RU)
    m_url = URL_RE.search(raw)
    if m_url or re.search(r"\b(?:watch|open\s+(?:youtube|netflix|twitch|google|wikipedia)|ouvre\s+(?:youtube|google)|открой\s+сайт)\b", lower):
        if m_url:
            url = m_url.group(1)
            if not url.startswith(("http://", "https://")):
                url = "https://" + url
        else:
            m_site = re.search(r"\b(youtube|netflix|twitch|google|wikipedia)\b", lower)
            if m_site:
                url = f"https://www.{m_site.group(1)}.com"
            else:
                q = re.sub(r"^(?:watch|open|ouvre|открой)\s+", "", raw, flags=re.I).strip()
                url = f"https://www.youtube.com/results?search_query={q.replace(' ', '+')}"
        return GoalIntent(
            goal_id="open_web",
            raw_text=raw,
            target=url,
            language=lang,
            params={"url": url},
            end_state=f"{url} is open in your browser",
            required_capabilities=["browser", "audio_ready", "web_launch"],
            ready_title=f"Ready to open {url}.",
            ready_primary_label="Open now",
            ready_secondary_label="Later",
        )

    # 5. Play music / song vs Play game (EN / FR / RU)
    music_cue = bool(
        re.search(
            r"\b(song|music|track|album|playlist|listen to|spotify|youtube music|"
            r"chanson|musique|écouter|mets\s+|песн|музык|включи|поставь|послушать)\b",
            lower,
        )
        or any(ext in lower for ext in AUDIO_EXTS)
    )
    game_cue = bool(
        re.search(
            r"\b(game|steam|gog|epic|heroic|lutris|battle\.net|proton|jouer\s+à|поиграть\s+в|играть\s+в)\b",
            lower,
        )
    )

    m_play = re.search(
        r"(?:i\s+(?:wanna|want\s+to)\s+play|let'?s\s+play|play|launch\s+game|"
        r"listen\s+to|je\s+veux\s+jouer\s+à|jou(?:es?|tes?)|mets|écouter|"
        r"хочу\s+поиграть\s+в|поиграть\s+в|играть\s+в|включи|поставь)\s+(.+)",
        raw,
        re.I,
    )
    if m_play:
        target = m_play.group(1).strip().rstrip(".!?")
        # Strip leading filler words
        target = re.sub(
            r"^(?:the\s+song\s+|this\s+song\s+|the\s+game\s+|song\s+|music\s+|"
            r"la\s+chanson\s+|de\s+la\s+musique\s+|песню\s+|трек\s+)",
            "",
            target,
            flags=re.I,
        ).strip()
        target = target or m_play.group(1).strip().rstrip(".!?")

        explicit_store = ""
        m_store = re.search(r"\s+(?:on|via|from|sur|через|в)\s+(steam|gog|epic(?:\s+games)?|heroic|lutris|battle\.net)\b", target, re.I)
        if m_store:
            st_raw = m_store.group(1).lower()
            explicit_store = "epic" if "epic" in st_raw else ("lutris" if ("lutris" in st_raw or "battle" in st_raw) else ("gog" if "gog" in st_raw else ("steam" if "steam" in st_raw else "")))
            target = target[:m_store.start()].strip()
        is_game = game_cue or bool(explicit_store) or (not music_cue and looks_like_known_game(target))
        if is_game:
            params_game = {"game_query": target}
            if explicit_store:
                params_game["preferred_store"] = explicit_store
            return GoalIntent(
                goal_id="play_game",
                raw_text=raw,
                target=target,
                language=lang,
                params=params_game,
                end_state=f"{target} is installed and ready to run",
                required_capabilities=[
                    "disk_space",
                    "gpu_driver",
                    "game_store",
                    "proton_runtime",
                    "gamemode",
                    "game_installed",
                ],
                ready_title="Everything is ready. You wanna play now?",
                ready_primary_label="Play now",
                ready_secondary_label="Later",
                suppress_helper_while_active=True,
            )

        # Otherwise it's music / song
        is_local = any(target.lower().endswith(ext) for ext in AUDIO_EXTS)
        return GoalIntent(
            goal_id="play_music",
            raw_text=raw,
            target=target,
            language=lang,
            params={"song": target, "is_local_file": is_local},
            end_state=f"Audio is audible and '{target}' is playing",
            required_capabilities=["audio_ready", "music_source", "music_play"],
            ready_title=f"Ready to play {target}.",
            ready_primary_label="Play now",
            ready_secondary_label="Later",
        )

    # 6. Open / edit any file (reuses the open-anything ladder)
    m_edit = re.search(
        r"\b(?:edit|open|view|show|ouvre|modifier|открой|редактируй)\s+(?:this\s+|the\s+|my\s+|ce\s+|этот\s+)?(.+)",
        raw,
        re.I,
    )
    m_file = FILE_EXT_RE.search(raw)
    if m_file or (m_edit and re.search(r"\b(photo|image|document|pdf|docx|file|spreadsheet)\b", lower)):
        target = m_file.group(1) if m_file else m_edit.group(1).strip().rstrip(".!?")  # type: ignore[union-attr]
        return GoalIntent(
            goal_id="open_file",
            raw_text=raw,
            target=target,
            language=lang,
            params={"file": target},
            end_state=f"'{target}' is open in a suitable app",
            required_capabilities=["file_opener"],
            ready_title=f"Opened {Path(target).name}.",
            ready_primary_label="Done",
            ready_secondary_label="Close",
        )

    return None
