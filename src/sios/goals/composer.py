"""LLM Composer: Tier A (whitelisted primitives) and Tier B (sandboxed script recipes, ADR 0022).

Safety invariants:
1. Tier A (weak PCs / small models < ~7B): composed recipes may ONLY use
   COMPOSER_ALLOWED_ACTIONS (whitelisted safe primitives), dry-run in SimulatedGoalSystem.
2. Tier B (models >= ~7B or good GPU >= 8 GB VRAM, or explicit user opt-in):
   the model may author a small bash/python script recipe ('script_recipe').
   - Static safety checker blocks dangerous patterns (rm -rf /, dd to disks,
     bootloader/EFI changes, curl|sh from unknown hosts, credential files)
     unless explicitly confirmed.
   - Runs ONLY in an isolated sandbox first (bwrap/firejail/unshare/restricted_tempdir),
     with network disabled unless declared, strict timeout, and filesystem diff captured.
   - End-state probe must pass; user sees the plan + readable script summary and confirms
     before real execution under the undo journal.
3. Learned recipes are versioned (auto-incrementing version on update), can be shared
   to Ants (signed, scrubbed) only if the user allows, and MUST re-pass the local
   sandbox on another machine before use.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Callable

from sios.goals.sandbox import (
    SafetyReport,
    SandboxResult,
    check_script_safety,
    run_script_in_sandbox,
    script_sha256,
)
from sios.goals.schema import (
    COMPOSER_ALLOWED_ACTIONS,
    CapabilityRecipe,
    validate_goal_recipe,
)
from sios.goals.system import SimulatedGoalSystem
from sios.hardware import HardwareProfile, detect_hardware
from sios.ants import node, settings as hive_settings
from sios.ants.log import HiveLog
from sios.ants.packet import check_signature, make_packet, packet_id
from sios.ants.scrub import injection_findings, privacy_findings, scrub_value
from sios.paths import ensure_home, sios_home


def learned_recipes_path() -> Path:
    ensure_home()
    return sios_home() / "learned_goal_recipes.json"


def load_learned_recipes() -> dict[str, CapabilityRecipe]:
    path = learned_recipes_path()
    if not path.is_file():
        return {}
    out: dict[str, CapabilityRecipe] = {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        for item in (raw if isinstance(raw, list) else []):
            ok, _ = validate_goal_recipe(item)
            if ok:
                rec = CapabilityRecipe.from_dict(item)
                out[rec.id] = rec
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return out


def save_learned_recipe(recipe: CapabilityRecipe) -> Path:
    ok, err = validate_goal_recipe(recipe.to_dict())
    if not ok:
        raise ValueError(f"Refusing to save invalid learned recipe: {err}")
    existing = load_learned_recipes()
    if recipe.id in existing:
        prev_v = int(existing[recipe.id].version or 1)
        if recipe.version <= prev_v:
            recipe.version = prev_v + 1
    existing[recipe.id] = recipe
    path = learned_recipes_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps([r.to_dict() for r in existing.values()], indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)
    return path


def select_composer_tier(
    hw: HardwareProfile | None = None,
    *,
    model_params_b: float | None = None,
    allow_tier_b: bool = False,
) -> str:
    """Choose Tier A (primitives only) vs Tier B (sandboxed script recipes)."""
    if allow_tier_b:
        return "B"
    if model_params_b is not None and model_params_b >= 7.0:
        return "B"
    hw = hw or detect_hardware()
    vram_gb = max(((g.memory_mb or 0) / 1024.0 for g in hw.gpus), default=0.0)
    if vram_gb >= 8.0:
        return "B"
    return "A"


def _extract_json_object(text: str) -> dict[str, Any] | None:
    text = (text or "").strip()
    fence = chr(96) * 3
    if text.startswith(fence):
        text = re.sub(r"^" + fence + r"(?:json)?\s*", "", text)
        text = re.sub(r"\s*" + fence + r"$", "", text)
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def sandbox_dry_run_recipe(
    recipe: CapabilityRecipe,
    *,
    sandbox_backend: str | None = None,
    timeout_s: float = 15.0,
) -> tuple[bool, str]:
    """Dry-run a composed recipe in an isolated sandbox (SimulatedGoalSystem for Tier A, OS sandbox for Tier B)."""
    if recipe.action == "script_recipe":
        script = str(recipe.params.get("script") or "")
        lang = str(recipe.params.get("language") or "bash")
        safety = check_script_safety(script, lang, allow_network=recipe.allow_network)
        if safety.blocked:
            reasons = "; ".join(f.message for f in safety.findings if f.severity == "block")
            return False, f"Blocked by static safety checker: {reasons}"
        res = run_script_in_sandbox(
            script,
            lang,
            allow_network=recipe.allow_network,
            timeout_s=timeout_s,
            backend=sandbox_backend,
        )
        if not res.ok:
            return False, f"Sandbox failed (exit={res.exit_code}, backend={res.sandbox_backend}): {res.stderr or res.stdout}"
        return True, f"Sandbox passed ({res.sandbox_backend}, diff={res.fs_diff})"

    sandbox = SimulatedGoalSystem(persist=False)
    ok, detail, _ = sandbox.execute_action(recipe.action, recipe.params)
    return ok, detail


def _llm_complete_json(llm_backend: Any, system_prompt: str, user_prompt: str, *, max_tokens: int = 512) -> str:
    """Call llm_backend with structured JSON mode when supported, falling back cleanly for stubs/mocks."""
    msgs = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    try:
        resp = llm_backend.complete(msgs, [], json_mode=True, max_tokens=max_tokens)
    except TypeError:
        resp = llm_backend.complete([{"role": "user", "content": user_prompt}], [])
    return getattr(resp, "text", "") or ""


def _safe_recipe_id(capability: str, prefix: str = "composed") -> str:
    slug = "".join(ch if ch.isalnum() else "_" for ch in capability.lower()).strip("_")[:36] or "goal"
    return f"{prefix}_{slug}"


def compose_recipe(
    capability: str,
    goal_text: str,
    *,
    llm_backend: Any | None = None,
) -> tuple[CapabilityRecipe | None, str]:
    """Tier A: ask the local LLM to compose a safe declarative recipe from whitelisted primitives."""
    if llm_backend is None:
        from sios.llm import select_backend

        llm_backend = select_backend()

    prompt = (
        "Compose ONE JSON recipe object for SiOS Goal Engine.\n"
        f"Missing capability: {capability}\n"
        f"User goal: {goal_text}\n"
        f"Allowed actions ONLY: {', '.join(COMPOSER_ALLOWED_ACTIONS)}\n"
        "Required keys: id, capability, title, working_text, action, params.\n"
        "Return ONLY valid JSON."
    )
    try:
        raw_text = _llm_complete_json(
            llm_backend,
            "You are SiOS's declarative recipe composer. Return ONLY a single valid JSON object matching the requested schema.",
            prompt,
            max_tokens=320,
        )
    except Exception as exc:
        return None, f"Local composer unavailable ({exc})."

    data = _extract_json_object(raw_text)
    if data is None:
        return None, "Could not parse a structured recipe from the local model."

    data["capability"] = str(data.get("capability") or capability)
    data["id"] = str(data.get("id") or _safe_recipe_id(capability, "tier_a"))
    data["title"] = str(data.get("title") or f"Handle {goal_text[:50]}")
    data["working_text"] = str(data.get("working_text") or f"Working on {goal_text[:45]}…")
    if not isinstance(data.get("params"), dict):
        data["params"] = {}
    data["tier"] = "A"
    data["risk_level"] = "confirm"
    data.setdefault("confirmation_reason", "This step was composed by SiOS for your request and sandbox-tested.")

    if data.get("action") not in COMPOSER_ALLOWED_ACTIONS:
        return None, f"Composed action {data.get('action')!r} is not in the safe primitive whitelist."

    ok, err = validate_goal_recipe(data)
    if not ok:
        return None, f"Composed recipe failed schema validation: {err}"

    recipe = CapabilityRecipe.from_dict(data)
    sb_ok, sb_detail = sandbox_dry_run_recipe(recipe)
    if not sb_ok:
        return None, f"Composed recipe failed sandbox dry-run: {sb_detail}"

    recipe.sandbox_verified = True
    recipe.sandbox_backend = "simulated_goal_system"
    return recipe, "Composed and verified in sandbox."


def compose_script_recipe(
    capability: str,
    goal_text: str,
    *,
    llm_backend: Any | None = None,
    hw: HardwareProfile | None = None,
    model_params_b: float | None = None,
    allow_tier_b: bool = False,
    confirm_dangerous: bool = False,
    sandbox_backend: str | None = None,
    timeout_s: float = 15.0,
    end_state_probe: Callable[[SandboxResult], tuple[bool, str]] | None = None,
    max_retries: int = 2,
) -> tuple[CapabilityRecipe | None, str, dict[str, Any]]:
    """Tier B: compose a small bash/python script recipe, safety-check it, run it in a real sandbox,
    capture its filesystem diff, verify end-state probe, and return a confirmation-gated recipe."""
    tier = select_composer_tier(hw, model_params_b=model_params_b, allow_tier_b=allow_tier_b)
    if tier != "B":
        rec, msg = compose_recipe(capability, goal_text, llm_backend=llm_backend)
        return rec, f"Tier A selected ({msg})", {"tier": "A"}

    if llm_backend is None:
        from sios.llm import select_backend

        llm_backend = select_backend()

    base_prompt = (
        "Compose ONE Tier B script recipe JSON for SiOS Goal Engine.\n"
        f"Missing capability: {capability}\n"
        f"User goal: {goal_text}\n"
        "Rules for the script:\n"
        "- Prefer python3 or bash using standard Linux CLI tools.\n"
        "- NEVER use sudo, rm -rf /, curl|sh, dd to /dev/, or exfiltrate secrets.\n"
        "- The script will be dry-run verified inside an isolated sandbox with no root and no network unless allow_network=true.\n"
        "- Make it safe and idempotent: if a target file or desktop/hardware daemon isn't present in the sandbox, print a clear status message and exit 0 rather than crashing.\n"
        'Return ONLY JSON: {"id": "recipe_slug", "capability": "' + capability + '", "title": "Short title", '
        '"working_text": "Doing task...", "action": "script_recipe", "allow_network": false, '
        '"params": {"language": "bash", "script": "#!/usr/bin/env bash\nset -e\n..."}}'
    )

    last_err = ""
    last_meta: dict[str, Any] = {"tier": "B", "attempts": 0}
    data: dict[str, Any] | None = None
    safety: SafetyReport | None = None
    sb: SandboxResult | None = None
    allow_net = False
    script = ""

    attempts = max(1, int(max_retries) + 1)
    for attempt in range(1, attempts + 1):
        last_meta["attempts"] = attempt
        prompt = base_prompt
        if last_err:
            prompt += (
                f"\n\nPrevious attempt #{attempt - 1} failed with: {last_err}\n"
                "Fix the root cause and return a corrected, safe JSON recipe."
            )
        try:
            raw_text = _llm_complete_json(
                llm_backend,
                "You are SiOS's safe script recipe composer. Return ONLY a single valid JSON object with a minimal, safe, sandbox-testable bash or python script.",
                prompt,
                max_tokens=512,
            )
        except Exception as exc:
            return None, f"Local composer unavailable ({exc}).", last_meta

        cand = _extract_json_object(raw_text)
        if cand is None:
            last_err = "Could not parse a structured script recipe from the local model."
            continue

        cand["capability"] = str(cand.get("capability") or capability)
        cand["id"] = str(cand.get("id") or _safe_recipe_id(capability, "tier_b"))
        cand["title"] = str(cand.get("title") or f"Run solution for {goal_text[:50]}")
        cand["working_text"] = str(cand.get("working_text") or f"Running solution for {goal_text[:45]}…")
        cand["action"] = "script_recipe"
        cand["tier"] = "B"
        cand["risk_level"] = "confirm"
        allow_net = bool(cand.get("allow_network", False))
        params = dict(cand.get("params") or {})
        script = str(params.get("script") or cand.get("script") or "")
        language = str(params.get("language") or cand.get("language") or "bash").lower()
        if language not in ("bash", "python"):
            language = "python" if "import " in script or "python" in language else "bash"
        params["language"] = language
        params["script"] = script
        cand["params"] = params
        if not script.strip():
            last_err = "Composed JSON had an empty script."
            continue

        safety = check_script_safety(script, language, allow_network=allow_net)
        last_meta["safety"] = safety.to_dict()
        if safety.blocked and not confirm_dangerous:
            reasons = "; ".join(f.message for f in safety.findings if f.severity == "block")
            # Do not retry if static safety explicitly blocked dangerous operations
            return None, f"Script blocked by static safety checker: {reasons}", last_meta

        sb = run_script_in_sandbox(
            script,
            language,
            allow_network=allow_net,
            timeout_s=timeout_s,
            backend=sandbox_backend,
        )
        last_meta["sandbox"] = sb.to_dict()
        if sb.ok:
            data = cand
            break
        last_err = f"Script failed in sandbox ({sb.sandbox_backend}): {sb.stderr or sb.stdout}"

    if data is None or safety is None or sb is None or not sb.ok:
        return None, last_err or "Could not compose a working script recipe.", last_meta

    if end_state_probe is not None:
        probe_ok, probe_msg = end_state_probe(sb)
        if not probe_ok:
            return (
                None,
                f"End-state probe did not pass after sandbox run: {probe_msg}",
                {"tier": "B", "safety": safety.to_dict(), "sandbox": sb.to_dict()},
            )

    data["allow_network"] = allow_net
    data["sandbox_verified"] = True
    data["sandbox_backend"] = sb.sandbox_backend
    data["script_sha256"] = script_sha256(script)
    data["script_summary"] = safety.readable_summary
    data["confirmation_reason"] = (
        f"{safety.readable_summary} Sandbox verified ({sb.sandbox_backend}); "
        f"created={len(sb.fs_diff['created'])}, modified={len(sb.fs_diff['modified'])}."
    )

    ok, err = validate_goal_recipe(data)
    if not ok:
        return None, f"Composed script recipe failed schema validation: {err}", {"tier": "B"}

    recipe = CapabilityRecipe.from_dict(data)
    return (
        recipe,
        f"Composed Tier B script recipe and verified in {sb.sandbox_backend} sandbox.",
        {"tier": "B", "attempts": last_meta["attempts"], "safety": safety.to_dict(), "sandbox": sb.to_dict()},
    )


# ---- Ants sharing for learned goal recipes (signed, scrubbed, re-sandboxed on import) ----

def share_learned_recipe_to_ants(
    recipe: CapabilityRecipe,
    *,
    log_dir: Path | None = None,
    bypass_gate: bool = False,
) -> dict[str, Any]:
    """Share a sandbox-verified learned recipe to Ants (signed, scrubbed) only if user allows."""
    if not bypass_gate:
        blocked = node.publish_gate()
        if blocked:
            return {"status": "blocked", "reason": blocked}

    if not recipe.sandbox_verified:
        return {"status": "rejected", "reason": "Only sandbox-verified recipes may be shared to Ants."}

    body, _ = scrub_value(recipe.to_dict())
    ok, err = validate_goal_recipe(body)
    if not ok:
        return {"status": "rejected", "reason": f"Invalid recipe after scrubbing: {err}"}
    if privacy_findings(body):
        return {"status": "rejected", "reason": "Recipe still contains personal data after scrubbing."}
    if recipe.action != "script_recipe" and injection_findings(body):
        return {"status": "rejected", "reason": "Recipe contains instruction-like text."}
    if recipe.action == "script_recipe":
        safety = check_script_safety(
            str(body["params"].get("script") or ""),
            str(body["params"].get("language") or "bash"),
            allow_network=bool(body.get("allow_network", False)),
        )
        if safety.blocked:
            return {"status": "rejected", "reason": "Script recipe failed static safety check."}

    signer = hive_settings.identity()
    tier = hive_settings.hardware_class()
    pkt = make_packet(signer, "goal_recipe", tier, body)
    log = HiveLog(log_dir) if log_dir else node.open_log()
    log.ensure()
    entry = log.append(pkt)
    pid = packet_id(pkt)
    try:
        hive_settings.sharing_log("goal_recipe", f"Shared {recipe.id} v{recipe.version}", packet_id=pid)
    except Exception:
        pass
    return {"status": "shared", "packet_id": pid, "entry": entry, "packet": pkt}


def import_ants_recipe(
    packet: dict[str, Any],
    *,
    sandbox_backend: str | None = None,
    timeout_s: float = 15.0,
) -> tuple[bool, CapabilityRecipe | None, str]:
    """Verify an Ants goal_recipe packet and ALWAYS re-pass the local sandbox before allowing use."""
    ok, why = check_signature(packet)
    if not ok:
        return False, None, f"Invalid signature: {why}"
    if packet.get("type") != "goal_recipe":
        return False, None, "Not a goal_recipe packet"

    body = dict(packet.get("body") or {})
    if privacy_findings(body):
        return False, None, "Packet contains personal data"
    ok, err = validate_goal_recipe(body)
    if not ok:
        return False, None, f"Invalid recipe schema: {err}"

    # Never trust the sender's sandbox_verified flag; re-verify locally!
    body["sandbox_verified"] = False
    body["risk_level"] = "confirm"
    recipe = CapabilityRecipe.from_dict(body)

    sb_ok, sb_detail = sandbox_dry_run_recipe(
        recipe,
        sandbox_backend=sandbox_backend,
        timeout_s=timeout_s,
    )
    if not sb_ok:
        return False, None, f"Refused imported Ants recipe (failed local sandbox): {sb_detail}"

    recipe.sandbox_verified = True
    return True, recipe, f"Imported and locally sandbox-verified ({sb_detail})."
