"""Personal Learning ("What SiOS Learned") & Offline Artifact Trust Verifier API (ADR 0094).

Endpoints for Breath Evolved:
- GET  /api/personal/live      read-only snapshot: what_do_you_know, settings, suggestions,
                               pre-warm plan and bound personal phrase shortcuts
- POST /api/personal/shortcut  bind a phrase (<= 120 chars) to an existing routine key
- POST /api/personal/settings  reversible toggles: enabled, paused
- POST /api/personal/forget    mode=forget | dont_learn (with key) | reset (two-step confirmed)
- POST /api/trust/verify       read-only SHA-256 + optional expected hash + SLSA provenance check

Invariants:
- Personal data lives in SIOS_HOME/personal and never leaves the machine.
- Resetting learned routines is fail-closed: confirmed=true plus a single-use
  WebConfirmationStore token bound to action "personal_reset" and target "all".
- The trust verifier never executes, opens for writing, or modifies the artifact.
- Python 3.10 AST compatible, every function <= 250 lines.
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from sios.personal.engine import PersonalLearningEngine
from sios.security.web_confirm import make_scoped_approval_broker
from sios.trust.provenance import sha256_file, verify_provenance
from sios.trust.verify import verify_artifact

MAX_TEXT_LEN = 120
RESET_ACTION = "personal_reset"
RESET_TARGET = "all"
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_MAX_PROVENANCE_BYTES = 4 * 1024 * 1024
_SENSITIVE_DIRS = frozenset({".ssh", ".gnupg", ".aws", ".kube", ".password-store"})
_SENSITIVE_NAMES = frozenset({".env", "id_rsa", "id_ed25519", "shadow", "gshadow", "sudoers"})
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
_SENSITIVE_PREFIXES = ("credentials", "secrets", "id_rsa", "id_ed25519", ".env.")
_SYSTEM_ROOTS = ("/proc", "/sys", "/dev")


def personal_engine(base_dir: Path | str) -> PersonalLearningEngine:
    """Engine rooted at SIOS_HOME/personal (same location the CLI uses by default)."""
    return PersonalLearningEngine(Path(base_dir) / "personal")


def _clean_text(value: Any, *, max_len: int = MAX_TEXT_LEN) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text or len(text) > max_len:
        return None
    if any(ord(ch) < 32 for ch in text):
        return None
    return text


# ------------------------------------------------------------------ personal: snapshot


def personal_snapshot(base_dir: Path | str) -> dict[str, Any]:
    eng = personal_engine(base_dir)
    know = eng.what_do_you_know()
    st = eng.settings()
    prof = eng.profile()
    shortcuts = [
        {
            "phrase": phrase,
            "routine_key": str(info.get("routine_key") or ""),
            "label": str(info.get("label") or ""),
        }
        for phrase, info in sorted(prof.shortcuts.items())
    ]
    routines = [
        {
            "key": str(r.get("key") or ""),
            "label": str(r.get("label") or ""),
            "time_bucket": str(r.get("time_bucket") or ""),
            "count": int(r.get("count") or 0),
            "confidence": float(r.get("confidence") or 0.0),
            "shortcut_word": str(r.get("shortcut_word") or ""),
        }
        for r in know.get("routines") or []
    ]
    return {
        "ok": True,
        "read_only": True,
        "local_only": True,
        "knowledge": know,
        "settings": st.to_dict(),
        "routines": routines,
        "routines_count": len(routines),
        "suggestions": [s.to_dict() for s in eng.get_suggestions()],
        "prewarm": eng.plan_prewarm().to_dict(),
        "shortcuts": shortcuts,
        "shortcuts_count": len(shortcuts),
        "do_not_learn": list(st.do_not_learn_keys),
        "reset_confirm": {"action": RESET_ACTION, "target": RESET_TARGET},
    }


def get_personal_live(base_dir: Path | str) -> tuple[int, dict[str, Any]]:
    """GET /api/personal/live — strictly read-only."""
    return 200, personal_snapshot(base_dir)


def bind_personal_shortcut(base_dir: Path | str, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """POST /api/personal/shortcut — bind phrase -> routine_key."""
    phrase = _clean_text(data.get("phrase"))
    if phrase is None:
        return 400, {"ok": False, "error": "invalid_phrase", "reason": "Phrase must be 1-120 characters."}
    routine_key = _clean_text(data.get("routine_key"))
    if routine_key is None:
        return 400, {"ok": False, "error": "invalid_routine_key", "reason": "Routine key must be 1-120 characters."}
    eng = personal_engine(base_dir)
    if not eng.bind_shortcut(phrase, routine_key):
        return 400, {
            "ok": False,
            "error": "unknown_routine",
            "reason": f"No learned routine with key '{routine_key}'. Nothing was bound.",
        }
    snap = personal_snapshot(base_dir)
    snap["bound"] = {"phrase": phrase.lower(), "routine_key": routine_key}
    snap["message"] = f"Shortcut '{phrase.lower()}' now means routine '{routine_key}'."
    return 200, snap


def update_personal_settings(base_dir: Path | str, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """POST /api/personal/settings — reversible enabled / paused toggles."""
    updates: dict[str, bool] = {}
    for field in ("enabled", "paused"):
        if field in data:
            if not isinstance(data[field], bool):
                return 400, {"ok": False, "error": "invalid_setting", "reason": f"'{field}' must be true or false."}
            updates[field] = bool(data[field])
    if not updates:
        return 400, {"ok": False, "error": "no_settings", "reason": "Provide 'enabled' and/or 'paused' as booleans."}
    eng = personal_engine(base_dir)
    st = eng.settings()
    for field, value in updates.items():
        setattr(st, field, value)
    eng.save_settings(st)
    snap = personal_snapshot(base_dir)
    state = "on" if st.enabled and not st.paused else "off"
    snap["message"] = f"Personal learning is {state}" + (" (paused)" if st.paused and st.enabled else "") + "."
    return 200, snap


def _require_reset_confirmation(
    base_dir: Path | str,
    data: dict[str, Any],
    approval_token: str | None,
    confirmation_store: Any,
    permission_broker: Any,
) -> tuple[int, dict[str, Any]] | None:
    tok = (approval_token or "").strip()
    if not tok:
        return 403, {
            "ok": False,
            "error": "approval_token_required",
            "reason": "Blind confirmed=true calls are rejected. Complete the two-step confirmation for personal_reset.",
            "requires_confirm": True,
        }
    if data.get("confirmed") is not True:
        return 403, {
            "ok": False,
            "error": "permission_denied",
            "reason": "Explicit confirmation (confirmed=true) is required for personal_reset.",
            "requires_confirm": True,
        }
    if confirmation_store is None or not confirmation_store.consume_approval(tok, RESET_ACTION, RESET_TARGET):
        return 403, {
            "ok": False,
            "error": "invalid_approval_token",
            "reason": "Approval token is invalid, expired, already used, or bound to a different action.",
            "requires_confirm": True,
        }
    broker = make_scoped_approval_broker(Path(base_dir), base_broker=permission_broker)
    decision = broker.authorize(RESET_ACTION, "confirm", {"target": RESET_TARGET}, "reset learned personal routines")
    if not decision.allowed:
        return 403, {"ok": False, "error": "permission_denied", "reason": decision.reason, "requires_confirm": True}
    return None


def personal_forget(
    base_dir: Path | str,
    data: dict[str, Any],
    *,
    approval_token: str | None = None,
    confirmation_store: Any = None,
    permission_broker: Any = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/personal/forget — forget | dont_learn | reset (two-step confirmed)."""
    mode = str(data.get("mode") or "forget").strip().lower()
    if mode not in ("forget", "dont_learn", "reset"):
        return 400, {"ok": False, "error": "invalid_mode", "reason": "mode must be forget, dont_learn or reset."}
    eng = personal_engine(base_dir)
    if mode == "reset":
        denied = _require_reset_confirmation(base_dir, data, approval_token, confirmation_store, permission_broker)
        if denied is not None:
            return denied
        eng.reset()
        snap = personal_snapshot(base_dir)
        snap["mode"] = "reset"
        snap["message"] = "All learned routines and shortcuts were reset. Learning settings were kept."
        return 200, snap

    key = _clean_text(data.get("key"))
    if key is None:
        return 400, {"ok": False, "error": "invalid_key", "reason": "Provide a routine key or shortcut (1-120 characters)."}
    if mode == "dont_learn":
        eng.dont_learn(key)
        message = f"Forgot '{key}' and will not learn it again."
        removed = True
    else:
        removed = eng.forget(key)
        message = f"Forgot '{key}'." if removed else f"Nothing learned matched '{key}'."
    snap = personal_snapshot(base_dir)
    snap["mode"] = mode
    snap["key"] = key
    snap["removed"] = bool(removed)
    snap["message"] = message
    return 200, snap


