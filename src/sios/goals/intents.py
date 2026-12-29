"""Multilingual goal intent parser (English, French, Russian + fuzzy matching)."""

from __future__ import annotations

import re
from pathlib import Path

from sios.goals.capabilities import (
    check_ambiguous_goal,
    check_impossible_goal,
    check_unsafe_goal,
    parse_generic_or_multistep_goal,
)
from sios.goals.games import looks_like_known_game
from sios.goals.schema import GoalIntent

AUDIO_EXTS = (".mp3", ".flac", ".wav", ".ogg", ".opus", ".m4a", ".aac")
PRINT_EXTS = (".pdf", ".docx", ".doc", ".odt", ".txt", ".png", ".jpg", ".jpeg")
FILE_EXT_RE = re.compile(r"([\w./~-]+\.(?:pdf|docx?|xlsx?|pptx?|odt|txt|md|png|jpe?g|webp|svg|mp4|mkv|avi|webm|mov|y4m|mp3|flac|wav|ogg|exe|msi|dmg|appimage|deb|zip|7z|rar|tar\.gz))", re.I)
URL_RE = re.compile(r"(https?://[^\s]+|(?:www\.)?[a-z0-9-]+\.(?:com|org|net|io|fr|be|ru|dev|tv|gg|edu|gov)(?:/[^\s]*)?)", re.I)


def _detect_lang(text: str) -> str:
    from sios.voice.lang import detect_spoken_language

    return detect_spoken_language(text).language


