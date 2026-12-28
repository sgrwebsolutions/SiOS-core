"""Living Continuity ("Pick up where I left off") & Transparent 7-Day Local Adaptation (ADR 0143).

Provides 100% local, privacy-first session continuity and honest 7-day rhythm adaptation:
- Persists only in SIOS_HOME/continuity_state.json (0o600 permissions, atomic tempfile + os.replace).
- Strict privacy guard: every path, title, and metadata string passes is_secret_path() and
  secret-token scrubbing BEFORE recording. Secret/credential paths are never stored.
- Bounded history: max 25 recent safe items, max 20 learned traits, max 90 active days,
  max 20 reversible forget actions for Rewind Hub.
- Preview-only resume: never auto-executes destructive actions or launches files blindly.
- One-click forget per item, forget per learned trait, or complete wipe/reset.
- Zero cloud telemetry, zero hidden heuristics, zero fabricated claims.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from sios.paths import sios_home as default_sios_home
from sios.security.guard import is_secret_path

STATE_FILENAME = "continuity_state.json"
SCHEMA_VERSION = 1

MAX_RECENT_ITEMS = 25
MAX_LEARNED_TRAITS = 20
MAX_ACTIVE_DAYS = 90
MAX_UNDO_HISTORY = 20
MAX_INTENT_KEYS = 30
MAX_METADATA_KEYS = 8

VALID_KINDS: frozenset[str] = frozenset({"workspace", "file", "app", "intent", "action"})
VALID_MODES: frozenset[str] = frozenset({"talk", "hybrid", "manual"})
VALID_INPUT_STYLES: frozenset[str] = frozenset({"voice", "text"})
VALID_REPLY_STYLES: frozenset[str] = frozenset({"brief", "detailed"})

_PHASE_LABELS: dict[int, str] = {
    1: "Day 1 — Getting to know you",
    2: "Day 2 — Noticing your first patterns",
    3: "Day 3 — Learning your preferred flow",
    4: "Day 4 — Adapting to your pace",
    5: "Day 5 — Refining your everyday rhythm",
    6: "Day 6 — Almost tuned to your rhythm",
}
_WEEK_COMPLETE_LABEL = "Week 1 complete — Tuned to your rhythm"

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ghp_[A-Za-z0-9]{10,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{10,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"(?i)\b(?:password|passwd|pwd)\s*[:=]\s*\S+"),
    re.compile(r"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|token|secret)\s*[:=]\s*\S+"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
)

_SECRET_FILENAME_HINTS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(?:^|[/\\])\.env(?:\.[A-Za-z0-9_-]+)?$"),
    re.compile(r"(?i)(?:^|[/\\])passwords?\.(?:txt|csv|json|md|ya?ml|ini|cfg)$"),
    re.compile(r"(?i)(?:^|[/\\])secrets?\.(?:txt|csv|json|md|ya?ml|ini|cfg)$"),
    re.compile(r"(?i)(?:^|[/\\])credentials?\.(?:txt|csv|json|md|ya?ml|ini|cfg)$"),
    re.compile(r"(?i)\.(?:kdbx|pem|p12|pfx|key|jks|keystore)$"),
    re.compile(r"(?i)(?:^|[/\\])\.(?:ssh|gnupg|aws|kube)(?:[/\\]|$)"),
)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now_utc().isoformat()


def _today_str(override_day: str | None = None) -> str:
    if override_day:
        cleaned = str(override_day).strip()
        try:
            parsed = date.fromisoformat(cleaned)
            return parsed.isoformat()
        except ValueError:
            pass
    return _now_utc().date().isoformat()


def _resolve_home(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home)
    return default_sios_home()


def _state_path(sios_home: Path | str | None = None) -> Path:
    return _resolve_home(sios_home) / STATE_FILENAME


def _scrub_text(value: Any, max_len: int = 180) -> str:
    text = str(value or "").strip()
    text = re.sub(r"[\r\n\t]+", " ", text)
    text = re.sub(r"\s{2,}", " ", text)
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[REDACTED]", text)
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _looks_like_secret_path(raw: str, *, prose: bool = False) -> tuple[bool, str]:
    text = str(raw or "").strip()
    if not text:
        return False, ""
    if not prose:
        blocked, reason = is_secret_path(text)
        if blocked:
            return True, reason or "secret_path_blocked"
        for pat in _SECRET_FILENAME_HINTS:
            if pat.search(text):
                return True, "secret_filename_blocked"
    # Check whitespace-separated tokens that look like paths or sensitive filenames
    for tok in re.split(r"\s+", text):
        cleaned = tok.strip("\"'(),;[]<>")
        if not cleaned or ("=" in cleaned and "/" not in cleaned and "\\" not in cleaned):
            continue
        if "/" in cleaned or "\\" in cleaned or cleaned.startswith((".", "~")) or "." in cleaned:
            b, r = is_secret_path(cleaned)
            if b:
                return True, r or "secret_path_blocked"
            for pat in _SECRET_FILENAME_HINTS:
                if pat.search(cleaned):
                    return True, "secret_filename_blocked"
    return False, ""


def _default_state() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": "",
        "items": [],
        "adaptation": {
            "first_seen_day": "",
            "active_days": [],
            "mode_counts": {"talk": 0, "hybrid": 0, "manual": 0},
            "intent_counts": {},
            "input_style": {"voice": 0, "text": 0},
            "reply_style": {"brief": 0, "detailed": 0},
            "learned_traits": [],
            "forgotten_traits": [],
        },
        "undo_history": [],
    }


def _load_state(sios_home: Path | str | None = None) -> dict[str, Any]:
    path = _state_path(sios_home)
    state = _default_state()
    if not path.is_file():
        return state
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return state
    if not isinstance(raw, dict):
        return state
    state["updated_at"] = str(raw.get("updated_at") or "")
    items = raw.get("items")
    if isinstance(items, list):
        state["items"] = [it for it in items if isinstance(it, dict)][:MAX_RECENT_ITEMS]
    adapt_raw = raw.get("adaptation")
    if isinstance(adapt_raw, dict):
        ad = state["adaptation"]
        ad["first_seen_day"] = str(adapt_raw.get("first_seen_day") or "")
        days = adapt_raw.get("active_days")
        if isinstance(days, list):
            ad["active_days"] = sorted({str(d) for d in days if isinstance(d, str) and len(d) == 10})[-MAX_ACTIVE_DAYS:]
        mc = adapt_raw.get("mode_counts")
        if isinstance(mc, dict):
            for k in ("talk", "hybrid", "manual"):
                ad["mode_counts"][k] = max(0, int(mc.get(k) or 0))
        ic = adapt_raw.get("intent_counts")
        if isinstance(ic, dict):
            clean_ic = {
                _scrub_text(k, 48): max(0, int(v or 0))
                for k, v in ic.items()
                if str(k).strip()
            }
            ad["intent_counts"] = dict(sorted(clean_ic.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_INTENT_KEYS])
        inp = adapt_raw.get("input_style")
        if isinstance(inp, dict):
            for k in ("voice", "text"):
                ad["input_style"][k] = max(0, int(inp.get(k) or 0))
        rep = adapt_raw.get("reply_style")
        if isinstance(rep, dict):
            for k in ("brief", "detailed"):
                ad["reply_style"][k] = max(0, int(rep.get(k) or 0))
        ft = adapt_raw.get("forgotten_traits")
        if isinstance(ft, list):
            ad["forgotten_traits"] = [str(x) for x in ft if isinstance(x, str) and x.strip()][:MAX_LEARNED_TRAITS * 2]
        lt = adapt_raw.get("learned_traits")
        if isinstance(lt, list):
            ad["learned_traits"] = [t for t in lt if isinstance(t, dict)][:MAX_LEARNED_TRAITS]
    uh = raw.get("undo_history")
    if isinstance(uh, list):
        state["undo_history"] = [u for u in uh if isinstance(u, dict)][:MAX_UNDO_HISTORY]
    return state


def _save_state(state: dict[str, Any], sios_home: Path | str | None = None) -> Path:
    base = _resolve_home(sios_home)
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    path = base / STATE_FILENAME
    state["schema_version"] = SCHEMA_VERSION
    state["updated_at"] = _now_iso()
    payload = json.dumps(state, indent=2, sort_keys=False).encode("utf-8") + b"\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".continuity_state.", suffix=".tmp", dir=str(base))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def _phase_for_day(day_number: int) -> str:
    if day_number >= 7:
        return _WEEK_COMPLETE_LABEL
    return _PHASE_LABELS.get(max(1, day_number), _PHASE_LABELS[1])


def _compute_day_number(adaptation: dict[str, Any], now_day: str | None = None) -> int:
    active_days = list(adaptation.get("active_days") or [])
    first_seen = str(adaptation.get("first_seen_day") or "").strip()
    if not first_seen and not active_days:
        return 1
    ref_str = _today_str(now_day)
    if not first_seen and active_days:
        first_seen = active_days[0]
    span_days = 1
    try:
        d0 = date.fromisoformat(first_seen)
        d1 = date.fromisoformat(ref_str)
        span_days = max(1, (d1 - d0).days + 1)
    except ValueError:
        span_days = 1
    return max(1, span_days, len(active_days))


def _build_learned_traits(adaptation: dict[str, Any]) -> list[dict[str, Any]]:
    forgotten = set(adaptation.get("forgotten_traits") or [])
    traits: list[dict[str, Any]] = []

    mode_counts = adaptation.get("mode_counts") or {}
    total_modes = sum(int(mode_counts.get(k) or 0) for k in ("talk", "hybrid", "manual"))
    if total_modes >= 2 and "preferred_mode" not in forgotten:
        top_mode = max(("talk", "hybrid", "manual"), key=lambda k: int(mode_counts.get(k) or 0))
        top_cnt = int(mode_counts.get(top_mode) or 0)
        if top_cnt >= 2:
            mode_names = {"talk": "Talk", "hybrid": "Hybrid", "manual": "Manual"}
            traits.append(
                {
                    "trait_key": "preferred_mode",
                    "label": f"You mostly work in {mode_names[top_mode]} mode",
                    "detail": f"Observed {top_cnt} of {total_modes} recent local sessions in {mode_names[top_mode]} mode.",
                    "evidence": f"{top_cnt}/{total_modes} sessions",
                    "forgettable": True,
                }
            )

    inp = adaptation.get("input_style") or {}
    v_cnt = int(inp.get("voice") or 0)
    t_cnt = int(inp.get("text") or 0)
    if (v_cnt + t_cnt) >= 2 and "input_style" not in forgotten:
        if v_cnt > t_cnt:
            label = "You often prefer speaking with voice"
            detail = f"Voice used {v_cnt} times vs text {t_cnt} times locally."
        elif t_cnt > v_cnt:
            label = "You mostly prefer typing requests"
            detail = f"Text used {t_cnt} times vs voice {v_cnt} times locally."
        else:
            label = "You mix voice and typing evenly"
            detail = f"Voice ({v_cnt}) and text ({t_cnt}) used equally locally."
        traits.append(
            {
                "trait_key": "input_style",
                "label": label,
                "detail": detail,
                "evidence": f"voice={v_cnt}, text={t_cnt}",
                "forgettable": True,
            }
        )

    rep = adaptation.get("reply_style") or {}
    b_cnt = int(rep.get("brief") or 0)
    d_cnt = int(rep.get("detailed") or 0)
    if (b_cnt + d_cnt) >= 2 and "reply_style" not in forgotten:
        pref = "short, concise replies" if b_cnt >= d_cnt else "step-by-step detailed replies"
        traits.append(
            {
                "trait_key": "reply_style",
                "label": f"You lean toward {pref}",
                "detail": f"Recorded {b_cnt} brief and {d_cnt} detailed preferences locally.",
                "evidence": f"brief={b_cnt}, detailed={d_cnt}",
                "forgettable": True,
            }
        )

    intent_counts = adaptation.get("intent_counts") or {}
    ranked_intents = sorted(
        ((str(k), int(v)) for k, v in intent_counts.items() if int(v or 0) > 0),
        key=lambda kv: (-kv[1], kv[0]),
    )[:3]
    for intent_name, cnt in ranked_intents:
        key = f"frequent_intent:{intent_name}"
        if cnt >= 2 and key not in forgotten:
            pretty = intent_name.replace("_", " ").strip()
            traits.append(
                {
                    "trait_key": key,
                    "label": f"Frequent local task: {pretty}",
                    "detail": f"You have used '{pretty}' {cnt} times recently.",
                    "evidence": f"{cnt} times",
                    "forgettable": True,
                }
            )

    return traits[:MAX_LEARNED_TRAITS]


def _format_last_active(items: list[dict[str, Any]]) -> str:
    if not items:
        return "No recent activity yet"
    ts_raw = str(items[0].get("timestamp") or "").strip()
    if not ts_raw:
        return "Recently"
    try:
        dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (_now_utc() - dt).total_seconds()
        if delta < 120:
            return "Just now"
        if delta < 3600:
            mins = max(1, int(delta // 60))
            return f"{mins} min ago"
        if delta < 86400:
            hrs = max(1, int(delta // 3600))
            return f"{hrs} hr ago" if hrs == 1 else f"{hrs} hrs ago"
        days = max(1, int(delta // 86400))
        return "Yesterday" if days == 1 else f"{days} days ago"
    except ValueError:
        return "Recently"


def _build_item_preview(item: dict[str, Any]) -> dict[str, Any]:
    kind = str(item.get("kind") or "action")
    title = str(item.get("title") or "Recent work")
    target = str(item.get("target") or "")
    target_exists: bool | None = None
    if kind == "file" and target:
        blocked, _ = _looks_like_secret_path(target)
        if not blocked:
            try:
                target_exists = Path(target).expanduser().exists()
            except OSError:
                target_exists = False
    if kind == "file":
        if target_exists is True:
            suggestion = f"Preview how to open '{title}' safely with Open Anything Concierge."
        elif target_exists is False:
            suggestion = f"'{title}' was moved or removed — check Rewind Hub or File Recovery before opening."
        else:
            suggestion = f"Inspect '{title}' in Files or Open Anything Concierge."
        action = "open_anything_concierge"
        label = "Preview file open plan"
    elif kind == "workspace":
        suggestion = f"Review and focus your '{title}' workspace when ready."
        action = "smart_resume"
        label = "Preview workspace resume"
    elif kind == "app":
        suggestion = f"Prepare '{title}' in Local Apps without auto-launching."
        action = "app_concierge"
        label = "Preview app launch"
    elif kind == "intent":
        suggestion = f"Continue your recent '{title}' request in the Breath bar."
        action = "chat_prompt"
        label = "Preview prompt continuation"
    else:
        suggestion = f"Review '{title}' before taking the next step."
        action = "review_only"
        label = "Review recent step"
    return {
        "preview_only": True,
        "action": action,
        "label": label,
        "suggestion": suggestion,
        "target_exists": target_exists,
    }


def _sanitize_metadata(metadata: dict[str, Any] | None) -> tuple[bool, str, dict[str, Any]]:
    if not isinstance(metadata, dict):
        return True, "", {}
    clean: dict[str, Any] = {}
    for k, v in list(metadata.items())[:MAX_METADATA_KEYS]:
        key = _scrub_text(k, max_len=40)
        if not key:
            continue
        if isinstance(v, (bool, int, float)):
            clean[key] = v
        elif v is not None:
            raw_v = str(v)
            blocked, reason = _looks_like_secret_path(raw_v)
            if blocked:
                return False, reason or "secret_path_blocked", {}
            clean[key] = _scrub_text(raw_v, max_len=120)
    return True, "", clean


def _is_continuity_opted_out(sios_home: Path | str | None = None) -> bool:
    """Return True if the user opted out of local continuity/memory recording."""
    base = _resolve_home(sios_home)
    cfg_path = base / "config.json"
    if cfg_path.is_file() and not cfg_path.is_symlink():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                if cfg.get("continuity_enabled") is False:
                    return True
                if cfg.get("memory_opt_out") is True or cfg.get("privacy_opt_out") is True:
                    return True
        except (OSError, json.JSONDecodeError, ValueError):
            pass
    trust_path = base / "trust_center.json"
    if trust_path.is_file() and not trust_path.is_symlink():
        try:
            tr = json.loads(trust_path.read_text(encoding="utf-8"))
            if isinstance(tr, dict) and tr.get("continuity_opt_out") is True:
                return True
        except (OSError, json.JSONDecodeError, ValueError):
            pass
    return False


def record_activity_safe(
    kind: str,
    title: str,
    target: str = "",
    mode: str = "",
    intent: str = "",
    metadata: dict[str, Any] | None = None,
    *,
    input_style: str = "",
    reply_style: str = "",
    day: str | None = None,
    resumable: bool = True,
    sios_home: Path | str | None = None,
) -> dict[str, Any] | None:
    """Best-effort non-breaking wrapper around record_activity for runtime hooks."""
    try:
        return record_activity(
            kind,
            title,
            target=target,
            mode=mode,
            intent=intent,
            metadata=metadata,
            input_style=input_style,
            reply_style=reply_style,
            day=day,
            resumable=resumable,
            sios_home=sios_home,
        )
    except Exception:
        return None


def record_activity(
    kind: str,
    title: str,
    target: str = "",
    mode: str = "",
    intent: str = "",
    metadata: dict[str, Any] | None = None,
    *,
    input_style: str = "",
    reply_style: str = "",
    day: str | None = None,
    resumable: bool = True,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Record a safe local activity item and update honest 7-day adaptation counters.

    Strictly refuses secret/credential paths before any state mutation.
    """
    if _is_continuity_opted_out(sios_home):
        return {
            "ok": True,
            "recorded": False,
            "reason": "privacy_opt_out",
            "detail": "Local continuity recording is opted out in privacy settings.",
        }

    raw_target = str(target or "").strip()
    raw_title = str(title or "").strip()

    if raw_target:
        blocked, why = _looks_like_secret_path(raw_target)
        if blocked:
            return {
                "ok": True,
                "recorded": False,
                "reason": "secret_path_blocked",
                "detail": why,
                "message": "Skipped a private or credential path to keep your continuity history safe.",
            }
    if raw_title:
        blocked, why = _looks_like_secret_path(raw_title, prose=True)
        if blocked:
            return {
                "ok": True,
                "recorded": False,
                "reason": "secret_path_blocked",
                "detail": why,
                "message": "Skipped a private or credential title to keep your continuity history safe.",
            }

    meta_ok, meta_why, clean_meta = _sanitize_metadata(metadata)
    if not meta_ok:
        return {
            "ok": True,
            "recorded": False,
            "reason": "secret_path_blocked",
            "detail": meta_why,
            "message": "Skipped an item containing a private or credential path.",
        }

    clean_kind = str(kind or "action").strip().lower()
    if clean_kind not in VALID_KINDS:
        clean_kind = "action"
    clean_title = _scrub_text(raw_title, max_len=120)
    if not clean_title:
        return {
            "ok": False,
            "recorded": False,
            "reason": "empty_title",
            "message": "A short title is needed to record an activity item.",
        }
    clean_target = _scrub_text(raw_target, max_len=240)
    clean_mode = str(mode or "").strip().lower()
    clean_intent = _scrub_text(intent, max_len=48).lower().replace(" ", "_") if intent else ""
    clean_input = str(input_style or "").strip().lower()
    clean_reply = str(reply_style or "").strip().lower()

    state = _load_state(sios_home)
    today = _today_str(day)
    now_iso = _now_iso()

    dedupe_key = (clean_kind, (clean_target or clean_title).lower())
    existing_idx: int | None = None
    for idx, it in enumerate(state["items"]):
        it_key = (
            str(it.get("kind") or "action"),
            (str(it.get("target") or "") or str(it.get("title") or "")).lower(),
        )
        if it_key == dedupe_key:
            existing_idx = idx
            break

    summary_map = {
        "workspace": f"Workspace: {clean_title}",
        "file": f"Recent file: {clean_title}",
        "app": f"Recent app: {clean_title}",
        "intent": f"Recent request: {clean_title}",
        "action": f"Recent step: {clean_title}",
    }
    if existing_idx is not None:
        prev = state["items"].pop(existing_idx)
        item_id = str(prev.get("id") or f"cnt-{secrets.token_hex(6)}")
        visits = int(prev.get("visits") or 1) + 1
    else:
        item_id = f"cnt-{secrets.token_hex(6)}"
        visits = 1

    item: dict[str, Any] = {
        "id": item_id,
        "kind": clean_kind,
        "title": clean_title,
        "target": clean_target,
        "summary": summary_map[clean_kind],
        "mode": clean_mode if clean_mode in VALID_MODES else "",
        "intent": clean_intent,
        "metadata": clean_meta,
        "timestamp": now_iso,
        "day": today,
        "visits": visits,
    }
    if resumable:
        state["items"].insert(0, item)
        state["items"] = state["items"][:MAX_RECENT_ITEMS]

    ad = state["adaptation"]
    if not ad.get("first_seen_day"):
        ad["first_seen_day"] = today
    elif today < str(ad["first_seen_day"]):
        ad["first_seen_day"] = today

    days = set(ad.get("active_days") or [])
    days.add(today)
    ad["active_days"] = sorted(days)[-MAX_ACTIVE_DAYS:]

    if clean_mode in VALID_MODES:
        ad["mode_counts"][clean_mode] = int(ad["mode_counts"].get(clean_mode) or 0) + 1
    if clean_intent:
        ic = ad.get("intent_counts") or {}
        ic[clean_intent] = int(ic.get(clean_intent) or 0) + 1
        ad["intent_counts"] = dict(sorted(ic.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_INTENT_KEYS])
    if clean_input in VALID_INPUT_STYLES:
        ad["input_style"][clean_input] = int(ad["input_style"].get(clean_input) or 0) + 1
    if clean_reply in VALID_REPLY_STYLES:
        ad["reply_style"][clean_reply] = int(ad["reply_style"].get(clean_reply) or 0) + 1

    ad["learned_traits"] = _build_learned_traits(ad)
    _save_state(state, sios_home)

    day_num = _compute_day_number(ad, now_day=today)
    return {
        "ok": True,
        "recorded": True,
        "item": {**item, "resume_preview": _build_item_preview(item)},
        "day_number": day_num,
        "phase_label": _phase_for_day(day_num),
    }