# ------------------------------------------------------------------ trust verifier


def _sensitive_path_reason(p: Path) -> str:
    parts = [part.lower() for part in p.parts]
    if any(part in _SENSITIVE_DIRS for part in parts):
        return "sensitive folder"
    if len(parts) >= 2 and parts[-2] == ".config" and parts[-1] == "gcloud":
        return "sensitive folder"
    name = p.name.lower()
    if name in _SENSITIVE_NAMES or name.endswith(_SENSITIVE_SUFFIXES) or name.startswith(_SENSITIVE_PREFIXES):
        return "sensitive file"
    resolved = str(p)
    if any(resolved == root or resolved.startswith(root + "/") for root in _SYSTEM_ROOTS):
        return "system path"
    return ""


def resolve_verify_file(base_dir: Path | str, raw: Any, field: str) -> tuple[Path | None, str]:
    """Validate a user-supplied file path for read-only verification."""
    if not isinstance(raw, str) or not raw.strip():
        return None, f"{field} is required."
    text = raw.strip()
    if "\x00" in text or len(text) > 4096:
        return None, f"{field} is invalid."
    candidate = Path(text).expanduser()
    if ".." in candidate.parts:
        return None, f"{field} must not contain '..'."
    if not candidate.is_absolute():
        candidate = Path(base_dir) / candidate
    try:
        lst = os.lstat(candidate)
    except (OSError, ValueError):
        return None, f"{field} does not exist."
    if stat.S_ISLNK(lst.st_mode):
        try:
            target = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            return None, f"{field} is a broken symlink."
        reason = _sensitive_path_reason(target) or _sensitive_path_reason(candidate)
        if reason:
            return None, f"{field} is a symlink to a {reason}; refusing to read it."
        candidate = target
    else:
        try:
            real = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            return None, f"{field} does not exist."
        reason = _sensitive_path_reason(candidate) or _sensitive_path_reason(real)
        if reason:
            return None, f"{field} points to a {reason}; refusing to read it."
    try:
        st = os.stat(candidate)
    except OSError:
        return None, f"{field} cannot be read."
    if stat.S_ISDIR(st.st_mode):
        return None, f"{field} is a directory, not a file."
    if not stat.S_ISREG(st.st_mode):
        return None, f"{field} is not a regular file."
    return candidate, ""