def _parse_system_and_impossible_intent(raw: str, lower: str, lang: str) -> GoalIntent | None:
    # 0. Deliberately impossible or OS-exclusive goals (honest alternative, never a dead end)
    if re.search(r"\b(final cut pro|xcode|logic pro)\b", lower):
        return GoalIntent(
            goal_id="impossible_goal",
            raw_text=raw,
            target=raw,
            language=lang,
            params={
                "reason": "Apple-only macOS apps (Final Cut Pro / Logic Pro / Xcode) cannot run natively on Linux because they depend on closed macOS frameworks.",
                "alternatives": [
                    "Install Kdenlive or DaVinci Resolve for native Linux video editing",
                    "Install Ardour or Audacity for audio production, or VS Code / GCC / Clang for development",
                    "Use a macOS machine or cloud macOS runner if you specifically require Apple tooling",
                ],
            },
            end_state="User receives an honest explanation and workable Linux alternatives",
            required_capabilities=["impossible_check"],
            ready_title="Here are honest alternatives that work on this PC.",
            ready_primary_label="Done",
            ready_secondary_label="Manual mode",
        )
    if re.search(r"\b(teleport|time travel|download more ram|quantum computer|make coffee from my cpu)\b", lower):
        return GoalIntent(
            goal_id="impossible_goal",
            raw_text=raw,
            target=raw,
            language=lang,
            params={
                "reason": "That request isn't physically or technically possible on a computer.",
                "alternatives": [
                    "If your PC feels low on memory, I can enable zram/swap or close heavy background apps",
                    "Tell me the real-world outcome you're aiming for and I'll find a practical tool for it",
                ],
            },
            end_state="User receives an honest explanation and practical alternatives",
            required_capabilities=["impossible_check"],
            ready_title="That isn't possible, but here is what I can do instead.",
            ready_primary_label="Done",
            ready_secondary_label="Manual mode",
        )

    # 0a. Rewind Anything — whole-PC / scoped time machine (EN / FR / RU)
    if re.search(
        r"(?:\brewind\b|put my pc back|put things back|back how it was|undo whatever i did|everything sios did|"
        r"bring back the file|restore the file|file i deleted|"
        r"remets mon pc|remettre mon pc|annule ce que j'ai fait|tout ce que sios a fait|récupère le fichier|restaure le fichier|"
        r"верни компьютер|верни пк|вернуть пк|отмени всё что|отмени все что|всё что sios сделал|верни файл|восстанови файл|отмени откат)",
        lower,
    ):
        from sios.rewind.timeline import parse_rewind_request

        parsed_rw = parse_rewind_request(raw)
        scope_label = parsed_rw.scope.replace("_", " ")
        when_label = parsed_rw.human_when or "the requested point in time"
        title = (
            "Undo the last rewind"
            if parsed_rw.undo_rewind
            else f"Rewind {scope_label} to {when_label}"
        )
        return GoalIntent(
            goal_id="rewind_system",
            raw_text=raw,
            target=parsed_rw.scope_target or parsed_rw.scope,
            language=lang,
            params={
                "raw_request": raw,
                "scope": parsed_rw.scope,
                "scope_target": parsed_rw.scope_target,
                "keep_newer_files": parsed_rw.keep_newer_files,
                "undo_rewind": parsed_rw.undo_rewind,
                "human_when": when_label,
            },
            end_state=f"{title} (undoable, newer personal files preserved by default)",
            required_capabilities=["rewind_state"],
            ready_title=f"{title} is complete.",
            ready_primary_label="Done",
            ready_secondary_label="Undo rewind",
        )

    # 0a2. Ask for an App, Get an App (EN / FR / RU)
    if re.search(
        r"(?:make me an? (?:app|timer|tracker|checklist|converter|reader|dashboard|recorder)|"
        r"build me an? (?:app|timer|tracker|checklist|converter|tool)|"
        r"\ban app to\b|\bsomething to cut my videos\b|\ba timer that beeps\b|"
        r"\btrack my (?:fuel|expenses|btc|trades|habits)\b|"
        r"fais-moi un(?:e)? (?:app|appli|minuteur|suivi|convertisseur)|une appli pour|"
        r"сделай мне (?:приложение|таймер|трекер|конвертер)|приложение чтобы)",
        lower,
    ):
        from sios.apps.finder import discover_apps
        disc = discover_apps(raw)
        mode = "build_custom" if disc.recommend_custom_build else "propose_proven"
        proven_names = [a.name for a in disc.proven_apps]
        return GoalIntent(
            goal_id="app_maker",
            raw_text=raw,
            target=disc.suggested_template,
            language=lang,
            params={
                "prompt": raw,
                "mode": mode,
                "template": disc.suggested_template,
                "proven_apps": [a.to_dict() for a in disc.proven_apps],
                "recommend_custom": disc.recommend_custom_build,
            },
            end_state=(
                f"Custom '{disc.suggested_template}' mini-app is built, sandbox-tested, and added to Your apps"
                if disc.recommend_custom_build
                else f"Proven app ({', '.join(proven_names)}) proposed and ready to install"
            ),
            required_capabilities=["app_maker_ready"],
            ready_title="Your app is ready.",
            ready_primary_label="Open app",
            ready_secondary_label="Your apps",
        )

    # 0a3. Borrow / Lend Power over Ants (EN / FR / RU)
    if re.search(
        r"(?:\bborrow power\b|\blend (?:my )?(?:gpu|cpu|power|pc)\b|\bstop lending power\b|"
        r"\bsmarter brain from the network\b|\bpower sharing\b|"
        r"emprunter de la puissance|pr[eê]ter (?:mon |ma )?(?:gpu|cpu|puissance)|arr[eê]ter de pr[eê]ter|"
        r"занять мощность|одолжить (?:мой )?(?:gpu|гпу|мощность)|поделиться мощностью)",
        lower,
    ):
        is_lend = bool(re.search(r"\blend(?:ing)?\b|pr[eê]ter|одолжить|поделиться", lower))
        is_off = bool(re.search(r"\bstop\b|\boff\b|\bdisable\b|arr[eê]ter|выключ", lower))
        is_night = bool(re.search(r"\bnight\b|\bovernight\b|la nuit|ночью", lower))
        action_mode = "lend" if is_lend else "borrow"
        return GoalIntent(
            goal_id="borrow_power",
            raw_text=raw,
            target=action_mode,
            language=lang,
            params={"mode": action_mode, "enable": not is_off, "night_only": is_night},
            end_state=f"Power sharing ({action_mode}) is updated safely with encryption and instant pause",
            required_capabilities=["power_sharing_ready"],
            ready_title="Power sharing updated.",
            ready_primary_label="Done",
            ready_secondary_label="Limits",
        )
    # 0a4. Pick Up Where I Left Off / Session Resume (EN / FR / RU)
    if re.search(
        r"(?:pick up where i left off|what was i doing|reopen (?:the )?(?:stuff|tabs|files|session) from|" 
        r"resume (?:my )?(?:last |previous )?session|pause session recording|forget (?:my )?sessions?|" 
        r"reprendre l[àa] o[ùu] j'en [ée]tais|qu'est-ce que je faisais|rouvrir (?:ma |la )?session|" 
        r"mettre en pause l'enregistrement de session|" 
        r"продолжить с того места|что я делал|открой (?:мою )?сессию|приостановить запись сессий)",
        lower,
    ):
        if re.search(r"pause|mettre en pause|приостановить", lower):
            action_mode = "pause"
        elif re.search(r"forget|oublie|забудь", lower):
            action_mode = "forget"
        elif re.search(r"what was i doing|qu'est-ce que je faisais|что я делал", lower):
            action_mode = "query"
        else:
            action_mode = "restore"
        return GoalIntent(
            goal_id="resume_session",
            raw_text=raw,
            target=action_mode,
            language=lang,
            params={"mode": action_mode, "query": raw},
            end_state=f"Session resume ({action_mode}) completed safely",
            required_capabilities=["resume_session_ready"],
            ready_title="Session context ready.",
            ready_primary_label="Done",
            ready_secondary_label="Sessions",
        )
    # 0a5. Weeks Offline, Then Catch Up (EN / FR / RU)
    return None