def get_adaptation_summary(
    *,
    sios_home: Path | str | None = None,
    now_day: str | None = None,
) -> dict[str, Any]:
    """Return transparent, 100% local 7-day adaptation state."""
    state = _load_state(sios_home)
    ad = state["adaptation"]
    day_num = _compute_day_number(ad, now_day=now_day)
    phase = _phase_for_day(day_num)
    traits = _build_learned_traits(ad)
    intent_counts = ad.get("intent_counts") or {}
    top_intents = [
        {"intent": k, "count": int(v)}
        for k, v in sorted(intent_counts.items(), key=lambda kv: (-int(kv[1]), str(kv[0])))[:3]
    ]
    return {
        "ok": True,
        "first_seen_day": str(ad.get("first_seen_day") or ""),
        "active_days": list(ad.get("active_days") or []),
        "active_day_count": len(ad.get("active_days") or []),
        "day_number": day_num,
        "phase_label": phase,
        "progress_pct": min(100, int(round((min(day_num, 7) / 7.0) * 100))),
        "mode_counts": dict(ad.get("mode_counts") or {"talk": 0, "hybrid": 0, "manual": 0}),
        "top_intents": top_intents,
        "input_style": dict(ad.get("input_style") or {"voice": 0, "text": 0}),
        "reply_style": dict(ad.get("reply_style") or {"brief": 0, "detailed": 0}),
        "learned_traits": traits,
        "forgotten_traits": list(ad.get("forgotten_traits") or []),
        "local_only": True,
        "cloud_telemetry": False,
    }