def _load_provenance(path: Path) -> tuple[dict[str, Any] | None, str]:
    try:
        if path.stat().st_size > _MAX_PROVENANCE_BYTES:
            return None, "Provenance file is too large."
        env = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None, "Provenance file is not valid JSON."
    if not isinstance(env, dict):
        return None, "Provenance file is not a JSON object."
    return env, ""


def verify_artifact_live(base_dir: Path | str, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """POST /api/trust/verify — read-only SHA-256 and provenance verification."""
    artifact, err = resolve_verify_file(base_dir, data.get("artifact_path"), "artifact_path")
    if artifact is None:
        return 400, {"ok": False, "error": "invalid_artifact_path", "reason": err}
    expected_raw = data.get("expected_sha256")
    expected: str | None = None
    if expected_raw not in (None, ""):
        if not isinstance(expected_raw, str) or not _SHA256_RE.match(expected_raw.strip()):
            return 400, {"ok": False, "error": "invalid_expected_sha256", "reason": "expected_sha256 must be 64 hex characters."}
        expected = expected_raw.strip().lower()
    prov_path: Path | None = None
    envelope: dict[str, Any] | None = None
    if data.get("provenance_path") not in (None, ""):
        prov_path, perr = resolve_verify_file(base_dir, data.get("provenance_path"), "provenance_path")
        if prov_path is None:
            return 400, {"ok": False, "error": "invalid_provenance_path", "reason": perr}
        envelope, lerr = _load_provenance(prov_path)
        if envelope is None:
            return 400, {"ok": False, "error": "invalid_provenance", "reason": lerr}

    try:
        digest = sha256_file(artifact)
        size = artifact.stat().st_size
    except OSError:
        return 400, {"ok": False, "error": "unreadable_artifact", "reason": "artifact_path could not be read."}

    checks: list[str] = [f"SHA-256 computed locally: {digest}"]
    verdicts: list[bool] = []
    expected_match: bool | None = None
    if expected is not None:
        expected_match = digest == expected
        verdicts.append(expected_match)
        checks.append("Expected SHA-256 matches." if expected_match else "Expected SHA-256 does NOT match.")

    provenance: dict[str, Any] | None = None
    trust: dict[str, Any] | None = None
    if envelope is not None and prov_path is not None:
        prov_ok, prov_msg = verify_provenance(envelope, artifact_path=artifact)
        provenance = {"path": str(prov_path), "ok": bool(prov_ok), "message": prov_msg}
        verdicts.append(bool(prov_ok))
        checks.append(prov_msg)
        try:
            trust = verify_artifact(artifact, provenance_path=prov_path).to_dict()
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            trust = {"ok": False, "explanation": f"Trust report unavailable: {type(exc).__name__}"}
        if trust is not None and trust.get("sha256") and trust.get("sha256") != digest:
            verdicts.append(False)

    if not verdicts:
        verdict = "digest_only"
        explanation = (
            f"SHA-256 is {digest}. No expected hash or provenance was provided, so authenticity "
            "cannot be confirmed. Compare this digest with a trusted published value."
        )
    elif all(verdicts):
        verdict = "verified"
        explanation = "Verified: " + " ".join(checks[1:])
    else:
        verdict = "mismatch"
        explanation = "NOT verified: " + " ".join(c for c in checks[1:] if "NOT" in c or "INVALID" in c or "mismatch" in c or "not" in c.lower())
        if explanation == "NOT verified: ":
            explanation = "NOT verified: " + " ".join(checks[1:])

    return 200, {
        "ok": True,
        "read_only": True,
        "executed": False,
        "artifact_path": str(artifact),
        "artifact_name": artifact.name,
        "size_bytes": size,
        "sha256": digest,
        "expected_sha256": expected,
        "expected_match": expected_match,
        "provenance": provenance,
        "trust_report": trust,
        "verdict": verdict,
        "verified": verdict == "verified",
        "checks": checks,
        "explanation": explanation,
    }
