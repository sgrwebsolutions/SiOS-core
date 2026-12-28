"""Personal Plain-English Recipes & One-Click Workflows (ADR 0127).

Lets everyday users save and run named multi-step plain-English routines
("Morning Brief", "Deep Work", "Safe Cleanup Check", "Game Readiness", or
custom workflows) strictly through `human_orchestrator` with zero code,
zero shell execution, and preview-first single-use confirmation tokens for
any recipe containing state-changing steps.

Design & Safety Invariants:
- 100% offline, zero sudo, zero shell=True, zero eval/exec.
- Privacy-first local store: SIOS_HOME/personal_recipes.json (0o600 atomic writes,
  secret-pattern scrubbed, capped at MAX_CUSTOM_RECIPES = 30).
- Every recipe executes strictly through `sios.core.human_orchestrator`.
- Mutating recipes NEVER run without a valid single-use confirm_token issued
  by `preview_recipe` (TTL 15 minutes).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_CUSTOM_RECIPES = 30
MAX_PENDING_TOKENS = 20
CONFIRM_TOKEN_TTL_SECONDS = 900  # 15 minutes
_STORE_FILENAME = "personal_recipes.json"

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ghp_[A-Za-z0-9]{10,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{10,}"),
    re.compile(r"sk-[A-Za-z0-9]{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"(?i)(?:bearer\s+)[A-Za-z0-9._\-]{12,}"),
    re.compile(r"(?i)(?:password|passwd|secret|token|api[_-]?key)\s*[:=]\s*\S+"),
)

BUILTIN_RECIPES: tuple[dict[str, Any], ...] = (
    {
        "id": "morning-brief",
        "name": "Morning Brief",
        "description": "Check PC health, see where you left off, and view Today Hub suggestions.",
        "prompt": "check my pc health, then show where I left off, then what should I do today",
        "builtin": True,
    },
    {
        "id": "deep-work",
        "name": "Deep Work",
        "description": "Check battery and thermals, show where you left off, plus a Focus Shield preview hint.",
        "prompt": "check battery and thermals and show where I left off",
        "builtin": True,
        "hint": "Tip: open Rewind & Focus or ask 'start focus session' when you are ready to silence distractions.",
    },
    {
        "id": "safe-cleanup-check",
        "name": "Safe Cleanup Check",
        "description": "Run a read-only PC health checkup and inspect startup speed.",
        "prompt": "check my pc health and check startup speed",
        "builtin": True,
    },
    {
        "id": "game-readiness",
        "name": "Game Readiness",
        "description": "Check battery and thermals and see what apps and games are ready.",
        "prompt": "check battery and thermals and see what apps are ready",
        "builtin": True,
    },
)

_BUILTIN_BY_ID: dict[str, dict[str, Any]] = {r["id"]: r for r in BUILTIN_RECIPES}
_BUILTIN_NAMES_LOWER: set[str] = {r["name"].lower() for r in BUILTIN_RECIPES}


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _resolve_root(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home).expanduser()
    env = os.environ.get("SIOS_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".sios"


def _store_path(sios_home: Path | str | None = None) -> Path:
    return _resolve_root(sios_home) / _STORE_FILENAME


def _scrub_text(value: Any, max_len: int = 240) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    text = re.sub(r"\s+", " ", text)
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[redacted]", text)
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    if not slug:
        slug = "recipe"
    return slug[:48]


def _default_store() -> dict[str, Any]:
    return {
        "version": 1,
        "custom_recipes": [],
        "stats": {},
        "pending_tokens": {},
        "updated_at": _now_iso(),
    }


def _prune_tokens(tokens: Any, now_ts: float | None = None) -> dict[str, dict[str, Any]]:
    if not isinstance(tokens, dict):
        return {}
    now = time.time() if now_ts is None else now_ts
    live: list[tuple[str, dict[str, Any]]] = []
    for tok, info in tokens.items():
        if not isinstance(tok, str) or not isinstance(info, dict):
            continue
        exp = float(info.get("expires_at") or 0.0)
        rid = str(info.get("recipe_id") or "").strip()
        if rid and exp > now:
            live.append((tok, {"recipe_id": rid, "expires_at": exp}))
    live.sort(key=lambda kv: kv[1]["expires_at"], reverse=True)
    return dict(live[:MAX_PENDING_TOKENS])


def _load_store(sios_home: Path | str | None = None) -> dict[str, Any]:
    path = _store_path(sios_home)
    if not path.is_file():
        return _default_store()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return _default_store()
        custom_raw = raw.get("custom_recipes")
        custom: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        if isinstance(custom_raw, list):
            for entry in custom_raw[:MAX_CUSTOM_RECIPES]:
                if not isinstance(entry, dict):
                    continue
                rid = _slugify(str(entry.get("id") or entry.get("name") or ""))
                name = _scrub_text(entry.get("name"), max_len=80)
                prompt = _scrub_text(entry.get("prompt"), max_len=280)
                if not name or not prompt or rid in _BUILTIN_BY_ID or rid in seen_ids:
                    continue
                seen_ids.add(rid)
                custom.append(
                    {
                        "id": rid,
                        "name": name,
                        "description": _scrub_text(entry.get("description"), max_len=180),
                        "prompt": prompt,
                        "builtin": False,
                        "created_at": str(entry.get("created_at") or _now_iso()),
                    }
                )
        stats_raw = raw.get("stats")
        stats: dict[str, dict[str, Any]] = {}
        if isinstance(stats_raw, dict):
            for rid, st in stats_raw.items():
                if isinstance(rid, str) and isinstance(st, dict):
                    stats[rid] = {
                        "run_count": max(0, int(st.get("run_count") or 0)),
                        "last_run_at": str(st.get("last_run_at") or "") or None,
                    }
        return {
            "version": 1,
            "custom_recipes": custom,
            "stats": stats,
            "pending_tokens": _prune_tokens(raw.get("pending_tokens")),
            "updated_at": str(raw.get("updated_at") or _now_iso()),
        }
    except (OSError, ValueError, TypeError):
        return _default_store()


def _save_store(store: dict[str, Any], sios_home: Path | str | None = None) -> Path:
    root = _resolve_root(sios_home)
    root.mkdir(parents=True, exist_ok=True)
    path = root / _STORE_FILENAME
    store["pending_tokens"] = _prune_tokens(store.get("pending_tokens"))
    store["updated_at"] = _now_iso()
    payload = json.dumps(store, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".personal_recipes_", suffix=".tmp", dir=str(root))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(path))
        os.chmod(path, 0o600)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _hydrate_recipe(raw: dict[str, Any], stats: dict[str, dict[str, Any]]) -> dict[str, Any]:
    rid = str(raw["id"])
    st = stats.get(rid) or {}
    item: dict[str, Any] = {
        "id": rid,
        "name": str(raw["name"]),
        "description": str(raw.get("description") or ""),
        "prompt": str(raw["prompt"]),
        "builtin": bool(raw.get("builtin", False)),
        "run_count": int(st.get("run_count") or 0),
        "last_run_at": st.get("last_run_at") or None,
    }
    if raw.get("hint"):
        item["hint"] = str(raw["hint"])
    return item


def _find_recipe(
    recipe_id_or_name: str,
    store: dict[str, Any],
) -> dict[str, Any] | None:
    needle = _scrub_text(recipe_id_or_name, max_len=96).strip()
    if not needle:
        return None
    low = needle.lower()
    slug = _slugify(needle)
    stats = store.get("stats") or {}

    for b in BUILTIN_RECIPES:
        if b["id"] == low or b["id"] == slug or b["name"].lower() == low:
            return _hydrate_recipe(b, stats)
    for c in store.get("custom_recipes") or []:
        if c["id"] == low or c["id"] == slug or str(c["name"]).lower() == low:
            return _hydrate_recipe(c, stats)
    return None


def _plan_prompt(
    prompt: str,
    *,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    from sios.core.human_orchestrator import run_orchestrated_request

    return run_orchestrated_request(
        prompt,
        execute_readonly=False,
        sios_home=sios_home,
        home_dir=home_dir,
    )


def _format_plain_summary(
    recipe: dict[str, Any],
    orch_result: dict[str, Any],
    *,
    preview_only: bool,
    requires_confirmation: bool,
) -> str:
    steps = orch_result.get("steps") or []
    labels = [str(s.get("label") or "Step") for s in steps]
    header = (
        f"Preview of '{recipe['name']}' ({len(steps)} step(s): " + ", ".join(labels) + ")."
        if preview_only
        else f"Ran '{recipe['name']}' ({len(steps)} step(s))."
    )
    parts = [header]
    if requires_confirmation:
        parts.append(
            "One or more steps change local state, so nothing was modified yet. "
            "Confirm with the single-use confirm_token to proceed."
        )
    combined = str(orch_result.get("combined_reply") or "").strip()
    if combined:
        parts.append(combined)
    if recipe.get("hint"):
        parts.append(str(recipe["hint"]))
    return "\n".join(parts)


def list_recipes(sios_home: Path | str | None = None) -> dict[str, Any]:
    """Return built-in and custom personal recipes sorted cleanly."""
    store = _load_store(sios_home)
    stats = store.get("stats") or {}
    builtins = [_hydrate_recipe(r, stats) for r in BUILTIN_RECIPES]
    customs = sorted(
        (_hydrate_recipe(r, stats) for r in (store.get("custom_recipes") or [])),
        key=lambda r: str(r["name"]).lower(),
    )
    all_recipes = [*builtins, *customs]
    return {
        "ok": True,
        "count": len(all_recipes),
        "builtin_count": len(builtins),
        "custom_count": len(customs),
        "max_custom": MAX_CUSTOM_RECIPES,
        "recipes": all_recipes,
    }



_RECIPE_FORBIDDEN_RE = re.compile(
    r"(?:"
    r"\bsudo\b|\beval\s*\(|\bexec\s*\(|\brm\s+-[a-z]*r[a-z]*f|\bmkfs\b|\bdd\s+if="
    r"|protected_manifest\.json|src/sios/|/etc/shadow|/etc/passwd|/boot/|/usr/|/sys/|/proc/"
    r"|\$\(|\x60[^\x60]+\x60|\|\s*(?:sh|bash|zsh)\b"
    r")",
    re.I,
)


def validate_recipe_safety(name: str, prompt: str) -> tuple[bool, str]:
    """Reject any personal recipe that targets protected core files, secret paths, or unsafe shell ops."""
    combined = f"{name or ''} {prompt or ''}".strip()
    if _RECIPE_FORBIDDEN_RE.search(combined):
        return (
            False,
            "That recipe was blocked because personal recipes cannot touch protected core files, system paths, or privileged commands.",
        )
    try:
        from sios.memory.adaptive import contains_secret

        has_sec, reason = contains_secret(combined)
        if has_sec:
            return False, f"That recipe was blocked because it contains sensitive data ({reason})."
    except ImportError:
        pass
    try:
        from sios.security.guard import is_secret_path

        if is_secret_path(prompt or "")[0]:
            return False, "That recipe was blocked because personal recipes cannot access private key or secret paths."
        for tok in re.findall(r"(?:~|/)[\w./~_-]+|\.[a-z0-9_-]+(?:/[\w./_-]+)+", combined, re.I):
            blocked, _why = is_secret_path(tok)
            if blocked:
                return False, "That recipe was blocked because personal recipes cannot access private key or secret paths."
            try:
                from sios.protected import agent_may_write, is_system_protected

                p = Path(tok).expanduser()
                if is_system_protected(p):
                    return False, "That recipe was blocked because it references a protected system path."
                allowed, _why_w = agent_may_write(p)
                if not allowed:
                    return False, "That recipe was blocked because personal recipes cannot modify protected core files."
            except ImportError:
                pass
    except ImportError:
        pass
    return True, "ok"

def save_recipe(
    name: str,
    prompt: str,
    description: str = "",
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Save or update a custom plain-English recipe with orchestrator plan pre-validation."""
    clean_name = _scrub_text(name, max_len=80)
    clean_prompt = _scrub_text(prompt, max_len=280)
    clean_desc = _scrub_text(description, max_len=180)
    if not clean_name:
        return {"ok": False, "error": "empty_name", "message": "Please provide a recipe name."}
    if not clean_prompt:
        return {"ok": False, "error": "empty_prompt", "message": "Please provide a plain-English prompt."}

    safe_ok, safe_msg = validate_recipe_safety(clean_name, clean_prompt)
    if not safe_ok:
        return {
            "ok": False,
            "error": "unsafe_recipe",
            "safety_rejected": True,
            "message": safe_msg,
        }

    rid = _slugify(clean_name)
    if rid in _BUILTIN_BY_ID or clean_name.lower() in _BUILTIN_NAMES_LOWER:
        return {
            "ok": False,
            "error": "builtin_reserved",
            "message": f"'{clean_name}' is a built-in recipe name. Pick a different name for your custom recipe.",
        }

    root = _resolve_root(sios_home)
    store = _load_store(root)
    customs: list[dict[str, Any]] = list(store.get("custom_recipes") or [])

    existing_idx: int | None = None
    for idx, entry in enumerate(customs):
        if entry.get("id") == rid or str(entry.get("name") or "").lower() == clean_name.lower():
            existing_idx = idx
            break

    if existing_idx is None and len(customs) >= MAX_CUSTOM_RECIPES:
        return {
            "ok": False,
            "error": "max_recipes_reached",
            "message": f"You can save up to {MAX_CUSTOM_RECIPES} custom recipes. Delete one before adding another.",
        }

    plan = _plan_prompt(clean_prompt, sios_home=root)
    mutating = int(plan.get("confirmation_needed_count") or 0) > 0
    if not clean_desc:
        step_labels = [str(s.get("label") or "") for s in (plan.get("steps") or []) if s.get("label")]
        clean_desc = (
            "Runs: " + ", ".join(step_labels)
            if step_labels
            else "Custom plain-English SiOS workflow."
        )

    record = {
        "id": rid,
        "name": clean_name,
        "description": clean_desc,
        "prompt": clean_prompt,
        "builtin": False,
        "created_at": _now_iso(),
    }
    if existing_idx is not None:
        record["created_at"] = str(customs[existing_idx].get("created_at") or _now_iso())
        customs[existing_idx] = record
    else:
        customs.append(record)

    store["custom_recipes"] = customs
    _save_store(store, root)
    hydrated = _hydrate_recipe(record, store.get("stats") or {})
    return {
        "ok": True,
        "updated": existing_idx is not None,
        "recipe": hydrated,
        "custom_count": len(customs),
        "plan_preview": {
            "step_count": int(plan.get("step_count") or 0),
            "mutating": mutating,
            "confirmation_needed_count": int(plan.get("confirmation_needed_count") or 0),
            "unmatched_count": int(plan.get("unmatched_count") or 0),
            "steps": list(plan.get("steps") or []),
        },
        "message": f"Saved recipe '{clean_name}' ({int(plan.get('step_count') or 0)} planned step(s)).",
    }