def _friendly_item_title(title: str, kind: str, target: str) -> str:
    """Turn raw file paths or verbose targets into calm, readable labels."""
    clean = str(title or "").strip()
    if kind == "file" or clean.startswith(("/", "~/")) or "/" in clean:
        candidate = clean or str(target or "").strip()
        if candidate.startswith(("/", "~/")) or re.match(r"^[A-Za-z]:\\", candidate):
            name = Path(candidate).name
            if name:
                return name
    return clean


def get_resume_summary(
    limit: int = 3,
    *,
    sios_home: Path | str | None = None,
    now_day: str | None = None,
) -> dict[str, Any]:
    """Return a calm, plain-English 'Pick up where you left off' summary plus 7-day rhythm."""
    cap = max(1, min(int(limit or 3), MAX_RECENT_ITEMS))
    state = _load_state(sios_home)
    raw_items = list(state.get("items") or [])
    items_out: list[dict[str, Any]] = []
    for it in raw_items[:cap]:
        raw_t = str(it.get("title") or "")
        friendly_t = _friendly_item_title(raw_t, str(it.get("kind") or "action"), str(it.get("target") or ""))
        items_out.append(
            {
                "id": str(it.get("id") or ""),
                "kind": str(it.get("kind") or "action"),
                "title": friendly_t,
                "raw_title": raw_t,
                "target": str(it.get("target") or ""),
                "summary": str(it.get("summary") or ""),
                "timestamp": str(it.get("timestamp") or ""),
                "visits": int(it.get("visits") or 1),
                "resume_preview": _build_item_preview(it),
            }
        )

    last_active = _format_last_active(raw_items)
    adaptation = get_adaptation_summary(sios_home=sios_home, now_day=now_day)
    has_items = bool(items_out)
    if has_items:
        top_titles = [x["title"] for x in items_out[:2] if x["title"]]
        if len(top_titles) == 1:
            plain = f"You were recently working on {top_titles[0]} ({last_active.lower()})."
        else:
            plain = f"You were recently working on {top_titles[0]} and {top_titles[1]} ({last_active.lower()})."
    else:
        plain = (
            "Nothing recorded yet. As you work locally, safe recent items appear here "
            "so you can pick up right where you left off — and forget anything in one click."
        )

    return {
        "ok": True,
        "headline": "Pick up where you left off",
        "has_items": has_items,
        "total_items": len(raw_items),
        "last_active_label": last_active,
        "plain_english": plain,
        "items": items_out,
        "adaptation": adaptation,
        "local_only": True,
        "cloud_telemetry": False,
    }


