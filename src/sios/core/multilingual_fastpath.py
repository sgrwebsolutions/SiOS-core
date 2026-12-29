"""Multilingual EN/FR/RU fast-path rules for standard settings, storage, reminders, apps & chains (Upgrade 95 / ADR 0171).

Handles standard, textbook English/French/Russian commands deterministically in < 2 ms
without waking Ollama. Colloquial, indirect, or free-form phrasings fall through to
the local LLM planner (local_planner.py) with structured JSON output and repair-once.
"""

from __future__ import annotations

import re
import secrets
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from sios.security.guard import is_secret_path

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
    r"|check\s+(?:system\s+)?health\s+and\s+privacy|health\s+and\s+activity)\b"
    r"|\bne\s+pas\s+d[ée]ranger\b"
    r"|не\s+беспокоить)",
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
    r"|shift|transfer|sweep|build|alert|schedule|program|tone|adjust|change|sync|update|restart|play|stop)\b"
    r"|\b(?:cr[ée]e[rz]?|fais|faire|d[ée]place[rz]?|copie[rz]?|renomme[rz]?|supprime[rz]?"
    r"|efface[rz]?|restaure[rz]?|r[ée]cup[èe]re[rz]?|ouvre|ouvrir|lance[rz]?|ferme[rz]?"
    r"|rappelle[rz]?|mets|mettre|r[èe]gle[rz]?|coupe[rz]?|baisse[rz]?|monte[rz]?"
    r"|augmente[rz]?|diminue[rz]?|verrouille[rz]?|active[rz]?|d[ée]sactive[rz]?"
    r"|v[ée]rifie[rz]?|nettoie|nettoyer|organise[rz]?|sauvegarde[rz]?|[ée]teins|allume[rz]?"
    r"|trouve[rz]?|affiche[rz]?|range[rz]?|trie[rz]?|pr[ée]pare[rz]?|programme[rz]?|pr[ée]vien[st]?|pr[ée]venir|transf[èe]re[rz]?|change[rz]?)\b"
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
    r"(?:^(?:please\s+)?remind\s+me\s+(.+)"
    r"|^rappelle[- ]moi\s+(.+)"
    r"|^напомни(?:\s+мне)?\s+(.+))",
    re.IGNORECASE,
)