def delete_recipe(
    recipe_id: str,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Delete a custom personal recipe. Built-in starter recipes cannot be deleted."""
    needle = _scrub_text(recipe_id, max_len=96).strip()
    if not needle:
        return {"ok": False, "error": "empty_id", "message": "Please specify a recipe ID or name."}

    low = needle.lower()
    slug = _slugify(needle)
    for b in BUILTIN_RECIPES:
        if b["id"] == low or b["id"] == slug or b["name"].lower() == low:
            return {
                "ok": False,
                "error": "cannot_delete_builtin",
                "message": f"'{b['name']}' is a built-in starter recipe and cannot be deleted.",
            }

    root = _resolve_root(sios_home)
    store = _load_store(root)
    customs: list[dict[str, Any]] = list(store.get("custom_recipes") or [])
    remaining: list[dict[str, Any]] = []
    deleted: dict[str, Any] | None = None
    for entry in customs:
        if deleted is None and (
            entry.get("id") == low
            or entry.get("id") == slug
            or str(entry.get("name") or "").lower() == low
        ):
            deleted = entry
        else:
            remaining.append(entry)

    if deleted is None:
        return {
            "ok": False,
            "error": "recipe_not_found",
            "message": f"Could not find custom recipe '{needle}'.",
        }

    store["custom_recipes"] = remaining
    _save_store(store, root)
    return {
        "ok": True,
        "deleted_id": str(deleted["id"]),
        "deleted_name": str(deleted["name"]),
        "custom_count": len(remaining),
        "message": f"Deleted custom recipe '{deleted['name']}'.",
    }


def preview_recipe(
    recipe_id_or_name: str,
    *,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Preview every step a recipe will run without mutating anything.

    If any step requires confirmation, issues a single-use confirm_token (TTL 15 min).
    """
    root = _resolve_root(sios_home)
    store = _load_store(root)
    recipe = _find_recipe(recipe_id_or_name, store)
    if recipe is None:
        return {
            "ok": False,
            "error": "recipe_not_found",
            "message": f"Recipe '{_scrub_text(recipe_id_or_name, max_len=64)}' not found.",
        }

    safe_ok, safe_msg = validate_recipe_safety(str(recipe.get("name") or ""), str(recipe.get("prompt") or ""))
    if not safe_ok:
        return {
            "ok": False,
            "error": "unsafe_recipe",
            "safety_rejected": True,
            "executed": False,
            "mutated": False,
            "message": safe_msg,
        }

    plan = _plan_prompt(recipe["prompt"], sios_home=root, home_dir=home_dir)
    mutating = int(plan.get("confirmation_needed_count") or 0) > 0
    token: str | None = None
    if mutating:
        token = secrets.token_urlsafe(24)
        pending = dict(store.get("pending_tokens") or {})
        pending[token] = {
            "recipe_id": recipe["id"],
            "expires_at": time.time() + CONFIRM_TOKEN_TTL_SECONDS,
        }
        store["pending_tokens"] = pending
        _save_store(store, root)

    plain_summary = _format_plain_summary(
        recipe,
        plan,
        preview_only=True,
        requires_confirmation=mutating,
    )
    return {
        "ok": True,
        "preview": True,
        "executed": False,
        "mutating": mutating,
        "mutated": False,
        "requires_confirmation": mutating,
        "confirm_token": token,
        "expires_in_seconds": CONFIRM_TOKEN_TTL_SECONDS if mutating else 0,
        "recipe": recipe,
        "steps": list(plan.get("steps") or []),
        "step_count": int(plan.get("step_count") or 0),
        "confirmation_needed_count": int(plan.get("confirmation_needed_count") or 0),
        "plain_summary": plain_summary,
    }


def run_recipe(
    recipe_id_or_name: str,
    *,
    confirm_token: str | None = None,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Run a personal recipe strictly through human_orchestrator with preview-first safety."""
    from sios.core.human_orchestrator import run_orchestrated_request

    root = _resolve_root(sios_home)
    store = _load_store(root)
    recipe = _find_recipe(recipe_id_or_name, store)
    if recipe is None:
        return {
            "ok": False,
            "error": "recipe_not_found",
            "message": f"Recipe '{_scrub_text(recipe_id_or_name, max_len=64)}' not found.",
        }

    plan = _plan_prompt(recipe["prompt"], sios_home=root, home_dir=home_dir)
    mutating = int(plan.get("confirmation_needed_count") or 0) > 0

    if mutating:
        clean_tok = str(confirm_token or "").strip()
        if not clean_tok:
            return preview_recipe(recipe["id"], sios_home=root, home_dir=home_dir)
        pending = dict(store.get("pending_tokens") or {})
        tok_entry = pending.pop(clean_tok, None)
        if not isinstance(tok_entry, dict) or tok_entry.get("recipe_id") != recipe["id"]:
            return {
                "ok": False,
                "error": "invalid_or_expired_confirm_token",
                "executed": False,
                "mutating": True,
                "mutated": False,
                "requires_confirmation": True,
                "recipe": recipe,
                "message": "Invalid, expired, or already-used confirmation token. Preview the recipe again to get a fresh token.",
            }
        if float(tok_entry.get("expires_at") or 0.0) <= time.time():
            store["pending_tokens"] = pending
            _save_store(store, root)
            return {
                "ok": False,
                "error": "invalid_or_expired_confirm_token",
                "executed": False,
                "mutating": True,
                "mutated": False,
                "requires_confirmation": True,
                "recipe": recipe,
                "message": "Confirmation token expired. Preview the recipe again to get a fresh token.",
            }
        store["pending_tokens"] = pending

    orch = run_orchestrated_request(
        recipe["prompt"],
        execute_readonly=True,
        sios_home=root,
        home_dir=home_dir,
    )

    stats = dict(store.get("stats") or {})
    prev = stats.get(recipe["id"]) or {}
    now = _now_iso()
    stats[recipe["id"]] = {
        "run_count": int(prev.get("run_count") or 0) + 1,
        "last_run_at": now,
    }
    store["stats"] = stats
    _save_store(store, root)

    updated_recipe = dict(recipe)
    updated_recipe["run_count"] = stats[recipe["id"]]["run_count"]
    updated_recipe["last_run_at"] = now

    plain_summary = _format_plain_summary(
        updated_recipe,
        orch,
        preview_only=False,
        requires_confirmation=False,
    )
    return {
        "ok": True,
        "executed": True,
        "confirmed": mutating,
        "mutating": mutating,
        "mutated": bool(orch.get("mutated", False)),
        "requires_confirmation": False,
        "recipe": updated_recipe,
        "steps": list(orch.get("steps") or []),
        "step_count": int(orch.get("step_count") or 0),
        "executed_count": int(orch.get("executed_count") or 0),
        "confirmation_needed_count": int(orch.get("confirmation_needed_count") or 0),
        "plain_summary": plain_summary,
    }
