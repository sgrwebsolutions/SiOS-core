"""Plain-English Voice, Comfort & Accessibility Studio + Spoken Daily Brief (ADR 0132).

100%-local, privacy-first comfort and accessibility profile manager plus a calm
Spoken Daily Brief synthesizer stored in SIOS_HOME/voice_comfort.json (0o600).

Security & Engineering Invariants:
- Zero sudo, zero shell=True, zero eval/exec, zero external network calls.
- Lightweight voice-engine readiness detection via shutil.which and
  importlib.util.find_spec (no heavy ML/audio imports).
- Strict validation of preset names and profile fields.
- Preview-first, single-use 15-minute confirm_token required for applying updates.
- Every applied change snapshots the prior profile for 100% reversible undo,
  wired as the 20th subsystem in the unified Rewind Hub.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import re
import secrets
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STORE_FILENAME = "voice_comfort.json"
TOKEN_TTL_SECONDS = 900
MAX_UNDO_RECORDS = 20
MAX_PENDING_TOKENS = 10

MIN_SPEECH_SPEED = 0.75
MAX_SPEECH_SPEED = 1.35

VALID_VOICE_PERSONAS: tuple[str, ...] = (
    "male_warm_deep",
    "female_warm",
    "muted",
)

VALID_TEXT_SCALES: tuple[str, ...] = (
    "normal",
    "large",
    "extra_large",
)

DEFAULT_COMFORT_PROFILE: dict[str, Any] = {
    "voice_persona": "male_warm_deep",
    "speech_speed": 0.95,
    "text_scale": "normal",
    "reduced_motion": False,
    "high_contrast": False,
    "auto_speak_replies": False,
    "quiet_hours_respect": True,
}

COMFORT_PRESETS: dict[str, dict[str, Any]] = {
    "default": {
        "id": "default",
        "label": "Default Calm",
        "description": "Balanced warm deep voice, normal text size, gentle motion, and Focus-aware quiet hours.",
        "profile": {
            "voice_persona": "male_warm_deep",
            "speech_speed": 0.95,
            "text_scale": "normal",
            "reduced_motion": False,
            "high_contrast": False,
            "auto_speak_replies": False,
            "quiet_hours_respect": True,
        },
    },
    "calm_reading": {
        "id": "calm_reading",
        "label": "Calm Reading",
        "description": "Larger text, still zero-animation screen, and muted voice so you can read without distraction.",
        "profile": {
            "voice_persona": "muted",
            "speech_speed": 0.95,
            "text_scale": "large",
            "reduced_motion": True,
            "high_contrast": False,
            "auto_speak_replies": False,
            "quiet_hours_respect": True,
        },
    },
    "low_vision": {
        "id": "low_vision",
        "label": "Low Vision & High Clarity",
        "description": "Extra-large text, high contrast, reduced motion, and a warm spoken voice at a clear pace.",
        "profile": {
            "voice_persona": "female_warm",
            "speech_speed": 0.88,
            "text_scale": "extra_large",
            "reduced_motion": True,
            "high_contrast": True,
            "auto_speak_replies": True,
            "quiet_hours_respect": True,
        },
    },
    "weak_pc_still": {
        "id": "weak_pc_still",
        "label": "Weak-PC Still Mode",
        "description": "Turns off interface animations for snappy responsiveness on older or low-RAM computers.",
        "profile": {
            "voice_persona": "male_warm_deep",
            "speech_speed": 0.95,
            "text_scale": "normal",
            "reduced_motion": True,
            "high_contrast": False,
            "auto_speak_replies": False,
            "quiet_hours_respect": True,
        },
    },
    "voice_first": {
        "id": "voice_first",
        "label": "Voice-First Companion",
        "description": "Warm female voice at a relaxed pace with automatic spoken replies and comfortable large text.",
        "profile": {
            "voice_persona": "female_warm",
            "speech_speed": 0.88,
            "text_scale": "large",
            "reduced_motion": False,
            "high_contrast": False,
            "auto_speak_replies": True,
            "quiet_hours_respect": True,
        },
    },
}

_ALLOWED_FIELDS: frozenset[str] = frozenset(DEFAULT_COMFORT_PROFILE.keys())
_BOOL_FIELDS: frozenset[str] = frozenset(
    {"reduced_motion", "high_contrast", "auto_speak_replies", "quiet_hours_respect"}
)

_PERSONA_LABELS: dict[str, str] = {
    "male_warm_deep": "Warm Deep Male",
    "female_warm": "Warm Female",
    "muted": "Muted (Text Only)",
}

_TEXT_SCALE_LABELS: dict[str, str] = {
    "normal": "Normal",
    "large": "Large",
    "extra_large": "Extra Large",
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_home(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home).expanduser().resolve()
    env_home = os.environ.get("SIOS_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    from sios.paths import sios_home as default_sios_home

    return default_sios_home().resolve()


def _store_path(base: Path) -> Path:
    return base / STORE_FILENAME


def _is_within(child: Path, parent: Path) -> bool:
    try:
        real_parent = Path(os.path.realpath(str(parent)))
        real_child = Path(os.path.realpath(str(child)))
        real_child.relative_to(real_parent)
        return True
    except ValueError:
        return False


def _atomic_write_json(path: Path, payload: dict[str, Any], base: Path) -> None:
    base.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.is_symlink():
        raise ValueError("Refusing to write through a symlinked store file.")
    if not _is_within(path.parent, base):
        raise ValueError("Store path escapes SIOS_HOME.")
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _sanitize_profile(raw: Any) -> dict[str, Any]:
    out = dict(DEFAULT_COMFORT_PROFILE)
    if not isinstance(raw, dict):
        return out
    persona = str(raw.get("voice_persona") or "").strip()
    if persona in VALID_VOICE_PERSONAS:
        out["voice_persona"] = persona
    speed_raw = raw.get("speech_speed")
    if isinstance(speed_raw, (int, float)) and not isinstance(speed_raw, bool):
        fval = float(speed_raw)
        if math.isfinite(fval):
            clamped = max(MIN_SPEECH_SPEED, min(MAX_SPEECH_SPEED, round(fval, 2)))
            out["speech_speed"] = clamped
    scale = str(raw.get("text_scale") or "").strip()
    if scale in VALID_TEXT_SCALES:
        out["text_scale"] = scale
    for key in _BOOL_FIELDS:
        if isinstance(raw.get(key), bool):
            out[key] = raw[key]
    return out


def _default_store() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "profile": dict(DEFAULT_COMFORT_PROFILE),
        "pending_tokens": {},
        "undo_records": [],
        "updated_at": "",
    }


def _load_store(base: Path) -> dict[str, Any]:
    path = _store_path(base)
    if not path.exists() or path.is_symlink():
        return _default_store()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _default_store()
    if not isinstance(raw, dict):
        return _default_store()
    store = _default_store()
    store["profile"] = _sanitize_profile(raw.get("profile"))
    if isinstance(raw.get("pending_tokens"), dict):
        store["pending_tokens"] = dict(raw["pending_tokens"])
    if isinstance(raw.get("undo_records"), list):
        store["undo_records"] = [
            item for item in raw["undo_records"] if isinstance(item, dict)
        ][-MAX_UNDO_RECORDS:]
    store["updated_at"] = str(raw.get("updated_at") or "")
    return store


def _prune_pending_tokens(tokens: dict[str, Any], now: float) -> dict[str, Any]:
    kept: list[tuple[str, dict[str, Any]]] = []
    for tok, info in tokens.items():
        if not isinstance(info, dict):
            continue
        exp = float(info.get("expires_at") or 0.0)
        if exp > now:
            kept.append((str(tok), info))
    kept.sort(key=lambda pair: float(pair[1].get("created_at") or 0.0))
    return dict(kept[-MAX_PENDING_TOKENS:])


def _profile_digest(profile: dict[str, Any]) -> str:
    canonical = json.dumps(profile, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:24]


def _detect_matching_preset(profile: dict[str, Any]) -> str:
    for pid, meta in COMFORT_PRESETS.items():
        if meta["profile"] == profile:
            return pid
    return "custom"


def _detect_voice_engines() -> dict[str, Any]:
    piper_path = shutil.which("piper")
    piper_ok = bool(piper_path)
    try:
        whisper_ok = importlib.util.find_spec("faster_whisper") is not None
    except (ImportError, ValueError):
        whisper_ok = False
    speech_ready = piper_ok or whisper_ok
    if piper_ok and whisper_ok:
        summary = "Local Piper speech and Faster-Whisper listening are both ready."
    elif piper_ok:
        summary = "Local Piper speech is ready; Faster-Whisper listening is optional."
    elif whisper_ok:
        summary = "Local Faster-Whisper listening is ready; Piper voice output can be added anytime."
    else:
        summary = "Text-first calm mode is active; install local Piper or Faster-Whisper anytime for offline voice."
    return {
        "piper_available": piper_ok,
        "piper_path": piper_path or "",
        "faster_whisper_available": whisper_ok,
        "speech_ready": speech_ready,
        "summary": summary,
    }


def _read_focus_quiet_state(base: Path) -> dict[str, Any]:
    try:
        from sios.core.focus_shield import get_focus_status

        st = get_focus_status(sios_home=base)
        active = bool(st.get("active"))
        return {
            "active": active,
            "preset": str(st.get("preset") or "") if active else "",
            "remaining_human": str(st.get("remaining_human") or "") if active else "",
        }
    except Exception:
        return {"active": False, "preset": "", "remaining_human": ""}


def _validate_update_inputs(
    current: dict[str, Any],
    changes: dict[str, Any] | None,
    preset: str | None,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    target = dict(current)
    applied_preset: str | None = None

    if preset is not None and str(preset).strip() != "":
        pid = str(preset).strip().lower()
        if pid not in COMFORT_PRESETS:
            valid_list = ", ".join(sorted(COMFORT_PRESETS.keys()))
            return None, None, f"Unknown comfort preset '{preset}'. Choose one of: {valid_list}."
        target.update(COMFORT_PRESETS[pid]["profile"])
        applied_preset = pid

    if changes is not None:
        if not isinstance(changes, dict):
            return None, None, "Comfort changes must be a JSON object of setting names and values."
        for key, value in changes.items():
            if key not in _ALLOWED_FIELDS:
                return None, None, f"Unsupported comfort setting '{key}'."
            if key == "voice_persona":
                val = str(value).strip()
                if val not in VALID_VOICE_PERSONAS:
                    return (
                        None,
                        None,
                        f"Invalid voice_persona '{value}'. Choose one of: {', '.join(VALID_VOICE_PERSONAS)}.",
                    )
                target["voice_persona"] = val
            elif key == "speech_speed":
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    return None, None, "speech_speed must be a number between 0.75 and 1.35."
                fval = float(value)
                if not math.isfinite(fval):
                    return None, None, "speech_speed must be a finite number."
                target["speech_speed"] = max(
                    MIN_SPEECH_SPEED, min(MAX_SPEECH_SPEED, round(fval, 2))
                )
            elif key == "text_scale":
                val = str(value).strip()
                if val not in VALID_TEXT_SCALES:
                    return (
                        None,
                        None,
                        f"Invalid text_scale '{value}'. Choose one of: {', '.join(VALID_TEXT_SCALES)}.",
                    )
                target["text_scale"] = val
            elif key in _BOOL_FIELDS:
                if not isinstance(value, bool):
                    return None, None, f"Setting '{key}' must be true or false."
                target[key] = value

    return target, applied_preset, None


def _compute_diff(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    diff: list[dict[str, Any]] = []
    for key in sorted(_ALLOWED_FIELDS):
        if before.get(key) != after.get(key):
            diff.append({"field": key, "before": before.get(key), "after": after.get(key)})
    return diff


def _summarize_profile(profile: dict[str, Any], active_preset: str) -> str:
    persona = _PERSONA_LABELS.get(profile["voice_persona"], profile["voice_persona"])
    scale = _TEXT_SCALE_LABELS.get(profile["text_scale"], profile["text_scale"])
    flags: list[str] = []
    if profile["reduced_motion"]:
        flags.append("reduced motion")
    if profile["high_contrast"]:
        flags.append("high contrast")
    if profile["auto_speak_replies"]:
        flags.append("auto-speak on")
    if profile["quiet_hours_respect"]:
        flags.append("respects Focus Shield")
    flag_text = ", ".join(flags) if flags else "standard display"
    return (
        f"Comfort profile ({active_preset}): {persona} voice at {profile['speech_speed']}x, "
        f"{scale} text, {flag_text}."
    )


def get_voice_comfort_profile(sios_home: Path | str | None = None) -> dict[str, Any]:
    """Return the validated local voice, comfort, and accessibility profile."""
    base = _resolve_home(sios_home)
    store = _load_store(base)
    profile = _sanitize_profile(store.get("profile"))
    active_preset = _detect_matching_preset(profile)
    focus_quiet = _read_focus_quiet_state(base)
    quiet_active = bool(focus_quiet["active"] and profile["quiet_hours_respect"])
    focus_quiet["quiet_hours_active"] = quiet_active
    voice_engines = _detect_voice_engines()
    reversible = [
        r for r in store.get("undo_records", []) if isinstance(r, dict) and not r.get("undone")
    ]
    latest_undo_id = str(reversible[-1].get("undo_id") or "") if reversible else ""

    presets_list = [
        {
            "id": meta["id"],
            "label": meta["label"],
            "description": meta["description"],
            "profile": dict(meta["profile"]),
        }
        for meta in COMFORT_PRESETS.values()
    ]
    return {
        "ok": True,
        "profile": profile,
        "active_preset": active_preset,
        "presets": presets_list,
        "focus_quiet": focus_quiet,
        "voice_engines": voice_engines,
        "undo_available": bool(reversible),
        "undo_count": len(reversible),
        "latest_undo_id": latest_undo_id,
        "plain_summary": _summarize_profile(profile, active_preset),
    }


def _clean_spoken_prose(text: str) -> str:
    """Strip markdown, code backticks, and symbols so text reads cleanly aloud."""
    cleaned = str(text or "")
    cleaned = cleaned.replace("`", "")
    cleaned = re.sub(r"\*\*|__|~~|#+\s*", "", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
    cleaned = re.sub(r"[*_~<>|{}\[\]]", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def build_spoken_brief(sios_home: Path | str | None = None) -> dict[str, Any]:
    """Synthesize a calm 3-4 sentence Spoken Daily Brief from live local signals."""
    base = _resolve_home(sios_home)
    profile_info = get_voice_comfort_profile(sios_home=base)
    profile = profile_info["profile"]
    focus_quiet = profile_info["focus_quiet"]

    resume_sentence = "You have a fresh slate ready whenever you want to start your next task."
    resume_goal = ""
    try:
        from sios.core.session_continuity import get_resume_brief

        rb = get_resume_brief(sios_home=base)
        latest = (rb.get("latest") or rb.get("latest_moment")) if isinstance(rb, dict) else None
        if isinstance(latest, dict):
            goal = _clean_spoken_prose(str(latest.get("label") or latest.get("goal") or latest.get("note") or ""))
            if goal:
                resume_goal = goal
                resume_sentence = f"Your last saved moment is {goal}, ready to pick right back up."
    except Exception:
        pass

    focus_active = bool(focus_quiet.get("active"))
    if focus_active:
        rem = _clean_spoken_prose(str(focus_quiet.get("remaining_human") or ""))
        if rem:
            focus_sentence = f"Focus Shield is currently active with {rem} remaining so distractions stay quiet."
        else:
            focus_sentence = "Focus Shield is currently active so notifications stay quiet."
    else:
        focus_sentence = "Focus Shield is off right now, and you can start a quiet session anytime."

    open_notes = 0
    pinned_notes = 0
    try:
        from sios.core.quick_notes import list_notes

        notes_res = list_notes(sios_home=base)
        if isinstance(notes_res, dict):
            open_notes = int(notes_res.get("open_count") or 0)
            pinned_notes = int(notes_res.get("pinned_count") or 0)
    except Exception:
        pass

    if pinned_notes > 0:
        notes_sentence = f"You have {open_notes} open notes, including {pinned_notes} pinned reminders waiting for you."
    elif open_notes > 0:
        notes_sentence = f"You have {open_notes} open notes saved locally."
    else:
        notes_sentence = "Your notes list is clear and calm."

    health_ok = True
    health_sentence = "Your local system health and privacy settings look steady."
    try:
        from sios.core.self_repair import diagnose_self_repair

        diag = diagnose_self_repair(sios_home=base)
        if isinstance(diag, dict):
            issues = int(diag.get("issues_found") or 0)
            if issues == 0:
                health_ok = True
                health_sentence = "All local system checks look healthy and ready for the day."
            else:
                health_ok = False
                health_sentence = (
                    f"Local self-repair spotted {issues} gentle housekeeping item"
                    f"{'s' if issues != 1 else ''} you can review whenever convenient."
                )
    except Exception:
        pass

    sentences = [
        _clean_spoken_prose(s)
        for s in (resume_sentence, focus_sentence, notes_sentence, health_sentence)
        if s
    ]
    spoken_text = " ".join(sentences)

    if profile["voice_persona"] == "muted":
        should_speak = False
        quiet_reason = "Voice persona is muted"
    elif profile["quiet_hours_respect"] and focus_active:
        should_speak = False
        quiet_reason = "Focus Shield is active"
    else:
        should_speak = True
        quiet_reason = ""

    return {
        "ok": True,
        "spoken_text": spoken_text,
        "sentence_count": len(sentences),
        "voice_persona": profile["voice_persona"],
        "speech_speed": profile["speech_speed"],
        "should_speak_aloud": should_speak,
        "quiet_reason": quiet_reason,
        "focus_active": focus_active,
        "signals": {
            "resume_goal": resume_goal,
            "focus_active": focus_active,
            "open_notes": open_notes,
            "pinned_notes": pinned_notes,
            "health_ok": health_ok,
        },
        "plain_summary": spoken_text,
    }


def preview_comfort_update(
    changes: dict[str, Any] | None = None,
    preset: str | None = None,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Validate and preview a comfort profile update, returning a single-use confirm_token."""
    base = _resolve_home(sios_home)
    store = _load_store(base)
    current = _sanitize_profile(store.get("profile"))

    target, applied_preset, err = _validate_update_inputs(current, changes, preset)
    if err or target is None:
        return {
            "ok": False,
            "error": "invalid_comfort_update",
            "message": err or "Invalid comfort update.",
            "plain_summary": err or "Invalid comfort update.",
        }

    diff = _compute_diff(current, target)
    now = time.time()
    tokens = _prune_pending_tokens(store.get("pending_tokens") or {}, now)
    confirm_token = f"vc-{secrets.token_hex(12)}"
    tokens[confirm_token] = {
        "target_profile": target,
        "target_digest": _profile_digest(target),
        "preset": applied_preset or "",
        "created_at": now,
        "expires_at": now + TOKEN_TTL_SECONDS,
    }
    store["pending_tokens"] = tokens
    _atomic_write_json(_store_path(base), store, base)

    if diff:
        changed_names = ", ".join(d["field"].replace("_", " ") for d in diff)
        summary = (
            f"Preview ready: {len(diff)} comfort setting(s) will update ({changed_names}). "
            "Confirm to apply, and you can undo anytime from Rewind Hub."
        )
    else:
        summary = "Preview ready: your comfort profile already matches these settings."

    return {
        "ok": True,
        "confirm_token": confirm_token,
        "expires_in_seconds": TOKEN_TTL_SECONDS,
        "preset": applied_preset or _detect_matching_preset(target),
        "current_profile": current,
        "target_profile": target,
        "diff": diff,
        "changed_count": len(diff),
        "plain_summary": summary,
    }