_OPEN_APP_SINGLE_RE = re.compile(
    r"(?:^(?:please\s+)?(?:open|launch)\s+(?:the\s+)?([a-zA-Z0-9 _-]{2,32}?)\s*(?:app|for\s+me|please)?\s*[.!?]*$"
    r"|^(?:ouvre|lance)\s+(?:l['’]|la\s+|le\s+)?([a-zA-ZÀ-ÿ0-9 _-]{2,32}?)\s*(?:s['’]il\s+te\s+pla[îi]t)?\s*[.!?]*$"
    r"|^(?:открой|запусти)\s+([а-яА-ЯёЁa-zA-Z0-9 _-]{2,32}?)(?:,\s*пожалуйста|\s+пожалуйста)?\s*[.!?]*$)",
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

    # 1. Explicit sequencer (then / puis / ensuite / затем / потом / -> / ;)
    seq_parts = [p.strip() for p in _SEQUENCER_SPLIT_RE.split(s) if p and p.strip()]
    if len(seq_parts) >= 2:
        verb_clauses = sum(1 for p in seq_parts if _ACTION_VERB_RE.search(p))
        if verb_clauses >= 2:
            return True

    # 2. Conjunction or comma separating >= 2 clauses that each contain an action verb
    conj_parts = [p.strip() for p in _CONJUNCTION_SPLIT_RE.split(s) if p and p.strip()]
    if len(conj_parts) >= 2:
        verb_clauses = sum(1 for p in conj_parts if _ACTION_VERB_RE.search(p))
        if verb_clauses >= 2:
            return True

    return False


def _canonical_folder(tok: str) -> str:
    low = tok.strip().strip("\"'.,!?").lower()
    return _FOLDER_NAME_MAP.get(low, tok.strip().strip("\"'.,!?"))


def _make_chain_plan(raw_text: str, steps: list[Any]) -> Any:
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
) -> dict[str, Any] | None:
    """Fast deterministic EN/FR/RU route for standard single-step commands.

    Returns a dict {reply, intent, tab, data} or None if unhandled.
    Never handles unsafe/secret requests or multi-step chains.
    """
    cleaned = (raw or "").strip()
    if not cleaned or has_unsafe_or_secret_tokens(cleaned) or is_multistep_request(cleaned):
        return None

    home = Path(home_dir) if home_dir is not None else Path.home()

    if _MUTE_RE.search(cleaned):
        unmute = bool(re.search(r"\b(?:remets|r[ée]active|unmute|turn\s+on)\b|включи\s+звук|верни\s+звук", cleaned, re.I))
        action_label = "unmute audio" if unmute else "mute audio"
        return {
            "reply": f"Ready to {action_label}. Nothing has been changed yet — say yes to apply, or adjust it in Comfort.",
            "intent": "setting_audio_preview",
            "tab": "comfort",
            "data": {"read_only": True, "mutated": False, "setting": "audio_mute", "value": not unmute},
        }

    if _VOLUME_RE.search(cleaned):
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

    if _BRIGHTNESS_RE.search(cleaned):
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

    if _WIFI_BT_RE.search(cleaned):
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
            usage = shutil.disk_usage(home if home.exists() else Path("/"))
            free_gb = round(usage.free / (1024 ** 3), 1)
            total_gb = round(usage.total / (1024 ** 3), 1)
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

    m_rem = _REMINDER_SINGLE_RE.match(cleaned)
    if m_rem:
        body = next((g for g in m_rem.groups() if g), "").strip()
        if body:
            from sios.core.task_chain import _parse_single_step, format_chain_plan_reply

            step, _ = _parse_single_step(f"remind me {body}", 1, home=home, ctx=None, last_folder=None)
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
                r"^(?:(?:the|my|le|la|les|mon|ma|mes)\s+)?(?:folder|directory|dossier|r[ée]pertoire|папку|папка|каталог)\s+",
                "",
                raw_target,
                flags=re.IGNORECASE,
            ).strip() or raw_target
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

    parts = re.split(
        r"\s*(?:,\s*(?:and\s+(?:also\s+)?|then\s+)?|\band\s+(?:also\s+|then\s+)?|\bet\s+(?:aussi\s+)?|\bи\s+(?:ещ[ёе]\s+)?)\s*",
        cleaned,
        flags=re.IGNORECASE,
    )
    clauses = [p.strip(" ,.;!?") for p in parts if p and len(p.strip(" ,.;!?")) >= 3]
    if len(clauses) < 2:
        return None

    steps = []
    last_folder: Path | None = None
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
    """Translate a standard EN/FR/RU clause into canonical English form for _parse_single_step."""
    c = clause.strip()
    if not c:
        return None

    # Create folder (standard EN / FR / RU)
    m_cf = re.search(
        r"(?:(?:create|make)\s+(?:a\s+)?(?:new\s+)?(?:folder|directory)\s+(?:called\s+|named\s+)?([A-Za-z0-9_-]{2,48})\s+(?:in|inside)\s+([A-Za-zÀ-ÿа-яА-ЯёЁ0-9_-]+)"
        r"|(?:cr[ée]e|cr[ée]er)\s+(?:un\s+)?(?:nouveau\s+)?(?:dossier|r[ée]pertoire)\s+(?:appel[ée]\s+|nomm[ée]\s+)?([A-Za-z0-9_-]{2,48})\s+(?:dans|en)\s+([A-Za-zÀ-ÿ0-9_-]+)"
        r"|(?:создай|сделай)\s+(?:новую\s+)?(?:папку|каталог)\s+([A-Za-zÀ-ÿа-яА-ЯёЁ0-9_-]{2,48})\s+в\s+([A-Za-zа-яА-ЯёЁ0-9_-]+))",
        c,
        re.IGNORECASE,
    )
    if m_cf:
        groups = [g for g in m_cf.groups() if g]
        if len(groups) >= 2:
            return f"create folder {groups[0]} in {_canonical_folder(groups[1])}"

    # Move files (standard EN / FR / RU)
    m_mv = re.search(
        r"(?:move\s+(?:all\s+)?(?:my\s+)?(pdfs?|photos?|images?|screenshots?|files?|documents?)\s+from\s+([A-Za-zÀ-ÿ0-9_-]+)\s+(?:there|into\s+it|to\s+it|into\s+([A-Za-z0-9_-]+)|to\s+([A-Za-z0-9_-]+))"
        r"|d[ée]place\s+(?:tous\s+)?(?:mes\s+|les\s+)?(?:fichiers\s+)?(pdfs?|photos?|images?|fichiers?)\s+(?:depuis|de)\s+([A-Za-zÀ-ÿ0-9_-]+)\s+(?:dedans|dans\s+([A-Za-z0-9_-]+))"
        r"|(?:перенеси|перемести)\s+(?:туда\s+)?(?:все\s+)?(?:мои\s+)?(pdfs?|фото|файлы|документы)\s+из\s+([A-Za-zа-яА-ЯёЁ0-9_-]+)(?:\s+(?:туда|в\s+([A-Za-z0-9_-]+)))?)",
        c,
        re.IGNORECASE,
    )
    if m_mv:
        groups = [g for g in m_mv.groups() if g]
        if len(groups) >= 2:
            what_raw = groups[0].lower()
            what_map = {"фото": "photos", "файлы": "files", "документы": "documents", "fichiers": "files"}
            what = what_map.get(what_raw, what_raw)
            src = _canonical_folder(groups[1])
            dst = _canonical_folder(groups[2]) if len(groups) >= 3 else "there"
            return f"move {what} from {src} {'there' if dst == 'there' else 'to ' + dst}"

    # Reminder (standard EN / FR / RU)
    m_rem = _REMINDER_SINGLE_RE.match(c)
    if m_rem:
        body = next((g for g in m_rem.groups() if g), "").strip()
        if body:
            return f"remind me {body}"

    # Standard setting clause -> chain_router_step
    if _FOCUS_RE.search(c) or _MUTE_RE.search(c) or _THEME_RE.search(c) or _WIFI_BT_RE.search(c):
        return c

    return None