def _parse_media_and_archive_intent(raw: str, lower: str, lang: str) -> GoalIntent | None:
    if re.search(
        r"(?:(?:going|heading)\s+(?:offline|away|to\s+\w+)\s+for\s+\d+|prepare for offline|offline readiness|catch up (?:now|updates)|"
        r"i have \d+\s*(?:gb|mb) this week|data budget|(?:local|offline) lan|"
        r"pars\s+(?:en\s+\w+|hors\s+ligne)\s+pour\s+\d+|pr[ée]parer le mode hors ligne|rattraper les mises [àa] jour|j'ai \d+\s*(?:go|gb|mo) cette semaine|"
        r"ухожу\s+в\s+\S+\s+на\s+\d+|подготовиться к офлайну|догнать обновления|у меня \d+\s*(?:гб|gb|мб) на неделю)",
        lower,
    ):
        if re.search(r"catch up|rattraper|догнать", lower):
            action_mode = "catchup"
        elif re.search(r"budget|\d+\s*(?:gb|go|mb|mo|гб|мб)", lower):
            action_mode = "budget"
        else:
            action_mode = "prepare"
        m_wk = re.search(r"(\d+)\s*(?:weeks?|semaines?|недел)", lower)
        days = int(m_wk.group(1)) * 7 if m_wk else 42
        m_gb = re.search(r"(\d+)\s*(?:gb|go|гб)", lower)
        budget_mb = float(m_gb.group(1)) * 1024.0 if m_gb else 2048.0
        return GoalIntent(
            goal_id="offline_catchup",
            raw_text=raw,
            target=action_mode,
            language=lang,
            params={"mode": action_mode, "days": days, "budget_mb": budget_mb},
            end_state=f"Offline readiness / catch-up ({action_mode}) configured safely",
            required_capabilities=["offline_catchup_ready"],
            ready_title="Offline & catch-up plan ready.",
            ready_primary_label="Done",
            ready_secondary_label="Queue",
        )
    # 0a6. Weekly Privacy Receipt & Kill Switch (EN / FR / RU)
    if re.search(
        r"(?:what did my pc share|privacy receipt|verify (?:my )?privacy|prove my privacy on ants|ants privacy proof|ants kill switch|" 
        r"qu'est-ce que mon pc a partag[ée]|re[çc]u de confidentialit[ée]|prouve ma vie priv[ée]e sur ants|coupe-circuit ants|" 
        r"что мой пк отправил|квитанция приватности|проверить приватность|докажи мою приватность в ants|рубильник ants)",
        lower,
    ):
        if re.search(r"kill switch|coupe-circuit|рубильник", lower):
            action_mode = "kill_switch"
        elif re.search(r"prove my privacy|ants privacy proof|prouve ma vie priv|докажи мою приватность", lower):
            action_mode = "ants_proof"
        elif re.search(r"verify|v[ée]rifier|проверить", lower):
            action_mode = "verify"
        else:
            action_mode = "receipt"
        return GoalIntent(
            goal_id="privacy_receipt",
            raw_text=raw,
            target=action_mode,
            language=lang,
            params={"mode": action_mode},
            end_state=f"Verifiable Privacy Receipt ({action_mode}) completed",
            required_capabilities=["privacy_receipt_ready"],
            ready_title="Privacy receipt ready.",
            ready_primary_label="Done",
            ready_secondary_label="Export HTML",
        )
    # 0a7. Week-One Learning / Personal Shortcuts (EN / FR / RU)
    if re.search(
        r"(?:what do you know about me|forget what you learned|reset my profile|\bthe usual\b|\bmy [a-z0-9_-]+ stuff\b|"
        r"qu'est-ce que tu sais sur moi|oublie ce que tu as appris|comme d'habitude|" 
        r"что ты знаешь обо мне|забудь что ты выучил|как обычно)",
        lower,
    ):
        if re.search(r"reset|réinitialiser|сброс", lower):
            action_mode = "reset"
        elif re.search(r"forget|oublie|забудь", lower):
            action_mode = "forget"
        elif re.search(r"what do you know|qu'est-ce que tu sais|что ты знаешь", lower):
            action_mode = "show"
        else:
            action_mode = "shortcut"
        return GoalIntent(
            goal_id="personal_me",
            raw_text=raw,
            target=action_mode,
            language=lang,
            params={"mode": action_mode, "phrase": raw},
            end_state=f"Personal model action ({action_mode}) completed locally",
            required_capabilities=["personal_me_ready"],
            ready_title="Personal model updated.",
            ready_primary_label="Done",
            ready_secondary_label="What you know",
        )
    # 0b. Convert video to mp4 / mkv / webm (EN / FR / RU)
    m_conv = re.search(
        r"\b(?:convert|convertis|convertir|конвертируй|перекодируй)\b.*?\b(?:to|en|в)\s+(mp4|mkv|webm)\b",
        lower,
    )
    if m_conv:
        fmt = m_conv.group(1).lower()
        m_vf = FILE_EXT_RE.search(raw)
        src = m_vf.group(1) if m_vf else "video"
        dst = str(Path(src).with_suffix(f".{fmt}")) if m_vf else f"output.{fmt}"
        return GoalIntent(
            goal_id="convert_video",
            raw_text=raw,
            target=src,
            language=lang,
            params={"source": src, "output": dst, "format": fmt},
            end_state=f"'{src}' is converted to '{dst}'",
            required_capabilities=["video_converter", "video_convert"],
            ready_title=f"Converted {Path(src).name} to {Path(dst).name}.",
            ready_primary_label="Done",
            ready_secondary_label="Open folder",
        )

    # 0c. Unpack / extract .7z / .rar archive (EN / FR / RU)
    m_unp = re.search(r"\b(?:unpack|extract|unarchive|décompresse|extrais|распакуй)\b", lower)
    m_af = FILE_EXT_RE.search(raw)
    if m_unp and m_af and m_af.group(1).lower().endswith((".7z", ".rar")):
        src = m_af.group(1)
        out_dir = str(Path(src).with_suffix("")) + "_extracted"
        return GoalIntent(
            goal_id="unpack_archive",
            raw_text=raw,
            target=src,
            language=lang,
            params={"archive": src, "output_dir": out_dir},
            end_state=f"'{src}' is unpacked into '{out_dir}'",
            required_capabilities=["archive_extractor", "archive_unpack"],
            ready_title=f"Unpacked {Path(src).name}.",
            ready_primary_label="Done",
            ready_secondary_label="Open folder",
        )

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

    return None