def apply_comfort_update(
    changes: dict[str, Any] | None = None,
    preset: str | None = None,
    confirm_token: str = "",
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Apply a previewed comfort update after validating a single-use confirm_token."""
    token = str(confirm_token or "").strip()
    if not token:
        return {
            "ok": False,
            "error": "confirm_token_required",
            "message": "Preview your comfort update first and pass the single-use confirm_token.",
            "plain_summary": "A confirmation token is required before changing comfort settings.",
        }

    base = _resolve_home(sios_home)
    store = _load_store(base)
    now = time.time()
    tokens = _prune_pending_tokens(store.get("pending_tokens") or {}, now)
    pending = tokens.get(token)
    if not isinstance(pending, dict):
        store["pending_tokens"] = tokens
        if _store_path(base).exists():
            _atomic_write_json(_store_path(base), store, base)
        return {
            "ok": False,
            "error": "invalid_or_expired_token",
            "message": "Confirmation token is invalid, expired, or already used. Please preview again.",
            "plain_summary": "Confirmation token was invalid or already used. Please preview again.",
        }

    current = _sanitize_profile(store.get("profile"))
    bound_target = _sanitize_profile(pending.get("target_profile"))

    if changes is not None or (preset is not None and str(preset).strip() != ""):
        requested, _, err = _validate_update_inputs(current, changes, preset)
        if err or requested is None:
            return {
                "ok": False,
                "error": "invalid_comfort_update",
                "message": err or "Invalid comfort update.",
                "plain_summary": err or "Invalid comfort update.",
            }
        if _profile_digest(requested) != str(pending.get("target_digest") or ""):
            return {
                "ok": False,
                "error": "token_payload_mismatch",
                "message": "Requested comfort changes do not match the previewed confirmation token.",
                "plain_summary": "Requested settings did not match the preview token. Please preview again.",
            }
        target = requested
    else:
        target = bound_target

    # Strictly single-use: consume token immediately
    tokens.pop(token, None)
    diff = _compute_diff(current, target)
    undo_id = f"vcundo-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"
    applied_preset = str(pending.get("preset") or "") or _detect_matching_preset(target)
    if diff:
        changed_desc = ", ".join(f"{d['field']}={d['after']}" for d in diff[:4])
        record_summary = f"Comfort update ({applied_preset}): {changed_desc}"
    else:
        record_summary = f"Comfort profile confirmed ({applied_preset})"

    records = list(store.get("undo_records") or [])
    records.append(
        {
            "undo_id": undo_id,
            "timestamp": _utc_now_iso(),
            "summary": record_summary,
            "previous_profile": current,
            "applied_profile": target,
            "preset": applied_preset,
            "undone": False,
        }
    )

    store["profile"] = target
    store["pending_tokens"] = tokens
    store["undo_records"] = records[-MAX_UNDO_RECORDS:]
    store["updated_at"] = _utc_now_iso()
    _atomic_write_json(_store_path(base), store, base)

    plain = _summarize_profile(target, _detect_matching_preset(target))
    return {
        "ok": True,
        "profile": target,
        "previous_profile": current,
        "active_preset": _detect_matching_preset(target),
        "undo_id": undo_id,
        "diff": diff,
        "changed_count": len(diff),
        "plain_summary": f"Applied comfort settings. {plain}",
    }


def undo_comfort_update(
    undo_id: str | None = None,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Revert a previous comfort profile update to its exact snapshot."""
    base = _resolve_home(sios_home)
    store = _load_store(base)
    records = list(store.get("undo_records") or [])

    target_idx: int | None = None
    wanted = str(undo_id or "").strip()
    if wanted:
        for idx in range(len(records) - 1, -1, -1):
            rec = records[idx]
            if isinstance(rec, dict) and str(rec.get("undo_id") or "") == wanted and not rec.get("undone"):
                target_idx = idx
                break
    else:
        for idx in range(len(records) - 1, -1, -1):
            rec = records[idx]
            if isinstance(rec, dict) and not rec.get("undone"):
                target_idx = idx
                break

    if target_idx is None:
        return {
            "ok": False,
            "error": "no_undo_record",
            "message": "No reversible voice & comfort change found to undo.",
            "plain_summary": "There is no voice & comfort change available to undo.",
        }

    rec = dict(records[target_idx])
    restored = _sanitize_profile(rec.get("previous_profile"))
    rec["undone"] = True
    rec["undone_at"] = _utc_now_iso()
    records[target_idx] = rec

    store["profile"] = restored
    store["undo_records"] = records[-MAX_UNDO_RECORDS:]
    store["updated_at"] = _utc_now_iso()
    _atomic_write_json(_store_path(base), store, base)

    rid = str(rec.get("undo_id") or "")
    preset_now = _detect_matching_preset(restored)
    msg = f"Restored previous voice & comfort profile ({preset_now})."
    return {
        "ok": True,
        "undo_id": rid,
        "profile": restored,
        "restored_profile": restored,
        "active_preset": preset_now,
        "message": msg,
        "plain_summary": msg,
    }