def preview_resume_item(
    item_id: str,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Return a strictly read-only, preview-only resume plan for one recorded item."""
    clean_id = str(item_id or "").strip()
    if not clean_id:
        return {"ok": False, "error": "missing_item_id", "message": "Please choose a recent item to preview."}
    state = _load_state(sios_home)
    match = next((it for it in state.get("items") or [] if str(it.get("id") or "") == clean_id), None)
    if match is None:
        return {
            "ok": False,
            "error": "not_found",
            "message": "That recent item is no longer in your continuity list.",
        }

    target = str(match.get("target") or "")
    if target and _looks_like_secret_path(target)[0]:
        return {
            "ok": False,
            "error": "secret_path_blocked",
            "message": "Blocked preview for a private/credential path.",
        }

    preview = _build_item_preview(match)
    kind = str(match.get("kind") or "action")
    title = str(match.get("title") or "Recent work")
    exists = preview.get("target_exists")

    steps: list[str] = []
    concierge_plan: dict[str, Any] | None = None
    if kind == "file" and target:
        if exists:
            steps.append(f"Confirm '{title}' is still at {target}.")
            steps.append("Inspect native Linux handler with Open Anything Concierge (no auto-launch).")
            try:
                from sios.core.open_anything_concierge import plan_open_anything

                concierge_plan = plan_open_anything(target)
            except Exception:
                concierge_plan = None
        else:
            steps.append(f"'{title}' was not found at its previous path.")
            steps.append("Check Rewind Hub or File Recovery to see if it was moved or renamed.")
    elif kind == "workspace":
        steps.append(f"Focus your '{title}' workspace without closing current windows.")
    elif kind == "app":
        steps.append(f"Review '{title}' in Local Apps and launch when you are ready.")
    else:
        steps.append(f"Review '{title}' and continue in Talk, Hybrid, or Manual mode.")

    plain = f"Preview for '{title}': {preview['suggestion']} Nothing has been opened or changed."
    return {
        "ok": True,
        "preview_only": True,
        "item": {
            "id": clean_id,
            "kind": kind,
            "title": title,
            "target": target,
            "summary": str(match.get("summary") or ""),
            "timestamp": str(match.get("timestamp") or ""),
        },
        "target_exists": exists,
        "resume_preview": preview,
        "steps": steps,
        "concierge_plan": concierge_plan,
        "plain_english": plain,
    }


def forget_item(
    item_id: str,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Delete a single recorded continuity item with a Rewind Hub undo entry."""
    clean_id = str(item_id or "").strip()
    if not clean_id:
        return {"ok": False, "error": "missing_item_id", "message": "Please provide an item id to forget."}
    state = _load_state(sios_home)
    items = list(state.get("items") or [])
    removed = next((it for it in items if str(it.get("id") or "") == clean_id), None)
    if removed is None:
        return {"ok": False, "error": "not_found", "message": "That item is already forgotten."}

    state["items"] = [it for it in items if str(it.get("id") or "") != clean_id]
    undo_id = f"cnt-undo-{secrets.token_hex(6)}"
    state["undo_history"].insert(
        0,
        {
            "undo_id": undo_id,
            "action": "forget_item",
            "summary": f"Forgot recent item '{removed.get('title', clean_id)}'",
            "removed_item": removed,
            "timestamp": _now_iso(),
            "undone": False,
        },
    )
    state["undo_history"] = state["undo_history"][:MAX_UNDO_HISTORY]
    _save_state(state, sios_home)
    return {
        "ok": True,
        "forgotten": True,
        "item_id": clean_id,
        "undo_id": undo_id,
        "remaining_items": len(state["items"]),
        "message": f"Forgot '{removed.get('title', clean_id)}' from your local continuity history.",
    }


def forget_trait(
    trait_key: str,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Forget one transparent learned adaptation trait and keep it suppressed."""
    clean_key = _scrub_text(trait_key, max_len=80)
    if not clean_key:
        return {"ok": False, "error": "missing_trait_key", "message": "Please specify which learned trait to forget."}
    state = _load_state(sios_home)
    ad = state["adaptation"]
    forgotten = list(ad.get("forgotten_traits") or [])
    if clean_key not in forgotten:
        forgotten.append(clean_key)
    ad["forgotten_traits"] = forgotten[: MAX_LEARNED_TRAITS * 2]
    ad["learned_traits"] = _build_learned_traits(ad)

    undo_id = f"cnt-undo-{secrets.token_hex(6)}"
    state["undo_history"].insert(
        0,
        {
            "undo_id": undo_id,
            "action": "forget_trait",
            "summary": f"Forgot learned rhythm trait '{clean_key}'",
            "trait_key": clean_key,
            "timestamp": _now_iso(),
            "undone": False,
        },
    )
    state["undo_history"] = state["undo_history"][:MAX_UNDO_HISTORY]
    _save_state(state, sios_home)
    return {
        "ok": True,
        "forgotten": True,
        "trait_key": clean_key,
        "undo_id": undo_id,
        "remaining_traits": len(ad["learned_traits"]),
        "message": f"Forgot learned trait '{clean_key}'. SiOS will not use it unless you reset or re-enable.",
    }


def reset_continuity(
    clear_adaptation: bool = True,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Wipe continuity items (and optionally all 7-day adaptation data) cleanly."""
    state = _load_state(sios_home)
    cleared_items = len(state.get("items") or [])
    state["items"] = []
    if clear_adaptation:
        state["adaptation"] = _default_state()["adaptation"]
        state["undo_history"] = []
    _save_state(state, sios_home)
    return {
        "ok": True,
        "reset": True,
        "cleared_items": cleared_items,
        "cleared_adaptation": bool(clear_adaptation),
        "message": (
            "Cleared all local continuity items and 7-day adaptation preferences."
            if clear_adaptation
            else "Cleared recent continuity items while keeping your 7-day rhythm preferences."
        ),
    }


def undo_continuity_action(
    undo_id: str | None = None,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Rewind a previous forget_item or forget_trait action (called by Rewind Hub)."""
    state = _load_state(sios_home)
    history = state.get("undo_history") or []
    target: dict[str, Any] | None = None
    for entry in history:
        if entry.get("undone"):
            continue
        if not undo_id or str(entry.get("undo_id") or "") == str(undo_id):
            target = entry
            break
    if target is None:
        return {"ok": False, "error": "nothing_to_undo", "message": "No reversible continuity action found."}

    action = str(target.get("action") or "")
    if action == "forget_item":
        restored = target.get("removed_item")
        if isinstance(restored, dict):
            rid = str(restored.get("id") or "")
            if not any(str(x.get("id") or "") == rid for x in state["items"]):
                state["items"].insert(0, restored)
                state["items"] = state["items"][:MAX_RECENT_ITEMS]
        target["undone"] = True
        _save_state(state, sios_home)
        return {
            "ok": True,
            "undo_id": target.get("undo_id"),
            "message": f"Restored '{(restored or {}).get('title', 'recent item')}' to your continuity list.",
        }

    if action == "forget_trait":
        tkey = str(target.get("trait_key") or "")
        ad = state["adaptation"]
        ad["forgotten_traits"] = [k for k in (ad.get("forgotten_traits") or []) if k != tkey]
        ad["learned_traits"] = _build_learned_traits(ad)
        target["undone"] = True
        _save_state(state, sios_home)
        return {
            "ok": True,
            "undo_id": target.get("undo_id"),
            "message": f"Restored learned rhythm trait '{tkey}'.",
        }

    return {"ok": False, "error": "unsupported_action", "message": "Cannot undo this continuity entry."}


_MUTATING_RESUME_INTENTS: frozenset[str] = frozenset(
    {
        "notes_add",
        "note_add",
        "reminder_add",
        "reminder_complete",
        "reminder_delete",
        "note_delete",
        "app_goal_concierge_execute",
        "offline_catchup_execute",
        "old_os_migration_execute",
        "file_organize_apply",
        "backup_now",
        "rewind_apply",
        "cleanup_apply",
    }
)

_MUTATING_RESUME_TEXT_RE = re.compile(
    r"^(?:take\s+a\s+note|add\s+(?:a\s+)?note|save\s+(?:a\s+)?note|write\s+(?:a\s+)?note"
    r"|remind\s+me|add\s+(?:a\s+)?reminder|set\s+(?:a\s+)?reminder"
    r"|delete|remove|wipe|erase|format|uninstall|install|send|email|post|buy|purchase)\b",
    re.IGNORECASE,
)


def _resume_saved_note_or_reminder(
    *,
    kind: str,
    title: str,
    intent: str,
    base: Path,
) -> tuple[bool, str, dict[str, Any]]:
    """Show saved notes/reminders read-only without ever re-creating them."""
    from sios.core.quick_notes import list_notes

    is_reminder = kind == "reminder" or intent == "reminder_add" or title.lower().startswith(("reminder:", "remind me"))
    res = list_notes(include_done=True, sios_home=base)
    notes = res.get("notes") or []
    cleaned_query = re.sub(
        r"^(?:note:|reminder:|take\s+a\s+note\s+|add\s+(?:a\s+)?note\s+|remind\s+me\s+(?:to\s+)?)",
        "",
        title.strip(),
        flags=re.IGNORECASE,
    ).strip().lower()
    matched = [n for n in notes if cleaned_query and cleaned_query in str(n.get("text") or "").lower()]
    if matched:
        shown = str(matched[0].get("text") or "")
        label = "reminder" if is_reminder else "note"
        return True, f"Here is your saved {label}: '{shown}'", {"notes": matched[:3], "read_only": True}
    if notes:
        snippets = "; ".join(str(n.get("text") or "")[:60] for n in notes[:3])
        label = "reminders" if is_reminder else "notes"
        return True, f"Here are your saved {label}: {snippets}", {"notes": notes[:3], "read_only": True}
    label = "reminders" if is_reminder else "notes"
    return False, f"You don't have any saved {label} matching '{title}' right now.", {"notes": [], "read_only": True}


def execute_resume_item(
    item_id: str,
    *,
    confirm: bool = False,
    sios_home: Path | str | None = None,
    open_fn: Any = None,
    restore_fn: Any = None,
    route_fn: Any = None,
    confirm_fn: Any = None,
) -> dict[str, Any]:
    """Carry out a confirmed resume without ever replaying mutating actions.

    Unconfirmed calls (confirm=False) execute nothing and return the safe preview.
    """
    preview = preview_resume_item(item_id, sios_home=sios_home)
    if not preview.get("ok"):
        return {**preview, "executed": False}

    if not confirm:
        return {
            "ok": False,
            "executed": False,
            "requires_confirm": True,
            "item_id": preview.get("item_id"),
            "item": preview.get("item"),
            "preview": preview.get("preview"),
            "message": "Confirmation is required before resuming this item.",
        }

    item = dict(preview.get("item") or {})
    kind = str(item.get("kind") or "action")
    title = str(item.get("title") or "Recent work")
    target = str(item.get("target") or "").strip()
    intent = str(item.get("intent") or "").strip().lower()
    base = _resolve_home(sios_home)

    if target:
        blocked, why = _looks_like_secret_path(target)
        if not blocked:
            from sios.security.guard import is_secret_path

            blocked, why = is_secret_path(target)
        if blocked:
            return {
                "ok": False,
                "executed": False,
                "error": "secret_path_blocked",
                "message": f"Blocked resuming secret or credential path: {why}",
            }

    from sios.core.pending_confirm import make_scoped_confirm

    outcome: dict[str, Any] = {}
    ok = False
    reply = ""

    if kind in {"note", "reminder"} or intent in {"notes_add", "note_add", "reminder_add"} or re.match(
        r"^(?:note:|reminder:|take\s+a\s+note\b|add\s+(?:a\s+)?note\b|remind\s+me\b)",
        title.strip(),
        re.IGNORECASE,
    ):
        ok, reply, outcome = _resume_saved_note_or_reminder(kind=kind, title=title, intent=intent, base=base)
    elif kind in {"file", "app"}:
        open_target = target or title
        if open_fn is None:
            from sios.opener.resolve import open_anything

            open_fn = open_anything
        scoped = make_scoped_confirm(open_target, fallback_confirm=confirm_fn, allow_safe_install=False)
        res = open_fn(open_target, confirm=scoped)
        if isinstance(res, dict):
            ok = bool(res.get("ok"))
            reply = str(res.get("reply") or res.get("message") or f"Opened {open_target}.")
            outcome = dict(res)
        else:
            ok = bool(getattr(res, "ok", False))
            reply = str(getattr(res, "reply", "") or f"Opened {open_target}.")
            outcome = {
                "ok": ok,
                "reply": reply,
                "strategy": str(getattr(res, "strategy", "") or ""),
            }
    elif kind == "workspace":
        meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        moment_id = str(meta.get("moment_id") or "").strip() or None
        if restore_fn is None:
            from sios.core.session_continuity import apply_restore, preview_restore

            prev = preview_restore(moment_id=moment_id, sios_home=base)
            tok = str(prev.get("confirm_token") or "") if isinstance(prev, dict) and prev.get("ok") else ""
            if tok:
                ws_res = apply_restore(moment_id=moment_id, confirm_token=tok, sios_home=base)
            else:
                ws_res = prev if isinstance(prev, dict) else {"ok": False, "message": "No saved workspace moment found."}
        else:
            ws_res = restore_fn(moment_id=moment_id, sios_home=base)
        if isinstance(ws_res, dict) and ws_res.get("ok"):
            ok = True
            reply = str(ws_res.get("plain_summary") or ws_res.get("message") or f"Restored workspace '{title}'.")
            outcome = ws_res
        elif target:
            if open_fn is None:
                from sios.opener.resolve import open_anything

                open_fn = open_anything
            scoped = make_scoped_confirm(target, fallback_confirm=confirm_fn, allow_safe_install=False)
            res = open_fn(target, confirm=scoped)
            ok = bool(res.get("ok") if isinstance(res, dict) else getattr(res, "ok", False))
            reply = str(
                (res.get("reply") if isinstance(res, dict) else getattr(res, "reply", ""))
                or f"Opened workspace '{title}'."
            )
            outcome = res if isinstance(res, dict) else {"ok": ok, "reply": reply}
        else:
            ok = False
            reply = str((ws_res or {}).get("message") or f"Could not restore workspace '{title}'.")
            outcome = ws_res if isinstance(ws_res, dict) else {}
    elif intent in _MUTATING_RESUME_INTENTS or bool(_MUTATING_RESUME_TEXT_RE.match(title.strip())):
        ok = False
        reply = (
            f"I won't repeat '{title}' automatically because it makes a change. "
            "Ask me directly if you want to run it again."
        )
        outcome = {"skipped_mutation": True, "intent": intent}
    else:
        if route_fn is None:
            from sios.core.chat_router import route_chat_message

            route_fn = route_chat_message
        r_res = route_fn(title, base_dir=base)
        if isinstance(r_res, dict):
            ok = bool(r_res.get("handled", r_res.get("ok", False)))
            reply = str(r_res.get("reply") or (f"Resumed '{title}'." if ok else f"I couldn't resume '{title}' automatically — nothing was changed."))
            outcome = dict(r_res)
        else:
            ok = bool(getattr(r_res, "handled", False))
            reply = str(getattr(r_res, "reply", "") or "")
            outcome = {"handled": ok, "intent": str(getattr(r_res, "intent", "") or ""), "reply": reply}
            if not ok:
                reply = f"I couldn't resume '{title}' automatically — nothing was changed."
            elif not reply:
                reply = f"Resumed '{title}'."

    if ok:
        state = _load_state(base)
        for st_item in state.get("items") or []:
            if str(st_item.get("id") or "") == str(item.get("id") or ""):
                st_item["last_resumed_at"] = _now_iso()
                break
        _save_state(state, base)

    return {
        "ok": ok,
        "executed": ok,
        "item_id": item.get("id"),
        "kind": kind,
        "title": title,
        "target": target,
        "message": reply,
        "outcome": outcome,
    }
