"""EN/FR/RU chat intents for family, guest and accessibility (ADR 0062)."""

from __future__ import annotations

import re
from typing import Any

from sios.accessibility.settings import load_settings, save_settings
from sios.family.guest import GuestSession
from sios.family.kid import KidControls
from sios.family.profiles import FamilyStore, generate_pin

_ADD = re.compile(
    r"(?:add|create)\s+(?:my\s+)?(?:son|daughter|child|kid)?\s*([A-Za-zÀ-ÿ]{2,30})"
    r"|(?:ajoute|ajouter)\s+(?:mon\s+fils|ma\s+fille)?\s*([A-Za-zÀ-ÿ]{2,30})"
    r"|(?:добавь|добавить)\s+(?:сына|дочь)?\s*([A-Za-zÀ-ÿА-Яа-яЁё]{2,30})",
    re.I,
)
_SWITCH = re.compile(
    r"(?:it's|it is|this is|i am|i'm)\s+([A-Za-zÀ-ÿ]{2,30})"
    r"|(?:c'est|je suis)\s+([A-Za-zÀ-ÿ]{2,30})"
    r"|(?:это|я)\s+([A-Za-zÀ-ÿА-Яа-яЁё]{2,30})",
    re.I,
)


def handle_family_text(text: str, *, pin: str | None = None, create_unix_users: bool = False) -> dict[str, Any] | None:
    raw = (text or "").strip()
    lower = raw.lower().rstrip(".!?")
    if not lower:
        return None
    store = FamilyStore(create_unix_users=create_unix_users)

    if lower in {"guest mode", "start guest", "mode invité", "гостевой режим"}:
        info = GuestSession(create_unix_users=create_unix_users).start()
        return {"ok": True, "message": "Guest mode is on. This session is fresh and will be wiped when it ends.", "guest": info}
    if lower in {"end guest", "exit guest", "quitter le mode invité", "выйти из гостевого режима"}:
        return GuestSession(create_unix_users=create_unix_users).end()

    m = _ADD.search(raw)
    if m and any(k in lower for k in ("add", "create", "ajoute", "ajouter", "добав")) and any(k in lower for k in ("son", "daughter", "child", "kid", "profile", "fils", "fille", "profil", "сын", "дочь", "профил")):
        name = next(g for g in m.groups() if g)
        if name.lower() in {"my", "son", "profile"}:
            return None
        role = "kid" if any(k in lower for k in ("son", "daughter", "child", "kid", "fils", "fille", "сын", "дочь")) else "member"
        generated = None
        if not pin:
            generated = generate_pin()
            pin = generated
        try:
            profile = store.add_profile(name, pin, role=role)
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        if generated:
            note = f" Their PIN is {generated}. It is shown once. You can change it from the phone."
        else:
            note = ""
        return {"ok": True, "message": f"Added {profile.name}. Their files and settings stay separate.{note}", "profile": profile.name, "role": role, "pin_shown_once": generated}

    m = _SWITCH.search(raw)
    if m and (lower.startswith("it's") or lower.startswith("it is") or lower.startswith("this is") or lower.startswith("c'est") or lower.startswith("это")):
        name = next(g for g in m.groups() if g)
        if store.get(name) is None:
            return None
        return store.request_switch(name)

    set_pin = re.search(r"(?:set|change)\s+([A-Za-zÀ-ÿ]{2,30})(?:'s)?\s+pin\s+(?:to\s+)?(\S+)", raw, re.I)
    if set_pin:
        return store.set_pin(set_pin.group(1), set_pin.group(2))

    if lower.startswith("pin ") or lower.startswith("code ") or lower.startswith("пин "):
        secret = raw.split(None, 1)[1] if " " in raw else ""
        return store.confirm_switch(secret)

    if any(k in lower for k in ("install", "buy", "purchase", "acheter", "installer", "купить", "установить")) and any(k in lower for k in ("ask dad", "ask my dad", "parent approval", "demande à papa", "спроси папу")):
        kind = "purchase" if any(k in lower for k in ("buy", "purchase", "acheter", "купить")) else "install"
        child = "Leo"
        mchild = re.search(r"\b([A-Za-zÀ-ÿ]{2,30})\b", raw)
        for prof in store.list_profiles():
            if prof.name.lower() in lower:
                child = prof.name
        result = KidControls().request_parent_approval(child, kind, raw)
        return {"ok": True, "message": result["child_message"], **result}

    if "screen time" in lower or "temps d'écran" in lower or "экранное время" in lower:
        mins = re.search(r"(\d{1,3})", lower)
        name = re.search(r"(?:for|pour|для)\s+([A-Za-zÀ-ÿА-Яа-яЁё]{2,30})", raw, re.I)
        if mins and name:
            return KidControls().set_screen_time(name.group(1), int(mins.group(1)))

    updates: dict[str, Any] = {}
    if any(k in lower for k in ("large text", "gros texte", "крупный текст")):
        updates["large_text"] = "off" not in lower and "désactiv" not in lower
    if any(k in lower for k in ("high contrast", "contraste élevé", "высокий контраст", "высокая контрастность")):
        updates["high_contrast"] = True
    if any(k in lower for k in ("reduced motion", "réduire les animations", "меньше анимации")):
        updates["reduced_motion"] = True
    if any(k in lower for k in ("dyslexia", "dyslexie", "дислекс")):
        updates["dyslexia_font"] = True
    if any(k in lower for k in ("slow speech", "parole lente", "медленная речь")):
        updates["slow_speech"] = True
        updates["endpoint_ms"] = 1500
    if any(k in lower for k in ("captions", "sous-titres", "субтитры")):
        updates["captions"] = True
    if updates:
        saved = save_settings({**load_settings(), **updates})
        return {"ok": True, "message": "Accessibility settings updated.", "settings": saved}
    return None