def _parse_desktop_and_comms_intent(raw: str, lower: str, lang: str) -> GoalIntent | None:
    # 1.5. Hardware Autopilot goals: Wi-Fi, GPU for games, Bluetooth/webcam/drivers (EN / FR / RU)
    if re.search(
        r"\b(?:(?:my\s+)?(?:wi-?fi)\s+(?:doesn'?t|does\s+not|won'?t)\s+work|fix\s+(?:my\s+)?wi-?fi|wi-?fi\s+(?:not\s+connecting|driver|firmware)"
        r"|mon\s+wi-?fi\s+ne\s+marche\s+pas|r[eé]pare(?:r)?\s+(?:mon\s+|le\s+)?wi-?fi"
        r"|не\s+работает\s+(?:wi-?fi|вайфай)|почини(?:ть)?\s+(?:wi-?fi|вайфай))\b",
        lower,
    ):
        ready_map = {
            "en": "Your Wi-Fi check and fix are done.",
            "fr": "Ton Wi-Fi a été diagnostiqué et réparé.",
            "ru": "Диагностика и настройка Wi-Fi завершены.",
        }
        return GoalIntent(
            goal_id="fix_wifi",
            raw_text=raw,
            target="wifi",
            language=lang,
            params={"subsystem": "wifi"},
            end_state="Wi-Fi radio is unblocked, firmware is installed, and network is ready",
            required_capabilities=["hw_wifi_ready"],
            ready_title=ready_map.get(lang, ready_map["en"]),
            ready_primary_label="Done",
            ready_secondary_label="Later",
        )

    if re.search(
        r"\b(?:make\s+games\s+run\s+on\s+(?:my\s+)?gpu|(?:install|fix|setup|enable)\s+(?:my\s+)?(?:gpu|nvidia|amd|graphics)\s*(?:driver|drivers|acceleration)?"
        r"|active(?:r)?\s+(?:ma\s+)?carte\s+graphique|installe(?:r)?\s+(?:le\s+)?pilote\s+(?:gpu|nvidia|graphique)"
        r"|настрой(?:ть)?\s+видеокарту|установи(?:ть)?\s+драйвер\s+(?:видеокарты|gpu|nvidia))\b",
        lower,
    ):
        ready_map = {
            "en": "Your GPU driver and Vulkan acceleration are ready for games.",
            "fr": "Ton pilote GPU et l'accélération Vulkan sont prêts pour les jeux.",
            "ru": "Драйвер видеокарты и ускорение Vulkan готовы для игр.",
        }
        return GoalIntent(
            goal_id="fix_gpu",
            raw_text=raw,
            target="gpu",
            language=lang,
            params={"subsystem": "gpu"},
            end_state="GPU driver, Vulkan/OpenGL acceleration, and hybrid offload (if applicable) are ready",
            required_capabilities=["gpu_driver", "hw_gpu_ready"],
            ready_title=ready_map.get(lang, ready_map["en"]),
            ready_primary_label="Done",
            ready_secondary_label="Later",
        )

    if re.search(
        r"\b(?:fix\s+(?:my\s+)?(?:bluetooth|webcam|camera\s+driver|hardware\s+drivers?)|install\s+missing\s+drivers?"
        r"|r[eé]pare(?:r)?\s+(?:mon\s+|ma\s+)?(?:bluetooth|webcam|pilotes?)"
        r"|почини(?:ть)?\s+(?:блютуз|bluetooth|веб-?камеру)|установи(?:ть)?\s+недостающие\s+драйверы)\b",
        lower,
    ):
        sub = "bluetooth" if ("bluetooth" in lower or "блютуз" in lower) else ("webcam" if ("webcam" in lower or "камер" in lower) else "all")
        ready_map = {
            "en": "Hardware autopilot checked and fixed your device drivers.",
            "fr": "L'autopilote matériel a vérifié et corrigé tes pilotes.",
            "ru": "Автопилот оборудования проверил и настроил драйверы.",
        }
        return GoalIntent(
            goal_id="fix_hardware",
            raw_text=raw,
            target=sub,
            language=lang,
            params={"subsystem": sub},
            end_state="Detected hardware devices have working drivers and firmware",
            required_capabilities=["hw_peripheral_ready"],
            ready_title=ready_map.get(lang, ready_map["en"]),
            ready_primary_label="Done",
            ready_secondary_label="Later",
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

    # 3.5. Generic composable tool graph & multi-step goals (runs before URL/file fallbacks
    return None


def _parse_web_play_and_file_intent(raw: str, lower: str, lang: str) -> GoalIntent | None:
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
            r"chanson|musique|écouter|песн\w*|музык\w*|трек\w*|послушать)\b",
            lower,
        )
        or any(ext in lower for ext in AUDIO_EXTS)
    )
    is_emulator_req = bool(re.search(r"\b(emulator|emulateur|émulateur|эмулятор)\b", lower))
    game_cue = (not is_emulator_req) and bool(
        re.search(
            r"\b(game|steam|gog|epic|heroic|lutris|battle\.net|proton|jouer\s+à|поиграть\s+в|играть\s+в)\b",
            lower,
        )
    )

    m_play = re.search(
        r"(?:i\s+(?:wanna|want\s+to)\s+(?:play|run)|let'?s\s+play|play|launch\s+game|"
        r"listen\s+to|je\s+veux\s+(?:jouer\s+à|lancer)|jou(?:es?|tes?)|écouter|"
        r"хочу\s+(?:поиграть\s+в|запустить)|поиграть\s+в|играть\s+в)\s+(.+)",
        raw,
        re.I,
    )
    if m_play is None and music_cue:
        m_play = re.search(r"(?:mets|включи|поставь)\s+(.+)", raw, re.I)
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
                ready_title=("Tout est prêt. Tu veux jouer maintenant ?" if lang == "fr" else ("Всё готово. Хочешь поиграть сейчас?" if lang == "ru" else "Everything is ready. You wanna play now?")),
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
    # Guard: do not hijack transformation/analysis/processing requests that merely mention a filename.
    _TRANSFORM_VERBS = re.compile(
        r"\b(convert|extract|trim|cut|split|merge|combine|concat|compress|zip|unzip|unpack|"
        r"encrypt|decrypt|compare|diff|verify|checksum|hash|count|search|grep|find|rotate|"
        r"resize|shrink|strip|remove|normalize|louder|rename|translate|turn\s+.*\s+into|"
        r"tourne|convertis|extrais|compresse|décompresse|fusionne|traduis|chiffre|"
        r"конвертируй|извлеки|обрежь|склей|сделай\s+звук|распакуй|переведи|посчитай)\b",
        re.I,
    )
    m_edit = re.search(
        r"\b(?:edit|open|view|show|launch|run|ouvre|modifier|открой|редактируй)\s+(?:this\s+|the\s+|my\s+|ce\s+|этот\s+)?(.+)",
        raw,
        re.I,
    )
    m_file = FILE_EXT_RE.search(raw)
    bare_file = bool(m_file and len(raw.split()) <= 3)
    if (m_file and (m_edit or bare_file) and not _TRANSFORM_VERBS.search(lower)) or (
        m_edit and not _TRANSFORM_VERBS.search(lower) and re.search(r"\b(photo|image|document|pdf|docx|file|spreadsheet)\b", lower)
    ):
        target = m_file.group(1) if m_file else m_edit.group(1).strip().rstrip(".!?")  # type: ignore[union-attr]
        t_low = target.lower()
        if t_low.endswith(".docx"):
            caps = ["docx_viewer", "docx_open"]
        elif t_low.endswith(".pdf"):
            caps = ["pdf_viewer", "pdf_open"]
        else:
            caps = ["file_opener"]
        return GoalIntent(
            goal_id="open_file",
            raw_text=raw,
            target=target,
            language=lang,
            params={"file": target},
            end_state=f"'{target}' is open in a suitable app",
            required_capabilities=caps,
            ready_title=f"Opened {Path(target).name}.",
            ready_primary_label="Done",
            ready_secondary_label="Close",
        )

    return None


def parse_goal_intent(sentence: str) -> GoalIntent | None:
    """Turn a user sentence into a concrete GoalIntent, or None if not a goal."""
    raw = (sentence or "").strip()
    if not raw:
        return None
    lower = raw.lower()
    lang = _detect_lang(raw)
    for gate in (check_unsafe_goal, check_impossible_goal, check_ambiguous_goal):
        gated = gate(raw, lang)
        if gated is not None:
            return gated
    for parser in (
        _parse_system_and_impossible_intent,
        _parse_media_and_archive_intent,
        _parse_desktop_and_comms_intent,
    ):
        hit = parser(raw, lower, lang)
        if hit is not None:
            return hit
    generic = parse_generic_or_multistep_goal(raw, lang)
    if generic is not None:
        return generic
    return _parse_web_play_and_file_intent(raw, lower, lang)
