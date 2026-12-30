"""Command-line interface for SiOS."""

from __future__ import annotations

import json
import os
import sys

from sios import __version__


def build_agent(*args, **kwargs):
    from sios.agent import build_agent as _build_agent
    return _build_agent(*args, **kwargs)


def load_config(*args, **kwargs):
    from sios.config import load_config as _load_config
    return _load_config(*args, **kwargs)


def run_first_boot(*args, **kwargs):
    from sios.config import run_first_boot as _run_first_boot
    return _run_first_boot(*args, **kwargs)


def recover(*args, **kwargs):
    from sios.core.recovery import recover as _recover
    return _recover(*args, **kwargs)


def run_demo(*args, **kwargs):
    from sios.demo import run_demo as _run_demo
    return _run_demo(*args, **kwargs)


def adapt(*args, **kwargs):
    from sios.hardware import adapt as _adapt
    return _adapt(*args, **kwargs)


def detect_hardware(*args, **kwargs):
    from sios.hardware import detect_hardware as _detect_hardware
    return _detect_hardware(*args, **kwargs)


def dump_profile(*args, **kwargs):
    from sios.hardware import dump_profile as _dump_profile
    return _dump_profile(*args, **kwargs)


def format_hardware_report(*args, **kwargs):
    from sios.hardware import format_hardware_report as _format_hardware_report
    return _format_hardware_report(*args, **kwargs)


def read_log(*args, **kwargs):
    from sios.improve import read_log as _read_log
    return _read_log(*args, **kwargs)


def rollback_last(*args, **kwargs):
    from sios.improve import rollback_last as _rollback_last
    return _rollback_last(*args, **kwargs)


def run_improvement_cycle(*args, **kwargs):
    from sios.improve import run_improvement_cycle as _run_improvement_cycle
    return _run_improvement_cycle(*args, **kwargs)


def build_plan(*args, **kwargs):
    from sios.installer import build_plan as _build_plan
    return _build_plan(*args, **kwargs)


def execute_plan(*args, **kwargs):
    from sios.installer import execute_plan as _execute_plan
    return _execute_plan(*args, **kwargs)


def contribute_improvements(*args, **kwargs):
    from sios.modes import contribute_improvements as _contribute_improvements
    return _contribute_improvements(*args, **kwargs)


def mode_status(*args, **kwargs):
    from sios.modes import mode_status as _mode_status
    return _mode_status(*args, **kwargs)


def pull_improvements(*args, **kwargs):
    from sios.modes import pull_improvements as _pull_improvements
    return _pull_improvements(*args, **kwargs)


def set_contribute(*args, **kwargs):
    from sios.modes import set_contribute as _set_contribute
    return _set_contribute(*args, **kwargs)


def set_mode(*args, **kwargs):
    from sios.modes import set_mode as _set_mode
    return _set_mode(*args, **kwargs)


def set_mother_remote(*args, **kwargs):
    from sios.modes import set_mother_remote as _set_mother_remote
    return _set_mother_remote(*args, **kwargs)


def add_hive_parser(*args, **kwargs):
    from sios.ants.cli import add_parser as _add_hive_parser
    return _add_hive_parser(*args, **kwargs)


def add_updates_parsers(*args, **kwargs):
    from sios.updates.cli import add_updates_parsers as _add_updates_parsers
    return _add_updates_parsers(*args, **kwargs)


def add_games_parser(*args, **kwargs):
    from sios.games.cli import add_games_parser as _add_games_parser
    return _add_games_parser(*args, **kwargs)


def add_files_parser(*args, **kwargs):
    from sios.files.cli import add_files_parser as _add_files_parser
    return _add_files_parser(*args, **kwargs)


def add_workspace_parsers(*args, **kwargs):
    from sios.workspace.cli import add_workspace_parsers as _add_workspace_parsers
    return _add_workspace_parsers(*args, **kwargs)


def ensure_home(*args, **kwargs):
    from sios.paths import ensure_home as _ensure_home
    return _ensure_home(*args, **kwargs)


def __getattr__(name: str):
    if name == "Path":
        from pathlib import Path

        return Path
    if name in ("CHOICE_DUAL", "CHOICE_REPLACE"):
        from sios import installer as _installer
        return getattr(_installer, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _print(text: str = "") -> None:
    print(text)


def cmd_hardware(args: argparse.Namespace) -> int:
    profile = detect_hardware()
    adaptive = adapt(profile)
    if args.json:
        _print(dump_profile({"hardware": profile.to_dict(), "adaptive": adaptive.to_dict()}))
    else:
        _print(format_hardware_report(profile, adaptive))
    return 0


def cmd_redo_setup(args: argparse.Namespace) -> int:
    from sios.first_boot import redo_setup

    res = redo_setup()
    print(res["message"])
    return 0


def cmd_first_boot(args: argparse.Namespace) -> int:
    from pathlib import Path
    if getattr(args, "scan_only", False):
        from sios.first_boot import run_hardware_scan

        scan = run_hardware_scan()
        if getattr(args, "json", False):
            _print(json.dumps(scan.to_dict(), indent=2))
        else:
            for beat in scan.friendly_beats:
                _print(f"  · {beat}")
            _print(scan.friendly_summary)
            _print(scan.driver_summary)
        return 0

    if getattr(args, "wizard", False) or getattr(args, "defaults", False):
        from sios.first_boot import run_first_boot_cli

        answers = None
        if getattr(args, "answers_json", None):
            answers = json.loads(args.answers_json)
        receipt = Path(args.receipt) if getattr(args, "receipt", None) else None
        res = run_first_boot_cli(
            defaults=getattr(args, "defaults", False),
            answers=answers,
            receipt_path=receipt,
            output_fn=(lambda _s: None) if getattr(args, "json", False) else _print,
        )
        if getattr(args, "json", False):
            _print(json.dumps(res, indent=2))
        return 0

    cfg = run_first_boot(force=args.force)
    _print("SiOS is ready on this machine.")
    _print(f"Profile: {cfg['adaptive'].get('tier')}")
    if getattr(args, "fetch_model", False):
        from sios.models import fetch_first_boot_model

        res = fetch_first_boot_model(offline=getattr(args, "offline", False))
        _print(f"Model: {res.message}")
    _print("You can talk to me with: sios chat")
    return 0


def _background_gate(name: str) -> bool:
    """Background work waits for a comfortable moment. False = deferred."""
    try:
        from sios.comfort import enforce, jobs

        if not enforce.enabled():
            return True
        ok, waited, reason = jobs.wait_until_comfortable(max_wait=float(os.environ.get("SIOS_BG_MAX_WAIT", "120")))
        if not ok:
            jobs.defer(name, [], reason)
            _print(f"SiOS: I'll run {name} later, when the computer is comfortable ({reason}).")
            return False
        if waited > 1:
            _print(f"SiOS: Waited {waited:.0f}s for a comfortable moment.")
    except Exception:
        pass
    return True


def _renice_background() -> None:
    try:
        from sios.comfort import enforce

        if enforce.enabled():
            enforce.place_background(os.getpid())
    except Exception:
        pass


class _Streamer:
    """Prints reply tokens as they arrive, so the chat feels fast."""

    def __init__(self) -> None:
        self.shown = False
        self.buf = ""

    def __call__(self, piece: str) -> None:
        import sys

        if not self.shown:
            sys.stdout.write("SiOS: ")
            self.shown = True
        self.buf += piece
        sys.stdout.write(piece)
        sys.stdout.flush()

    def finish(self, reply: str) -> None:
        import sys

        if self.shown and self.buf.strip() == reply.strip():
            sys.stdout.write("\n")
            sys.stdout.flush()
        elif self.shown:
            # The final reply differs from what was streamed (e.g. a tool summary).
            sys.stdout.write("\n" + f"SiOS: {reply}\n")
            sys.stdout.flush()
        else:
            _print(f"SiOS: {reply}")
        self.shown = False
        self.buf = ""


def _attach_stream(agent: Any) -> _Streamer | None:
    import sys

    if os.environ.get("SIOS_STREAM", "on") == "off" or not sys.stdout.isatty():
        return None
    if not hasattr(agent.backend, "on_token"):
        return None
    streamer = _Streamer()
    agent.backend.on_token = streamer
    return streamer


def _cmd_comfort_budget(args: argparse.Namespace) -> int:
    from sios.comfort import MODES
    from sios.comfort.budget import compute, describe, get_mode, set_mode as set_comfort
    from sios.comfort.sensors import sample

    value = (args.value or "").strip().lower()
    if value:
        if value not in MODES:
            _print("Choose quiet, balanced or turbo.")
            return 1
        set_comfort(value)
        _print(f"No-lag mode set to {value}.")
    reading = sample()
    budget = compute(reading, get_mode())
    if args.json:
        import json

        from sios.comfort import enforce
        from sios.comfort.placement import choose, detect_accelerators
        from sios.llm import ollama_models

        installed = ollama_models() or []
        from sios.llm import MODEL_PREFERENCES

        size = (load_config().get("adaptive") or {}).get("local_model_size")
        preferred = next((m for m in MODEL_PREFERENCES.get(size or "small", []) if m in installed), None)
        tier = (load_config().get("adaptive") or {}).get("tier")
        placement = choose(reading, budget, installed, preferred=preferred, tier=tier, accel=detect_accelerators())
        _print(json.dumps({"budget": budget.to_dict(), "placement": placement.to_dict(),
                           "enforcement": enforce.method(), "summary": describe(budget)}, indent=2))
        return 0
    _print("SiOS: " + describe(budget))
    return 0


def cmd_chat(args: argparse.Namespace) -> int:
    run_first_boot()
    agent = build_agent(mock=args.mock, auto_confirm=args.yes)
    from sios.llm import describe_backend

    chat_backend = describe_backend(agent.backend)
    if args.voice:
        _print("Voice is planned. Using chat for now.")
    streamer = _attach_stream(agent)
    messages = list(args.once or [])
    if messages:
        from sios.config import sios_home
        from sios.core.chat_router import route_chat_message

        base = sios_home()
        for message in messages:
            routed = route_chat_message(
                message,
                base_dir=base,
                confirm_fn=agent.confirm,
                enable_ai_planner=not args.mock,
            )
            if routed.handled:
                if streamer:
                    streamer.finish(routed.reply)
                else:
                    _print(f"SiOS: {routed.reply}")
                continue
            turn = agent.handle(message)
            if streamer:
                streamer.finish(turn.reply)
            else:
                _print(f"SiOS: {turn.reply}")
        return 0
    if sys.stdin.isatty() and sys.stdout.isatty() and not os.environ.get("SIOS_NO_HIVE_PROMPT"):
        try:
            from sios.ants import consent, settings as hive_settings

            if hive_settings.should_prompt_consent():
                consent.run_interactive()
                _print()
        except Exception:
            pass
    _print("SiOS is ready. Type a message, or 'quit' to leave. Say 'undo' to undo the last change.")
    if args.verbose:
        _print(f"(using {chat_backend})")
    while True:
        try:
            user = input("You: ").strip()
        except (EOFError, KeyboardInterrupt):
            _print()
            break
        if not user:
            continue
        if user.lower() in {"quit", "exit", "bye"}:
            _print("SiOS: Goodbye.")
            break
        if user.lower() in {"history", "recent changes"}:
            from sios.journal import format_recent

            _print(f"SiOS: {format_recent()}")
            continue
        turn = agent.handle(user)
        if streamer:
            streamer.finish(turn.reply)
        else:
            _print(f"SiOS: {turn.reply}")
        if args.verbose and turn.tools_used:
            _print(f"(tools: {', '.join(turn.tools_used)})")
    return 0


def cmd_mode(args: argparse.Namespace) -> int:
    val = getattr(args, "value", None)
    as_json = bool(getattr(args, "json", False))
    if val in ("local", "connected"):
        _print(set_mode(val))
        return 0
    from sios.core.mode_bridge import evaluate_struggle_assist, get_mode_state, switch_mode

    if val in ("talk", "hybrid", "manual"):
        data = switch_mode(val, reason="cli")
        if as_json:
            _print(json.dumps(data, indent=2))
        else:
            _print(f"{data['summary']} {data['description']}")
        return 0
    if val == "assist":
        data = evaluate_struggle_assist()
        if as_json:
            _print(json.dumps(data, indent=2))
        elif data.get("should_offer"):
            _print(f"{data['headline']} {data['question']}")
        else:
            _print(f"Calm helper is quiet ({data.get('reason', 'no_friction_detected')}).")
        return 0
    data = get_mode_state()
    if as_json:
        _print(json.dumps(data, indent=2))
    elif val == "status":
        _print(f"Mode: {data['label']} ({data['mode']}) — {data['description']}")
    else:
        _print(f"{mode_status()} | Interface: {data['label']} ({data['mode']}) — {data['description']}")
    return 0


def cmd_interface(args: argparse.Namespace) -> int:
    from sios.core.workspace_mode import get_interface_mode, set_interface_mode

    if getattr(args, "value", None):
        state = set_interface_mode(args.value, source="cli")
    else:
        state = get_interface_mode()
    if getattr(args, "json", False):
        _print(json.dumps(state, indent=2))
    else:
        _print(f"Interface mode: {state['label']} ({state['mode']}) — {state['tagline']}")
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    from sios.core.task_planner import build_task_plan, execute_plan, undo_plan

    as_json = bool(getattr(args, "json", False))
    undo_arg = getattr(args, "undo", None)
    if undo_arg is not None:
        target_id = None if undo_arg == "__LATEST__" else str(undo_arg)
        res = undo_plan(target_id)
        if as_json:
            _print(json.dumps(res, indent=2))
        else:
            _print(str(res.get("summary") or ""))
        return 0 if res.get("ok") else 1

    request_text = " ".join(getattr(args, "request", None) or []).strip()
    if not request_text:
        msg = "Please provide a request, e.g. sios plan 'clean up my Downloads by type'"
        if as_json:
            _print(json.dumps({"ok": False, "error": msg}, indent=2))
        else:
            _print(msg)
        return 2

    plan = build_task_plan(request_text, persist=True)
    should_exec = bool(getattr(args, "execute", False)) and not bool(getattr(args, "dry_run", False))
    if should_exec:
        if plan.status == "blocked":
            if as_json:
                _print(json.dumps({"ok": False, "blocked": True, "plan": plan.to_dict()}, indent=2))
            else:
                _print(plan.summary)
            return 1
        plan = execute_plan(plan, confirmed=plan.requires_confirmation)

    if as_json:
        _print(json.dumps({"ok": plan.status != "blocked", "plan": plan.to_dict()}, indent=2))
    else:
        _print(f"Plan {plan.plan_id} [{plan.status}]: {plan.summary}")
        for idx, step in enumerate(plan.steps, start=1):
            detail = f" — {step.detail}" if step.detail else ""
            _print(f"  {idx}. [{step.status}] {step.title}{detail}")
        if plan.undo_available:
            _print(f"Undo available: sios plan --undo {plan.plan_id}")
    return 0 if plan.status != "blocked" else 1


def cmd_run_check(args: argparse.Namespace) -> int:
    from sios.core.compat_runner import resolve_compat

    target = " ".join(getattr(args, "target", None) or []).strip()
    advice = resolve_compat(target)
    if getattr(args, "json", False):
        _print(json.dumps({"ok": not advice.blocked, "advice": advice.to_dict()}, indent=2))
    else:
        _print(f"[{advice.strategy} | {advice.hardware_tier} PC / {advice.hardware_fit}] {advice.plain_summary}")
        if advice.missing_runtimes:
            _print("Missing runtimes (install on demand only): " + ", ".join(advice.missing_runtimes))
        for idx, step in enumerate(advice.dry_run_steps, start=1):
            _print(f"  {idx}. {step}")
    return 1 if advice.blocked else 0


def cmd_tune(args: argparse.Namespace) -> int:
    from sios.core.hardware_tuner import get_tuning_profile, set_tuning_profile

    value = getattr(args, "profile", None)
    state = set_tuning_profile(value, source="cli") if value else get_tuning_profile()
    if getattr(args, "json", False):
        _print(json.dumps(state, indent=2))
    else:
        _print(state["plain_summary"])
        _print(
            f"Limits: workers={state['max_background_workers']}, "
            f"index_interval={state['index_interval_sec']}s, "
            f"animations={'on' if state['animations_enabled'] else 'off'}, "
            f"model_tier={state['preferred_model_tier']}"
        )
    return 0


def cmd_shortcut(args: argparse.Namespace) -> int:
    from sios.core.human_shortcuts import (
        ShortcutValidationError,
        build_first_week_digest,
        delete_shortcut,
        describe_action,
        list_shortcuts,
        run_shortcut,
        save_shortcut,
    )

    action = getattr(args, "shortcut_action", "list")
    rest = " ".join(getattr(args, "args", None) or []).strip()
    as_json = bool(getattr(args, "json", False))

    if action == "list":
        items = list_shortcuts()
        if as_json:
            _print(json.dumps({"ok": True, "shortcuts": items, "count": len(items)}, indent=2))
        elif not items:
            _print("No personal shortcuts saved yet. Try: sios shortcut save \"morning setup: switch to hybrid mode and check system health\"")
        else:
            for item in items:
                steps = ", ".join(describe_action(a) for a in item.get("actions", []))
                _print(f"- {item['name']} ({item['id']}, runs={item.get('run_count', 0)}): {steps}")
        return 0

    if action == "digest":
        digest = build_first_week_digest()
        if as_json:
            _print(json.dumps(digest, indent=2))
        else:
            for line in digest["sentences"]:
                _print(line)
        return 0

    if action == "save":
        if not rest:
            msg = "Provide a plain-English shortcut sentence, e.g. 'focus time: switch to talk mode and set eco power'."
            _print(json.dumps({"ok": False, "error": msg}, indent=2) if as_json else msg)
            return 1
        try:
            saved = save_shortcut(sentence=rest)
        except ShortcutValidationError as exc:
            if as_json:
                _print(json.dumps({"ok": False, "blocked": exc.blocked, "error": str(exc)}, indent=2))
            else:
                _print(str(exc))
            return 1
        if as_json:
            _print(json.dumps({"ok": True, "shortcut": saved}, indent=2))
        else:
            steps = ", ".join(describe_action(a) for a in saved.get("actions", []))
            _print(f"Saved shortcut '{saved['name']}' ({saved['id']}): {steps}")
        return 0

    if action == "run":
        if not rest:
            msg = "Provide a shortcut name or id to run."
            _print(json.dumps({"ok": False, "error": msg}, indent=2) if as_json else msg)
            return 1
        res = run_shortcut(rest)
        if as_json:
            _print(json.dumps(res, indent=2))
        else:
            _print(str(res.get("summary") or res.get("error") or ""))
        return 0 if res.get("ok") else 1

    if action == "delete":
        if not rest:
            msg = "Provide a shortcut id or name to delete."
            _print(json.dumps({"ok": False, "error": msg}, indent=2) if as_json else msg)
            return 1
        if not getattr(args, "yes", False):
            msg = "Deleting a shortcut requires --yes to confirm."
            _print(json.dumps({"ok": False, "requires_confirmation": True, "error": msg}, indent=2) if as_json else msg)
            return 1
        res = delete_shortcut(rest)
        if as_json:
            _print(json.dumps(res, indent=2))
        elif res.get("ok"):
            _print(f"Deleted shortcut '{res.get('deleted_name')}' ({res.get('deleted_id')}).")
        else:
            _print(str(res.get("error") or "Shortcut not found."))
        return 0 if res.get("ok") else 1

    return 1


def cmd_quickset(args: argparse.Namespace) -> int:
    """Zero-jargon human settings with one-click Undo (ADR 0105, lazy-imported)."""
    from sios.core.human_settings import (
        apply_human_setting,
        get_human_settings,
        reset_display_defaults,
        undo_last_setting,
    )

    as_json = bool(getattr(args, "json", False))
    if getattr(args, "undo", False):
        res = undo_last_setting()
    elif getattr(args, "reset_display", False):
        res = reset_display_defaults(source="cli")
    else:
        parts = list(getattr(args, "request", None) or [])
        req = " ".join(str(p) for p in parts).strip()
        if req:
            res = apply_human_setting(request=req, source="cli")
        else:
            res = get_human_settings()

    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if res.get("message"):
        _print(str(res["message"]))
    elif res.get("error"):
        _print(str(res["error"]))
    else:
        st = res.get("settings") or {}
        _print(
            f"Text: {st.get('text_size')} | High contrast: {'on' if st.get('high_contrast') else 'off'} | "
            f"Warm screen: {'on' if st.get('warm_screen') else 'off'} | Quiet: {'on' if st.get('quiet_mode') else 'off'} | "
            f"Voice: {'muted' if st.get('voice_muted') else st.get('voice_speed')} | "
            f"Mode: {st.get('interface_mode')} | Power: {st.get('power_profile')}"
        )
    return 0 if res.get("ok") else 1


def cmd_explain(args: argparse.Namespace) -> int:
    """Plain-English 'What is my PC doing right now?' explainer (ADR 0105, lazy-imported)."""
    from sios.core.live_explainer import explain_pc_now

    as_json = bool(getattr(args, "json", False))
    snap = explain_pc_now()
    if as_json:
        _print(json.dumps(snap, indent=2))
        return 0

    for line in snap.get("summary_lines") or []:
        _print(line)
    return 0


def cmd_find(args: argparse.Namespace) -> int:
    """Plain-English everyday file finder strictly inside safe user folders (ADR 0106, lazy-imported)."""
    from sios.core.human_finder import find_human_files

    parts = list(getattr(args, "query", None) or [])
    query = " ".join(str(p) for p in parts).strip()
    limit = int(getattr(args, "limit", 10) or 10)
    as_json = bool(getattr(args, "json", False))

    res = find_human_files(query, limit=limit)
    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    _print(str(res.get("summary") or res.get("message") or ""))
    for m in res.get("matches") or []:
        _print(
            f"  - {m['name']} ({m['folder']} • {m['size_human']} • {m['modified_human']}) -> {m['next_step']}"
        )
    return 0 if res.get("ok") else 1


def cmd_organize(args: argparse.Namespace) -> int:
    """Reversible Smart Folder Organizer (ADR 0107, lazy-imported)."""
    from sios.core.folder_organizer import (
        apply_organization,
        plan_organization,
        undo_organization,
    )

    as_json = bool(getattr(args, "json", False))
    do_undo = bool(getattr(args, "undo", False))
    do_apply = bool(getattr(args, "apply", False))
    folder = str(getattr(args, "folder", None) or "").strip()

    if do_undo:
        res = undo_organization()
    elif not folder:
        res = {
            "ok": False,
            "error": "missing_folder",
            "message": "Specify a safe folder to organize (e.g. 'sios organize Downloads') or pass '--undo'.",
        }
    else:
        preview = plan_organization(folder)
        if do_apply and preview.get("ok") and preview.get("confirm_token"):
            res = apply_organization(str(preview["confirm_token"]))
        else:
            res = preview

    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    _print(str(res.get("summary") or res.get("message") or ""))
    for m in (res.get("moves") or [])[:25]:
        name = m.get("name") or m.get("original_name") or ""
        cat = m.get("category") or "Other"
        final_name = m.get("final_name") or name
        _print(f"  - {name} -> {cat}/{final_name}")
    return 0 if res.get("ok") else 1


def cmd_ready(args: argparse.Namespace) -> int:
    """'Everything Is Ready — Open Now?' pre-flight readiness check (ADR 0107, lazy-imported)."""
    from sios.core.ready_launcher import check_ready

    parts = list(getattr(args, "target", None) or [])
    target = " ".join(str(p) for p in parts).strip()
    as_json = bool(getattr(args, "json", False))

    res = check_ready(target)
    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    _print(str(res.get("prompt") or res.get("summary") or ""))
    if res.get("power_profile_tip"):
        _print(f"  Tip: {res['power_profile_tip']}")
    for step in res.get("next_steps") or []:
        _print(f"  - {step}")
    return 0 if res.get("ok") else 1


def cmd_habit(args: argparse.Namespace) -> int:
    """Plain-English Personal Habits (ADR 0108, lazy-imported)."""
    from sios.core.human_habits import (
        create_habit,
        delete_habit,
        list_habits,
        request_delete_habit,
        run_habit_now,
        toggle_habit,
    )

    as_json = bool(getattr(args, "json", False))
    action = str(getattr(args, "habit_action", None) or "list").strip().lower()
    rest = list(getattr(args, "habit_args", None) or [])

    if action == "list":
        res = list_habits()
    elif action == "create":
        req_text = " ".join(str(x) for x in rest).strip()
        res = create_habit(req_text)
    elif action == "run":
        hid = str(rest[0]).strip() if rest else ""
        res = run_habit_now(hid)
    elif action == "toggle":
        hid = str(rest[0]).strip() if rest else ""
        if bool(getattr(args, "off", False)):
            enabled = False
        elif bool(getattr(args, "on", False)):
            enabled = True
        else:
            enabled = True
        res = toggle_habit(hid, enabled)
    elif action == "delete":
        hid = str(rest[0]).strip() if rest else ""
        if bool(getattr(args, "confirm", False)):
            step1 = request_delete_habit(hid)
            if step1.get("ok") and step1.get("confirm_token"):
                res = delete_habit(hid, str(step1["confirm_token"]))
            else:
                res = step1
        else:
            res = request_delete_habit(hid)
    else:
        # Treat unknown action as natural-language create request if multiple words
        req_text = " ".join([action] + [str(x) for x in rest]).strip()
        res = create_habit(req_text)

    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if action == "list" and res.get("ok"):
        _print(str(res.get("summary") or ""))
        for h in res.get("habits") or []:
            state = "on" if h.get("enabled", True) else "paused"
            _print(f"  - [{h.get('id')}] ({state}) {h.get('title')}")
        return 0

    _print(str(res.get("message") or res.get("summary") or ""))
    return 0 if res.get("ok") else 1


def cmd_model_fit(args: argparse.Namespace) -> int:
    """Local Model Lifecycle & Zero-Loss Knowledge Transfer (ADR 0147, lazy-imported)."""
    from sios.core.model_lifecycle_transfer import (
        export_knowledge_bundle,
        get_model_lifecycle_status,
        plan_model_swap,
        verify_knowledge_bundle,
    )

    as_json = bool(getattr(args, "json", False))
    parts = [str(x) for x in (getattr(args, "model_fit_args", None) or []) if str(x).strip()]
    action = parts[0].lower() if parts else "status"

    if action == "status":
        res = get_model_lifecycle_status()
        if as_json:
            _print(json.dumps(res, indent=2))
            return 0
        rec = res["recommendation"]
        _print(f"Recommended local AI: {rec['recommended_model']} [{rec['tier_label']}]")
        _print(f"RAM headroom reserved for your apps: {rec['reserved_for_user_gb']:.1f} GB")
        _print(str(rec["why_it_fits"]))
        _print(f"Verified knowledge bundles: {res['bundle_count']}")
        return 0

    if action == "plan":
        if len(parts) < 2:
            _print("Usage: sios model-fit plan <model> [--json]")
            return 1
        res = plan_model_swap(parts[1], save=True)
        if as_json:
            _print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 1
        if not res.get("ok"):
            _print(str(res.get("message") or "Could not build swap plan."))
            return 1
        _print(str(res["summary"]))
        for step in res.get("steps") or []:
            _print(f"  {step['step']}. [{step['status']}] {step['title']} — {step['detail']}")
        return 0

    if action == "bundle":
        res = export_knowledge_bundle()
        if as_json:
            _print(json.dumps(res, indent=2))
            return 0
        _print(str(res["message"]))
        _print(f"SHA-256: {res['digest_sha256']}")
        return 0

    if action == "verify":
        if len(parts) < 2:
            _print("Usage: sios model-fit verify <bundle_id> [--json]")
            return 1
        res = verify_knowledge_bundle(parts[1])
        if as_json:
            _print(json.dumps(res, indent=2))
            return 0 if res.get("valid") else 1
        _print(str(res.get("message") or "Verification complete."))
        return 0 if res.get("valid") else 1

    _print("Usage: sios model-fit [status|plan <model>|bundle|verify <id>] [--json]")
    return 1


def cmd_sentinel(args: argparse.Namespace) -> int:
    """Boot-Safety Sentinel & Verifiable Self-Improvement Ledger (ADR 0150, lazy-imported)."""
    from sios.core.boot_safety_sentinel import (
        get_improvement_ledger,
        run_boot_safety_sentinel,
        verify_improvement_ledger,
    )

    parts = list(getattr(args, "sentinel_args", []) or [])
    action = str(parts[0]).strip().lower() if parts else "status"
    as_json = bool(getattr(args, "json", False))

    if action == "status":
        res = run_boot_safety_sentinel()
        if as_json:
            _print(json.dumps(res, indent=2))
            return 0 if res.get("verdict") != "attention_needed" else 1
        _print(f"Boot-Safety Sentinel: {res['verdict_label']} ({res['duration_ms']} ms)")
        _print(str(res["summary"]))
        for p in res.get("pillars") or []:
            _print(f"  - [{p['status'].upper()}] {p['title']}: {p['summary']}")
        return 0 if res.get("verdict") != "attention_needed" else 1

    if action == "ledger":
        res = get_improvement_ledger(limit=20)
        if as_json:
            _print(json.dumps(res, indent=2))
            return 0
        _print(str(res["summary"]))
        for item in res.get("entries") or []:
            _print(f"  - [{item['outcome'].upper()}] {item['title']} ({item['recorded_at']}) #{str(item['entry_hash'])[:12]}")
        return 0

    if action == "verify":
        res = verify_improvement_ledger()
        if as_json:
            _print(json.dumps(res, indent=2))
            return 0 if res.get("valid") else 1
        _print(f"{res['status_label']}: {res['message']}")
        return 0 if res.get("valid") else 1

    _print("Usage: sios sentinel [status|ledger|verify] [--json]")
    return 1


def cmd_migrate(args: argparse.Namespace) -> int:
    """Optional Old-OS Import & Calm Migration Assistant (ADR 0148, lazy-imported)."""
    from sios.core.old_os_migration import (
        detect_old_os_sources,
        get_migration_status,
        plan_optional_import,
        skip_migration,
    )

    parts = list(getattr(args, "migrate_args", []) or [])
    action = str(parts[0]).strip().lower() if parts else "status"
    as_json = bool(getattr(args, "json", False))

    if action == "status":
        res = get_migration_status()
        if as_json:
            _print(json.dumps(res, indent=2))
            return 0
        _print(str(res["summary"]))
        _print(f"Detected sources: {res['source_count']} | Saved plans: {res['plan_count']} | Skipped: {res['skipped']}")
        return 0

    if action == "scan":
        res = detect_old_os_sources()
        if as_json:
            _print(json.dumps(res, indent=2))
            return 0
        _print(str(res["message"]))
        for src in res.get("sources") or []:
            cats = ", ".join(src.get("available_categories") or []) or "none"
            _print(f"  - {src['label']}: {src['source_root']} (categories: {cats})")
        return 0

    if action == "plan":
        if len(parts) < 2:
            _print("Usage: sios migrate plan <path> [--json]")
            return 1
        res = plan_optional_import(parts[1], save=True)
        if as_json:
            _print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 1
        if not res.get("ok"):
            _print(str(res.get("message") or "Could not build import preview."))
            return 1
        _print(str(res["summary"]))
        _print(f"Plan ID: {res['plan_id']} | Destination: {res['dest_folder']} | Disk OK: {res['disk_ok']}")
        return 0

    if action == "skip":
        res = skip_migration()
        if as_json:
            _print(json.dumps(res, indent=2))
            return 0
        _print(str(res["message"]))
        return 0

    _print("Usage: sios migrate [status|scan|plan <path>|skip] [--json]")
    return 1


def cmd_want(args: argparse.Namespace) -> int:
    """Goal-to-Ready App & Game Concierge ('Ask for an app, get an app', ADR 0145, lazy-imported)."""
    from sios.core.app_goal_concierge import (
        dismiss_app_goal,
        list_app_goals,
        plan_app_goal,
    )

    as_json = bool(getattr(args, "json", False))
    parts = [str(x) for x in (getattr(args, "want_args", None) or []) if str(x).strip()]
    first = parts[0].lower() if parts else "list"

    if first == "list" and len(parts) <= 1:
        res = list_app_goals()
        if as_json:
            _print(json.dumps(res, indent=2))
            return 0
        _print(res["summary"])
        for g in res.get("goals") or []:
            _print(f"  - [{g.get('status')}] {g.get('app_name')} ({g.get('id')}) — {g.get('hardware_fit')}")
        return 0

    if first == "dismiss" and len(parts) >= 2:
        res = dismiss_app_goal(parts[1])
        if as_json:
            _print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 1
        _print(str(res.get("message") or "Done."))
        return 0 if res.get("ok") else 1

    request_text = " ".join(parts).strip()
    res = plan_app_goal(request_text, save=True)
    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if not res.get("ok"):
        _print(str(res.get("message") or "Could not plan request."))
        return 1
    _print(f"{res['app_name']} [{res['status']} | {res['hardware_fit']}]")
    _print(str(res.get("hardware_note") or ""))
    for step in res.get("steps") or []:
        _print(f"  {step.get('tier')}: {step.get('detail')}")
    _print(str(res.get("handoff_prompt") or ""))
    return 0


def cmd_catchup(args: argparse.Namespace) -> int:
    """'Weeks Offline, Then Catch Up' Queue & Briefing (ADR 0108 / ADR 0144, lazy-imported)."""
    from sios.core.offline_catchup import (
        clear_completed_catchup,
        get_catchup_status,
        queue_catchup_item,
        run_catchup_briefing,
    )
    from sios.core.offline_catchup_receipt import (
        clear_catchup_queue,
        get_catchup_plan,
        queue_offline_item,
    )

    as_json = bool(getattr(args, "json", False))
    action = str(getattr(args, "catchup_action", None) or "status").strip().lower()
    rest = list(getattr(args, "catchup_args", None) or [])
    kind_opt = getattr(args, "kind", None)
    target_opt = str(getattr(args, "target", "") or "")
    hint_opt = str(getattr(args, "hint", "") or "")

    if action == "status":
        res = get_catchup_status()
        plan = get_catchup_plan()
        res["catchup_plan"] = plan
        res["preview_only"] = True
        res["days_offline"] = plan["days_offline"]
    elif action == "plan":
        res = get_catchup_plan()
    elif action == "add":
        text = " ".join(str(x) for x in rest).strip()
        if kind_opt or target_opt or hint_opt:
            res = queue_offline_item(
                str(kind_opt or "custom"),
                text,
                action_hint=hint_opt,
                target=target_opt,
            )
        else:
            res = queue_catchup_item(text)
    elif action == "run":
        res = run_catchup_briefing()
    elif action == "clear":
        u68_clr = clear_catchup_queue()
        res = clear_completed_catchup()
        res["plan_cleared_count"] = u68_clr.get("cleared_count", 0)
    else:
        text = " ".join([action] + [str(x) for x in rest]).strip()
        res = queue_catchup_item(text)

    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if action == "status" and res.get("ok"):
        _print(str(res.get("plain_status") or ""))
        for it in res.get("pending_items") or []:
            _print(f"  - [{it.get('kind_label')}] {it.get('text')}")
        return 0

    if action == "run" and res.get("ok"):
        _print(str(res.get("headline") or ""))
        for r in res.get("results") or []:
            _print(f"  - {r.get('kind_label')}: {r.get('result_summary')}")
        return 0

    _print(str(res.get("message") or res.get("headline") or res.get("plain_status") or ""))
    return 0 if res.get("ok") else 1


def cmd_rewind_hub(args: argparse.Namespace) -> int:
    """Unified 'Rewind Anything' Timeline & Undo Hub (ADR 0110, lazy-imported)."""
    from sios.core.rewind_hub import (
        apply_rewind_undo,
        list_rewind_timeline,
        request_rewind_undo,
    )

    action = str(getattr(args, "rewind_action", None) or "list").strip().lower()
    as_json = bool(getattr(args, "json", False))
    source = str(getattr(args, "source", None) or "").strip() or None
    entry_id = str(getattr(args, "entry_id", None) or "").strip() or None

    if action == "undo":
        req = request_rewind_undo(source=source, entry_id=entry_id)
        if not req.get("ok"):
            if as_json:
                _print(json.dumps(req, indent=2))
            else:
                _print(str(req.get("message") or "Nothing reversible to undo."))
            return 1
        if bool(getattr(args, "confirm", False)):
            res = apply_rewind_undo(
                str(req.get("confirm_token") or ""),
                expected_source=source,
                expected_entry_id=entry_id,
            )
            if as_json:
                _print(json.dumps(res, indent=2))
            else:
                _print(str(res.get("message") or "Rewound change."))
            return 0 if res.get("ok") else 1
        if as_json:
            _print(json.dumps(req, indent=2))
        else:
            _print(str(req.get("description") or req.get("message") or ""))
            _print("Re-run with --confirm to apply this undo.")
        return 0

    limit = int(getattr(args, "limit", 25) or 25)
    tl = list_rewind_timeline(limit=limit)
    if as_json:
        _print(json.dumps(tl, indent=2))
        return 0
    _print(str(tl.get("summary") or ""))
    for entry in tl.get("entries") or []:
        tag = "undoable" if entry.get("reversible") else "done"
        _print(f"  - [{entry.get('source_label')}] {entry.get('summary')} ({tag}) id={entry.get('entry_id')}")
    return 0


def cmd_check_download(args: argparse.Namespace) -> int:
    """Download Guardian — plain-English file safety inspector & reversible quarantine (ADR 0111)."""
    from sios.core.download_guardian import (
        inspect_download,
        quarantine_download,
        restore_quarantined,
    )

    as_json = bool(getattr(args, "json", False))
    if bool(getattr(args, "restore", False)):
        batch_id = getattr(args, "batch_id", None)
        res = restore_quarantined(batch_id)
        if as_json:
            _print(json.dumps(res, indent=2))
        else:
            _print(res.get("message") or res.get("error") or str(res))
        return 0 if res.get("ok") else 1

    target = getattr(args, "path", None)
    if not target:
        err = {"ok": False, "error": "Provide a file path to inspect, or pass --restore."}
        _print(json.dumps(err, indent=2) if as_json else err["error"])
        return 1

    res = inspect_download(target)
    if not res.get("ok"):
        _print(json.dumps(res, indent=2) if as_json else str(res.get("error") or "Inspection failed."))
        return 1

    if bool(getattr(args, "quarantine", False)):
        qres = quarantine_download(str(res.get("confirm_token") or ""))
        combined = {"inspection": res, "quarantine": qres, "ok": bool(qres.get("ok"))}
        if as_json:
            _print(json.dumps(combined, indent=2))
        else:
            _print(f"[{res['verdict']}] {res['explanation']}")
            _print(qres.get("message") or qres.get("error") or "")
        return 0 if qres.get("ok") else 1

    if as_json:
        _print(json.dumps(res, indent=2))
    else:
        _print(f"[{res['verdict']}] {res['filename']} ({res['detected_label']})")
        _print(res["explanation"])
        for step in res.get("next_steps") or []:
            _print(f"  - {step}")
    return 0


def cmd_checkup(args: argparse.Namespace) -> int:
    """Run a unified, read-only plain-English OS checkup across all 4 pillars (ADR 0114)."""
    from sios.core.os_checkup import run_os_checkup

    res = run_os_checkup()
    if bool(getattr(args, "json", False)):
        _print(json.dumps(res, indent=2))
        return 0

    _print(f"SiOS OS Checkup: {res.get('grade_label', res.get('grade', 'Unknown'))} (read-only)")
    _print(str(res.get("headline") or ""))
    for p in res.get("pillars") or []:
        _print(f"  [{p.get('status', 'PASS')}] {p.get('label', p.get('id', 'Pillar'))}: {p.get('summary', '')}")
    recs = res.get("recommendations") or []
    if recs:
        _print("Recommendations:")
        for rec in recs:
            _print(f"  - {rec}")
    return 0


def cmd_focus(args: argparse.Namespace) -> int:
    """Focus & Distraction Shield — status, start, or stop reversible focus sessions (ADR 0115)."""
    from sios.core.focus_shield import (
        get_focus_status,
        start_focus_session,
        stop_focus_session,
    )

    action = str(getattr(args, "action", None) or "status").strip().lower()
    as_json = bool(getattr(args, "json", False))
    if action == "start":
        res = start_focus_session(
            minutes=int(getattr(args, "minutes", 25)),
            label=str(getattr(args, "label", None) or "Deep Focus"),
            preset=str(getattr(args, "preset", None) or "quiet"),
        )
    elif action == "stop":
        res = stop_focus_session(reason=str(getattr(args, "reason", None) or "user_ended"))
    else:
        res = get_focus_status()

    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if not res.get("ok"):
        _print(f"Error: {res.get('error', 'Focus Shield failed')}")
        return 1
    _print(str(res.get("summary") or ""))
    return 0


def cmd_convert(args: argparse.Namespace) -> int:
    """Instant Everyday File Converter — list formats, preview, run, or undo (ADR 0115)."""
    from sios.core.file_converter import (
        execute_conversion,
        list_supported_conversions,
        preview_conversion,
        undo_conversion,
    )

    action = str(getattr(args, "action", None) or "formats").strip().lower()
    as_json = bool(getattr(args, "json", False))
    if action == "preview":
        res = preview_conversion(
            str(getattr(args, "source", None) or ""),
            str(getattr(args, "to", None) or ""),
            output_dir=getattr(args, "output_dir", None),
        )
    elif action == "run":
        res = execute_conversion(str(getattr(args, "token", None) or ""))
    elif action == "undo":
        res = undo_conversion(str(getattr(args, "undo_id", None) or ""))
    else:
        res = list_supported_conversions()

    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if not res.get("ok"):
        _print(f"Error: {res.get('error', 'Conversion failed')}")
        return 1
    _print(str(res.get("summary") or ""))
    if action == "preview" and res.get("confirm_token"):
        _print(f"Confirm token: {res['confirm_token']}")
    if action == "run" and res.get("undo_id"):
        _print(f"Undo ID: {res['undo_id']}")
    return 0


def cmd_clip(args: argparse.Namespace) -> int:
    """Privacy-First Clipboard Helper — list, add, clean, or pause (ADR 0116)."""
    from sios.core.clipboard_vault import (
        add_clipboard_item,
        clean_paste_text,
        list_clipboard_items,
        set_clipboard_paused,
    )

    action = str(getattr(args, "action", None) or "list").strip().lower()
    as_json = bool(getattr(args, "json", False))
    if action == "add":
        res = add_clipboard_item(
            str(getattr(args, "text", None) or ""),
            clean=bool(getattr(args, "clean", False)),
            source="cli",
        )
    elif action == "clean":
        raw = str(getattr(args, "text", None) or "")
        cleaned = clean_paste_text(raw)
        res = {"ok": True, "original": raw, "cleaned": cleaned, "summary": cleaned}
    elif action == "pause":
        state_val = str(getattr(args, "state", None) or "on").strip().lower()
        paused = state_val not in ("off", "false", "0", "resume")
        res = set_clipboard_paused(paused)
    else:
        res = list_clipboard_items(
            query=str(getattr(args, "query", None) or ""),
            pinned_only=bool(getattr(args, "pinned", False)),
        )

    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if not res.get("ok"):
        _print(f"Error: {res.get('error', 'Clipboard command failed')}")
        return 1
    _print(str(res.get("summary") or ""))
    if action == "list":
        for item in res.get("items") or []:
            pin_tag = "[PIN] " if item.get("pinned") else ""
            _print(f"  {pin_tag}{item.get('id')}: {item.get('preview')}")
    return 0


def cmd_read_doc(args: argparse.Namespace) -> int:
    """Offline Everyday Document & PDF Reader — inspect and extract text (ADR 0116)."""
    from sios.core.doc_reader import inspect_document

    as_json = bool(getattr(args, "json", False))
    res = inspect_document(
        str(getattr(args, "path", None) or ""),
        max_preview_chars=int(getattr(args, "preview_chars", 1200)),
        max_text_chars=int(getattr(args, "max_chars", 50000)),
    )
    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if not res.get("ok"):
        _print(f"Error: {res.get('error', 'Could not read document')}")
        return 1
    _print(str(res.get("summary") or ""))
    if res.get("preview"):
        _print("")
        _print(str(res.get("preview")))
    return 0


def cmd_note(args: argparse.Namespace) -> int:
    """Plain-English Everyday Notes & Reminders — list, add, done, delete, or undo (ADR 0117)."""
    from sios.core.quick_notes import (
        add_note,
        delete_note,
        list_notes,
        toggle_note_done,
        toggle_note_pin,
        undo_delete_note,
    )

    action = str(getattr(args, "action", None) or "list").strip().lower()
    as_json = bool(getattr(args, "json", False))
    if action == "add":
        res = add_note(
            str(getattr(args, "text", None) or ""),
            tag=str(getattr(args, "tag", None) or ""),
            due_label=str(getattr(args, "due", None) or ""),
            pinned=bool(getattr(args, "pinned", False)),
        )
    elif action == "done":
        res = toggle_note_done(str(getattr(args, "note_id", None) or ""))
    elif action == "pin":
        res = toggle_note_pin(str(getattr(args, "note_id", None) or ""))
    elif action == "delete":
        res = delete_note(str(getattr(args, "note_id", None) or ""))
    elif action == "undo":
        nid = str(getattr(args, "note_id", None) or "").strip() or None
        res = undo_delete_note(note_id=nid)
    else:
        res = list_notes(
            query=str(getattr(args, "query", None) or ""),
            tag=str(getattr(args, "tag", None) or ""),
            include_done=bool(getattr(args, "include_done", False)),
        )

    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if not res.get("ok"):
        _print(f"Error: {res.get('error', 'Notes command failed')}")
        return 1
    _print(str(res.get("summary") or ""))
    if action == "list":
        for n in res.get("notes") or []:
            mark = "[x]" if n.get("done") else "[ ]"
            pin = "[PIN] " if n.get("pinned") else ""
            due = f" (due: {n.get('due_label')})" if n.get("due_label") else ""
            _print(f"  {mark} {pin}{n.get('id')}: {n.get('text')}{due}")
    return 0


def cmd_dupes(args: argparse.Namespace) -> int:
    """Smart Duplicate File Finder with Reversible Cleanup — scan, preview, trash, or undo (ADR 0117)."""
    from sios.core.duplicate_finder import (
        execute_trash_duplicates,
        preview_trash_duplicates,
        scan_duplicates,
        undo_trash_duplicates,
    )

    action = str(getattr(args, "action", None) or "scan").strip().lower()
    as_json = bool(getattr(args, "json", False))
    if action == "preview":
        paths = list(getattr(args, "paths", None) or [])
        res = preview_trash_duplicates(paths)
    elif action == "trash":
        res = execute_trash_duplicates(str(getattr(args, "token", None) or ""))
    elif action == "undo":
        bid = str(getattr(args, "batch_id", None) or "").strip() or None
        res = undo_trash_duplicates(batch_id=bid)
    else:
        folder = str(getattr(args, "folder", None) or "").strip() or None
        res = scan_duplicates(
            folder_path=folder,
            max_files=int(getattr(args, "max_files", 2000)),
        )

    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if not res.get("ok"):
        _print(f"Error: {res.get('error', 'Duplicate finder command failed')}")
        return 1
    _print(str(res.get("summary") or ""))
    if action == "scan":
        for grp in (res.get("groups") or [])[:10]:
            _print(f"  Keep: {grp.get('keep_path')} ({grp.get('size_human')}, {len(grp.get('duplicate_paths') or [])} extra)")
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    """Safe Archive & Zip Helper — inspect, extract, zip, or undo (ADR 0118)."""
    from sios.core.archive_helper import (
        execute_create_zip,
        execute_extract_archive,
        inspect_archive,
        preview_create_zip,
        preview_extract_archive,
        undo_archive_action,
    )

    action = str(getattr(args, "action", None) or "inspect").strip().lower()
    as_json = bool(getattr(args, "json", False))
    target = str(getattr(args, "path", None) or "").strip()
    out_dir = str(getattr(args, "output_dir", None) or "").strip() or None
    token = str(getattr(args, "token", None) or "").strip()

    if action == "undo":
        uid = str(getattr(args, "undo_id", None) or "").strip() or None
        res = undo_archive_action(undo_id=uid)
    elif action == "extract":
        if token:
            res = execute_extract_archive(token)
        else:
            prev = preview_extract_archive(target, output_dir=out_dir)
            if bool(getattr(args, "yes", False)) and prev.get("ok"):
                res = execute_extract_archive(str(prev.get("confirm_token") or ""))
            else:
                res = prev
    elif action == "zip":
        if token:
            res = execute_create_zip(token)
        else:
            sources = list(getattr(args, "sources", None) or [])
            if target:
                sources.insert(0, target)
            zip_name = str(getattr(args, "name", None) or "").strip() or None
            prev = preview_create_zip(sources, zip_name=zip_name, output_dir=out_dir)
            if bool(getattr(args, "yes", False)) and prev.get("ok"):
                res = execute_create_zip(str(prev.get("confirm_token") or ""))
            else:
                res = prev
    else:
        res = inspect_archive(target)

    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if not res.get("ok"):
        _print(f"Error: {res.get('error', 'Archive command failed')}")
        return 1
    _print(str(res.get("summary") or ""))
    return 0


def cmd_calc(args: argparse.Namespace) -> int:
    """Offline Everyday Math, Unit & Timezone Calculator (ADR 0118)."""
    from sios.core.everyday_calc import evaluate_query, get_calc_history

    as_json = bool(getattr(args, "json", False))
    if bool(getattr(args, "history", False)):
        res = get_calc_history()
    else:
        parts = list(getattr(args, "query", None) or [])
        q = " ".join(parts).strip()
        res = evaluate_query(q)

    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if not res.get("ok"):
        _print(f"Error: {res.get('error', 'Calculation failed')}")
        return 1
    _print(str(res.get("summary") or res.get("result") or ""))
    return 0




def cmd_today(args: argparse.Namespace) -> int:
    """Show the adaptive 'What Do You Want to Do Today?' local hub (ADR 0125)."""
    from sios.core.smart_home_hub import build_today_hub

    res = build_today_hub()
    if bool(getattr(args, "json", False)):
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        print(res.get("greeting", "What do you want to do today?"))
        print(res.get("plain_brief", ""))
        for card in res.get("cards") or []:
            print(f"  - {card.get('title')}: {card.get('subtitle')}")
    return 0


def cmd_find_action(args: argparse.Namespace) -> int:
    """Search the unified local 'Ask Anything' Command Palette (ADR 0126)."""
    from sios.core.command_palette import search_palette

    query = " ".join(getattr(args, "query", []) or []).strip()
    limit = int(getattr(args, "limit", 12) or 12)
    res = search_palette(query=query, limit=limit)
    if bool(getattr(args, "json", False)):
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        items = res.get("items") or []
        if not items:
            print("No matching SiOS actions found.")
            return 0
        for item in items:
            print(f"- [{item.get('kind', 'action')}] {item.get('title', '')} — {item.get('subtitle', '')}")
    return 0


def cmd_assist(args: argparse.Namespace) -> int:
    """Run Hybrid/Manual-mode 'Is this what you wanted to do?' preview assist (ADR 0125)."""
    from sios.core.smart_home_hub import suggest_hybrid_assist

    hint = " ".join(getattr(args, "hint", []) or []).strip()
    mode = str(getattr(args, "mode", "hybrid") or "hybrid")
    res = suggest_hybrid_assist(context_hint=hint, mode=mode)
    if bool(getattr(args, "json", False)):
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        print(res.get("question", "Is this what you wanted to do?"))
        for step in res.get("steps") or []:
            print(f"  * {step}")
    return 0


def cmd_continuity(args: argparse.Namespace) -> int:
    """Manage privacy-safe local work moments ('Pick Up Where I Left Off', ADR 0124)."""
    from sios.core.session_continuity import capture_moment, get_resume_brief, list_moments

    action = str(getattr(args, "action", "status") or "status")
    as_json = bool(getattr(args, "json", False))
    if action == "capture":
        res = capture_moment(
            label=str(getattr(args, "label", "") or ""),
            note=str(getattr(args, "note", "") or ""),
            mode=getattr(args, "mode", None),
            workspace=getattr(args, "workspace", None),
        )
        _print(json.dumps(res, indent=2) if as_json else str(res.get("plain_summary") or ""))
        return 0 if res.get("ok") else 1
    if action == "list":
        res = list_moments(limit=int(getattr(args, "limit", 10) or 10))
        if as_json:
            _print(json.dumps(res, indent=2))
            return 0
        items = res.get("moments") or []
        if not items:
            _print("No saved work moments yet.")
            return 0
        for item in items:
            _print(f"{item['id']}  {item.get('label', 'Work moment')} — {item.get('summary', '')}")
        return 0
    res = get_resume_brief()
    _print(json.dumps(res, indent=2) if as_json else str(res.get("plain_summary") or ""))
    return 0


def cmd_apps_ready(args: argparse.Namespace) -> int:
    """List installed desktop apps and ready local runtimes (ADR 0122)."""
    from sios.core.app_concierge import discover_installed_apps, list_pinned_apps

    disc = discover_installed_apps()
    pins = list_pinned_apps()
    payload = {**disc, "pinned": pins["pinned"], "pinned_count": pins["count"]}
    if bool(getattr(args, "json", False)):
        _print(json.dumps(payload, indent=2))
        return 0
    _print(str(disc["summary"]))
    if disc["available_runtimes"]:
        _print("Runtimes: " + ", ".join(disc["available_runtimes"]))
    for app in disc["apps"][:20]:
        _print(f"  - {app['name']}" + (f" ({app['binary']})" if app.get("binary") else ""))
    return 0


def cmd_app_plan(args: argparse.Namespace) -> int:
    """Plan how to run or install any app or game safely offline (ADR 0122)."""
    from sios.core.app_concierge import plan_app_request

    parts = list(getattr(args, "query", []) or [])
    query = " ".join(parts).strip()
    res = plan_app_request(query)
    if bool(getattr(args, "json", False)):
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    _print(str(res.get("summary") or res.get("prompt") or ""))
    for idx, step in enumerate(res.get("steps") or [], 1):
        _print(f"  {idx}. {step}")
    return 0 if res.get("ok") else 1


def cmd_chain(args: argparse.Namespace) -> int:
    """Unified Natural-Language Multi-Step Orchestrator (ADR 0121)."""
    from sios.core.human_orchestrator import list_capabilities, run_orchestrated_request

    as_json = bool(getattr(args, "json", False))
    if bool(getattr(args, "capabilities", False)):
        res = list_capabilities()
        if as_json:
            _print(json.dumps(res, indent=2))
            return 0
        _print(f"SiOS Orchestrator Capabilities ({res['count']} total, max {res['max_steps']} steps):")
        for c in res["capabilities"]:
            _print(f"  - [{c['mode']}] {c['id']}: {c['description']}")
        return 0

    parts = list(getattr(args, "request", []) or [])
    text = " ".join(parts).strip()
    if not text:
        msg = "Provide a request to run, or pass --capabilities."
        if as_json:
            _print(json.dumps({"ok": False, "error": "empty_request", "message": msg}, indent=2))
        else:
            _print(msg)
        return 1

    res = run_orchestrated_request(
        text,
        execute_readonly=not bool(getattr(args, "plan_only", False)),
    )
    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    _print(str(res.get("combined_reply") or res.get("message") or ""))
    return 0 if res.get("ok") else 1


def cmd_power_check(args: argparse.Namespace) -> int:
    """Plain-English Battery, Thermal & Startup Speed Advisor (ADR 0120)."""
    from sios.core.power_startup import get_power_startup_report

    res = get_power_startup_report()
    if bool(getattr(args, "json", False)):
        _print(json.dumps(res, indent=2))
        return 0
    _print(str(res.get("headline") or "Power & Startup Report"))
    _print("  Battery:  " + str(res.get("battery", {}).get("summary", "")))
    _print("  Thermals: " + str(res.get("thermals", {}).get("summary", "")))
    _print("  Startup:  " + str(res.get("startup", {}).get("summary", "")))
    for rec in res.get("recommendations") or []:
        _print("  Tip: " + str(rec))
    return 0


def cmd_pdf(args: argparse.Namespace) -> int:
    """Offline Everyday PDF Combiner & Splitter (ADR 0120)."""
    from sios.core.pdf_toolkit import (
        execute_merge_pdfs,
        execute_split_pdf,
        inspect_pdf,
        preview_merge_pdfs,
        preview_split_pdf,
        undo_pdf_action,
    )

    action = str(getattr(args, "action", "inspect") or "inspect").strip().lower()
    as_json = bool(getattr(args, "json", False))
    files = [str(f).strip() for f in (getattr(args, "files", None) or []) if str(f).strip()]
    out_name = str(getattr(args, "output_name", "") or "").strip() or None
    out_dir = str(getattr(args, "output_dir", "") or "").strip() or None

    if action == "inspect":
        target = files[0] if files else str(getattr(args, "path", "") or "").strip()
        res = inspect_pdf(target)
    elif action == "merge":
        tok = str(getattr(args, "token", "") or "").strip()
        if tok:
            res = execute_merge_pdfs(tok)
        else:
            res = preview_merge_pdfs(files, output_name=out_name, output_dir=out_dir)
            if res.get("ok") and bool(getattr(args, "yes", False)) and res.get("confirm_token"):
                res = execute_merge_pdfs(str(res["confirm_token"]))
    elif action == "split":
        tok = str(getattr(args, "token", "") or "").strip()
        if tok:
            res = execute_split_pdf(tok)
        else:
            target = files[0] if files else str(getattr(args, "path", "") or "").strip()
            pages = str(getattr(args, "pages", "") or "").strip()
            res = preview_split_pdf(target, pages, output_name=out_name, output_dir=out_dir)
            if res.get("ok") and bool(getattr(args, "yes", False)) and res.get("confirm_token"):
                res = execute_split_pdf(str(res["confirm_token"]))
    elif action == "undo":
        uid = str(getattr(args, "undo_id", "") or "").strip() or None
        res = undo_pdf_action(undo_id=uid)
    else:
        res = {"ok": False, "error": f"Unknown pdf action: {action}"}

    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if not res.get("ok"):
        _print(f"Error: {res.get('error', 'PDF command failed')}")
        return 1
    _print(str(res.get("summary") or "Done."))
    return 0


def cmd_rename(args: argparse.Namespace) -> int:
    """Plain-English Safe Batch File Renamer (ADR 0119)."""
    from sios.core.batch_renamer import (
        execute_batch_rename,
        get_rename_history,
        preview_batch_rename,
        undo_batch_rename,
    )

    action = str(getattr(args, "action", "history") or "history").strip().lower()
    as_json = bool(getattr(args, "json", False))

    if action == "history":
        res = get_rename_history()
    elif action == "preview":
        folder = str(getattr(args, "folder", "") or "").strip()
        rule = str(getattr(args, "rule", "clean_names") or "clean_names").strip()
        res = preview_batch_rename(
            folder,
            rule,
            find=str(getattr(args, "find", "") or ""),
            replace=str(getattr(args, "replace", "") or ""),
            case_sensitive=bool(getattr(args, "case_sensitive", False)),
            prefix=str(getattr(args, "prefix", "") or ""),
            suffix=str(getattr(args, "suffix", "") or ""),
            base=str(getattr(args, "base", "") or ""),
            start=int(getattr(args, "start", 1)),
            pad=int(getattr(args, "pad", 2)),
            max_files=int(getattr(args, "max_files", 200)),
        )
        if res.get("ok") and bool(getattr(args, "yes", False)) and res.get("confirm_token"):
            res = execute_batch_rename(str(res["confirm_token"]))
    elif action == "run":
        tok = str(getattr(args, "token", "") or "").strip()
        res = execute_batch_rename(tok)
    elif action == "undo":
        bid = str(getattr(args, "batch_id", "") or "").strip() or None
        res = undo_batch_rename(batch_id=bid)
    else:
        res = {"ok": False, "error": f"Unknown rename action: {action}"}

    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if not res.get("ok"):
        _print(f"Error: {res.get('error', 'Rename command failed')}")
        return 1
    _print(str(res.get("summary") or f"{res.get('count', 0)} rename batch(es) in history."))
    return 0


def cmd_image(args: argparse.Namespace) -> int:
    """Everyday Photo & Image Quick-Fixer (ADR 0119)."""
    from sios.core.image_helper import (
        execute_image_fix,
        inspect_image,
        preview_image_fix,
        undo_image_fix,
    )

    action = str(getattr(args, "action", "inspect") or "inspect").strip().lower()
    as_json = bool(getattr(args, "json", False))
    target = str(getattr(args, "path", "") or getattr(args, "file", "") or "").strip()

    if action == "inspect":
        res = inspect_image(target)
    elif action == "preview":
        fix_op = str(getattr(args, "op", "resize") or "resize").strip()
        out_dir = str(getattr(args, "output_dir", "") or "").strip() or None
        res = preview_image_fix(
            target,
            fix_op,
            max_width=getattr(args, "max_width", None),
            max_height=getattr(args, "max_height", None),
            degrees=int(getattr(args, "degrees", 90)),
            quality=int(getattr(args, "quality", 82)),
            output_dir=out_dir,
        )
        if res.get("ok") and bool(getattr(args, "yes", False)) and res.get("confirm_token"):
            res = execute_image_fix(str(res["confirm_token"]))
    elif action == "run":
        tok = str(getattr(args, "token", "") or "").strip()
        res = execute_image_fix(tok)
    elif action == "undo":
        uid = str(getattr(args, "undo_id", "") or "").strip() or None
        res = undo_image_fix(undo_id=uid)
    else:
        res = {"ok": False, "error": f"Unknown image action: {action}"}

    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if not res.get("ok"):
        _print(f"Error: {res.get('error', 'Image command failed')}")
        return 1
    _print(str(res.get("summary") or "Done."))
    return 0


def cmd_safe_share(args: argparse.Namespace) -> int:
    """Safe Share Privacy Scrubber — inspect photo metadata, make a clean copy, or undo (ADR 0113)."""
    from sios.core.safe_share import (
        create_clean_copy,
        inspect_share_privacy,
        undo_last_share,
    )

    as_json = bool(getattr(args, "json", False))
    if bool(getattr(args, "undo", False)):
        batch_id = getattr(args, "batch_id", None)
        res = undo_last_share(batch_id=batch_id)
        if as_json:
            _print(json.dumps(res, indent=2))
        else:
            _print(res.get("plain_summary") or res.get("error") or str(res))
        return 0 if res.get("ok") else 1

    target = getattr(args, "path", None)
    if not target:
        err = {"ok": False, "error": "Provide a file path to inspect, or pass --undo."}
        _print(json.dumps(err, indent=2) if as_json else err["error"])
        return 1

    res = inspect_share_privacy(target)
    if not res.get("ok"):
        _print(json.dumps(res, indent=2) if as_json else str(res.get("error") or "Inspection failed."))
        return 1

    if bool(getattr(args, "clean_copy", False)):
        tok = str(res.get("confirm_token") or "")
        if not tok:
            err = {"ok": False, "error": "Clean copy is only available for JPEG and PNG photos."}
            _print(json.dumps(err, indent=2) if as_json else err["error"])
            return 1
        cres = create_clean_copy(tok)
        combined = {"inspection": res, "clean_copy": cres, "ok": bool(cres.get("ok"))}
        if as_json:
            _print(json.dumps(combined, indent=2))
        else:
            _print(res.get("plain_summary", ""))
            _print(cres.get("plain_summary") or cres.get("error") or "")
        return 0 if cres.get("ok") else 1

    if as_json:
        _print(json.dumps(res, indent=2))
    else:
        _print(res.get("plain_summary", ""))
    return 0


def cmd_text_helper(args: argparse.Namespace) -> int:
    """100%-Offline Everyday Text Helper — clean, checklist, stats, or redact secrets (ADR 0113)."""
    from sios.core.text_helper import transform_text

    as_json = bool(getattr(args, "json", False))
    mode = str(getattr(args, "mode", "") or "")
    text = str(getattr(args, "text", "") or "")
    res = transform_text(mode, text)
    if as_json:
        _print(json.dumps(res, indent=2))
    elif res.get("ok"):
        _print(res.get("output", ""))
    else:
        _print(str(res.get("error") or "Text transformation failed."))
    return 0 if res.get("ok") else 1


def cmd_devices(args: argparse.Namespace) -> int:
    """Plain-English Connected Device Helper — USB drives, displays, cameras, Bluetooth, audio (ADR 0112)."""
    from sios.core.device_helper import get_connected_devices_summary

    res = get_connected_devices_summary()
    if getattr(args, "json", False):
        _print(json.dumps(res, indent=2))
        return 0
    _print(res["summary"])
    if res["usb_drives"]:
        _print("Removable drives:")
        for d in res["usb_drives"]:
            where = d["mount_path"] if d["mounted"] else "not mounted"
            _print(f"  - {d['label']} ({d['human_size']}, {where})")
    if res["displays"]:
        _print("Displays:")
        for disp in res["displays"]:
            _print(f"  - {disp['connector']}: {disp['resolution']}")
    if res["cameras"]:
        _print("Cameras:")
        for cam in res["cameras"]:
            _print(f"  - {cam['label']} ({cam['device_path']})")
    if res["next_steps"]:
        _print("Next steps:")
        for step in res["next_steps"]:
            _print(f"  - {step}")
    return 0


def cmd_phrases(args: argparse.Namespace) -> int:
    """Offline 'What Can I Ask?' Human Phrasebook (ADR 0112)."""
    from sios.core.phrasebook import get_phrasebook, search_phrases

    query_parts = getattr(args, "query", None) or []
    query = " ".join(query_parts).strip()
    mode = getattr(args, "mode", None)
    limit = int(getattr(args, "limit", 12) or 12)
    as_json = bool(getattr(args, "json", False))

    if query:
        res = search_phrases(query, limit=limit, mode=mode)
        if as_json:
            _print(json.dumps(res, indent=2))
            return 0
        matches = res.get("matches") or []
        if not matches:
            _print(f"No phrases matched '{query}'. Try: sios phrases")
            return 0
        _print(f"Found {len(matches)} phrase(s) for '{query}' ({res['mode_label']} mode):")
        for m in matches:
            _print(f"  - \"{m['phrase']}\" [{m['category']}] — {m['description']}")
        return 0

    res = get_phrasebook(mode=mode)
    if as_json:
        _print(json.dumps(res, indent=2))
        return 0
    _print(res["summary"])
    _print(f"Starter phrases for {res['mode_label']} mode:")
    for item in res.get("starter_phrases") or []:
        _print(f"  - \"{item['phrase']}\" [{item['category']}]")
    for cat in res.get("categories") or []:
        _print(f"\n{cat['label']} ({cat['count']}):")
        for p in cat["phrases"]:
            _print(f"  - \"{p['phrase']}\" — {p['description']}")
    return 0


def cmd_minitool(args: argparse.Namespace) -> int:
    """Offline Mini-Tool Maker — create, list, or delete sandboxed single-file mini-apps (ADR 0111)."""
    from sios.core.mini_tool_forge import (
        create_mini_tool,
        delete_mini_tool,
        list_mini_tools,
        request_delete_mini_tool,
    )

    action = str(getattr(args, "action", None) or "list").strip().lower()
    rest = list(getattr(args, "target", None) or [])
    as_json = bool(getattr(args, "json", False))

    if action == "create":
        req = " ".join(rest).strip()
        res = create_mini_tool(req)
        if as_json:
            _print(json.dumps({k: v for k, v in res.items() if k != "html"}, indent=2))
        else:
            _print(res.get("message") or res.get("error") or str(res))
        return 0 if res.get("ok") else 1

    if action == "delete":
        tool_id = rest[0].strip() if rest else ""
        if not tool_id:
            err = {"ok": False, "error": "Provide a mini-tool id to delete."}
            _print(json.dumps(err, indent=2) if as_json else err["error"])
            return 1
        step1 = request_delete_mini_tool(tool_id)
        if not step1.get("ok"):
            _print(json.dumps(step1, indent=2) if as_json else str(step1.get("error")))
            return 1
        if bool(getattr(args, "confirm", False)):
            res = delete_mini_tool(tool_id, str(step1["confirm_token"]))
            _print(json.dumps(res, indent=2) if as_json else (res.get("message") or res.get("error") or ""))
            return 0 if res.get("ok") else 1
        if as_json:
            _print(json.dumps(step1, indent=2))
        else:
            _print(f"Pass --confirm to delete mini-tool '{tool_id}'.")
        return 0

    res = list_mini_tools()
    if as_json:
        _print(json.dumps(res, indent=2))
    else:
        tools = res.get("tools") or []
        if not tools:
            _print("No offline mini-tools saved yet. Try: sios minitool create pomodoro timer")
        else:
            for t in tools:
                _print(f"- {t['tool_id']}: {t['title']} ({t['template_label']})")
    return 0


def cmd_welcome(args: argparse.Namespace) -> int:
    """15-Second 'Meet SiOS' Guided Welcome (ADR 0110, lazy-imported)."""
    from sios.core.guided_welcome import (
        apply_welcome_choices,
        get_welcome_status,
        skip_welcome,
    )

    action = str(getattr(args, "welcome_action", None) or "status").strip().lower()
    as_json = bool(getattr(args, "json", False))

    if action == "skip":
        res = skip_welcome()
        if as_json:
            _print(json.dumps(res, indent=2))
        else:
            _print(str(res.get("message") or ""))
        return 0 if res.get("ok") else 1

    if action == "apply":
        mode = str(getattr(args, "mode", None) or "talk")
        power = str(getattr(args, "power", None) or "balanced")
        comfort = str(getattr(args, "comfort", None) or "normal")
        local_only = not bool(getattr(args, "allow_network", False))
        res = apply_welcome_choices(
            mode=mode,
            power_profile=power,
            comfort=comfort,
            local_only=local_only,
        )
        if as_json:
            _print(json.dumps(res, indent=2))
        else:
            _print(str(res.get("message") or ""))
            for p in res.get("starter_prompts") or []:
                _print(f"  Try: {p}")
        return 0 if res.get("ok") else 1

    status = get_welcome_status()
    if as_json:
        _print(json.dumps(status, indent=2))
        return 0
    active = status.get("active") or {}
    hw = status.get("hardware_summary") or {}
    _print(str(status.get("message") or ""))
    _print(
        f"Current: mode={active.get('mode')}, power={active.get('power_profile')}, "
        f"comfort={active.get('comfort')}, local_only={active.get('local_only')}"
    )
    _print(f"Hardware: {hw.get('summary') or hw.get('tier_label')}")
    for p in status.get("starter_prompts") or []:
        _print(f"  Try: {p}")
    return 0


def cmd_privacy_receipt(args: argparse.Namespace) -> int:
    """Verifiable 'Prove My Privacy' & Weekly Privacy Receipt (ADR 0109 / ADR 0144, lazy-imported)."""
    as_json = bool(getattr(args, "json", False))
    do_verify = bool(getattr(args, "verify", False))
    days = int(getattr(args, "days", 7) or 7)
    if do_verify:
        from sios.core.offline_catchup_receipt import (
            build_weekly_privacy_receipt,
            verify_privacy_receipt,
        )

        receipt = build_weekly_privacy_receipt(days=days)
        verification = verify_privacy_receipt(receipt)
        payload = {"ok": bool(verification.get("valid")), "receipt": receipt, "verification": verification}
        if as_json:
            _print(json.dumps(payload, indent=2))
            return 0 if payload["ok"] else 1
        _print(receipt["plain_text"])
        _print(f"Verification: {'VALID' if verification['valid'] else 'INVALID'} ({verification['actual_digest']})")
        return 0 if verification["valid"] else 1

    from sios.core.privacy_receipt import (
        export_privacy_receipt,
        generate_privacy_receipt,
        request_export_receipt,
    )

    do_export = bool(getattr(args, "export", False))

    if do_export:
        step1 = request_export_receipt()
        if not step1.get("ok"):
            res = step1
        else:
            res = export_privacy_receipt(str(step1.get("confirm_token") or ""))
    else:
        res = generate_privacy_receipt()

    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if do_export:
        _print(str(res.get("message") or ""))
        if res.get("receipt_sha256"):
            _print(f"SHA-256: {res['receipt_sha256']}")
        return 0 if res.get("ok") else 1

    _print(str(res.get("plain_english_summary") or ""))
    _print(f"Overall: {res.get('overall_status')} | SHA-256: {res.get('receipt_sha256')}")
    for chk in res.get("checks") or []:
        _print(f"  [{chk.get('status')}] {chk.get('label')}: {chk.get('detail')}")
    return 0 if res.get("ok") else 1


def cmd_import_old_os(args: argparse.Namespace) -> int:
    """Optional, read-only-first Old-OS File Importer with Undo (ADR 0109, lazy-imported)."""
    from sios.core.old_os_import import (
        apply_old_os_import,
        preview_old_os_import,
        undo_old_os_import,
    )

    as_json = bool(getattr(args, "json", False))
    do_undo = bool(getattr(args, "undo", False))
    do_apply = bool(getattr(args, "apply", False))
    source_root = str(getattr(args, "source_root", None) or "").strip()
    raw_cats = getattr(args, "categories", None)
    cats = [c.strip() for c in str(raw_cats).split(",") if c.strip()] if raw_cats else None

    if do_undo:
        batch_id = source_root if source_root else None
        res = undo_old_os_import(batch_id)
    elif do_apply:
        prev = preview_old_os_import(source_root, categories=cats)
        if not prev.get("ok"):
            res = prev
        else:
            res = apply_old_os_import(str(prev.get("confirm_token") or ""))
    else:
        res = preview_old_os_import(source_root, categories=cats)

    if as_json:
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    _print(str(res.get("message") or res.get("summary") or ""))
    return 0 if res.get("ok") else 1


def cmd_fix(args: argparse.Namespace) -> int:
    """Plain-English Fix-It troubleshooter (ADR 0104, lazy-imported)."""
    from sios.core.troubleshooter import diagnose

    query_parts = list(getattr(args, "query", None) or [])
    query = " ".join(str(p) for p in query_parts).strip()
    category = "general" if getattr(args, "scan", False) else getattr(args, "category", None)
    as_json = bool(getattr(args, "json", False))

    res = diagnose(query, category=category)
    if as_json:
        _print(json.dumps(res, indent=2))
        return 0

    _print(f"[{res['category']}] {res['headline']}")
    fixes = res.get("suggested_fixes") or []
    if fixes:
        _print("Suggested safe fixes:")
        for fx in fixes:
            _print(f"  - {fx['label']} ({fx['action_id']}): {fx['plain_description']}")
    return 0


def cmd_cleanup(args: argparse.Namespace) -> int:
    from sios.core.storage_cleaner import clean_items, scan_storage, undo_cleanup

    action = getattr(args, "cleanup_action", "scan")
    as_json = bool(getattr(args, "json", False))

    if action == "scan":
        thresh = getattr(args, "large_threshold", None)
        kwargs: dict[str, Any] = {}
        if thresh is not None:
            kwargs["large_threshold_bytes"] = int(thresh)
        res = scan_storage(**kwargs)
        if as_json:
            _print(json.dumps(res, indent=2))
        else:
            _print(str(res.get("summary") or ""))
            for item in res.get("candidates", [])[:15]:
                _print(f"- [{item['id']}] {item['name']} ({item['size_human']}): {item['reason']}")
        return 0

    if action == "clean":
        items = list(getattr(args, "items", None) or [])
        if not items:
            msg = "Provide one or more item ids from 'sios cleanup scan' to stage into reversible trash."
            _print(json.dumps({"ok": False, "error": msg}, indent=2) if as_json else msg)
            return 1
        if not getattr(args, "yes", False):
            msg = "Moving files to reversible trash requires --yes to confirm."
            _print(json.dumps({"ok": False, "requires_confirmation": True, "error": msg}, indent=2) if as_json else msg)
            return 1
        res = clean_items(items)
        if as_json:
            _print(json.dumps(res, indent=2))
        else:
            _print(str(res.get("summary") or res.get("error") or ""))
        return 0 if res.get("ok") else 1

    if action == "undo":
        items = list(getattr(args, "items", None) or [])
        batch_id = items[0] if items else ""
        if not batch_id:
            msg = "Provide a batch id to restore, e.g. 'sios cleanup undo <batch_id> --yes'."
            _print(json.dumps({"ok": False, "error": msg}, indent=2) if as_json else msg)
            return 1
        if not getattr(args, "yes", False):
            msg = "Restoring a cleanup batch requires --yes to confirm."
            _print(json.dumps({"ok": False, "requires_confirmation": True, "error": msg}, indent=2) if as_json else msg)
            return 1
        res = undo_cleanup(batch_id)
        if as_json:
            _print(json.dumps(res, indent=2))
        else:
            _print(str(res.get("summary") or res.get("error") or ""))
        return 0 if res.get("ok") else 1

    return 1


def cmd_remote(args: argparse.Namespace) -> int:
    if args.url is None:
        cfg = load_config()
        _print(cfg.get("mother_remote") or "not set")
        return 0
    _print(set_mother_remote(args.url))
    return 0


def cmd_contribute(args: argparse.Namespace) -> int:
    if args.allow:
        _print(set_contribute(True))
    elif args.deny:
        _print(set_contribute(False))
    else:
        result = contribute_improvements()
        _print(result["message"])
    return 0


def cmd_update(_: argparse.Namespace) -> int:
    result = pull_improvements()
    _print(result["message"])
    return 0 if result.get("ok") or "Local mode" in result.get("message", "") else 1


def cmd_improve(args: argparse.Namespace) -> int:
    from sios.self_improve.apply import rollback_last_improvement
    from sios.self_improve.journal import (
        format_improvement_journal,
        load_improve_settings,
        update_improve_settings,
    )
    from sios.self_improve.loop import SelfImprovementLoop

    if getattr(args, "journal", False):
        _print(format_improvement_journal(limit=15))
        return 0
    if getattr(args, "undo", False):
        ok, msg = rollback_last_improvement()
        _print(msg)
        return 0 if ok else 1
    if getattr(args, "pause", False):
        update_improve_settings(paused=True)
        _print("Self-improvement paused.")
        return 0
    if getattr(args, "resume", False):
        update_improve_settings(paused=False)
        _print("Self-improvement resumed.")
        return 0
    if getattr(args, "ask_first", None) in {"on", "off"}:
        val = args.ask_first == "on"
        update_improve_settings(approval_required=val)
        _print(f"Approval required before self-improvement: {'on' if val else 'off'}.")
        return 0
    if getattr(args, "status", False):
        s = load_improve_settings()
        _print(json.dumps(s.to_dict(), indent=2))
        return 0
    if getattr(args, "loop", False):
        res = SelfImprovementLoop().run_once(force=bool(getattr(args, "now", False)))
        _print(f"[{res.status}] {res.title or 'self-improve'}: {res.reason}")
        return 0 if res.status in {"applied", "pending_approval", "no_candidates", "deferred"} or args.allow_reject else 1

    if not getattr(args, "now", False) and not _background_gate("the self-improvement check"):
        return 0
    _renice_background()
    result = run_improvement_cycle(demo=True)
    _print(result.summary())
    return 0 if result.accepted or args.allow_reject else 1


def cmd_rollback(_: argparse.Namespace) -> int:
    if rollback_last():
        _print("Restored the previous version.")
        return 0
    _print("There is no earlier version to restore.")
    return 1


def cmd_recover(_: argparse.Namespace) -> int:
    _print(recover())
    return 0


def cmd_log(args: argparse.Namespace) -> int:
    entries = read_log(limit=args.limit)
    if not entries:
        _print("No improvement history yet.")
        return 0
    for entry in entries:
        _print(json.dumps(entry, sort_keys=True))
    return 0


def cmd_installer(args: argparse.Namespace) -> int:
    from pathlib import Path
    from sios.install.executor import execute_install
    from sios.install.planner import DEFAULT_MIN_OLD_OS_FREE_BYTES, DEFAULT_MIN_SIOS_BYTES, GIB
    from sios.install.ui import build_installer_screen, format_screen, run_text_installer

    choice_raw = args.choice
    confirm_replace = bool(getattr(args, "confirm_replace", False))
    if not choice_raw:
        if getattr(args, "interactive", False):
            mode, confirmed = run_text_installer()
            if not mode:
                return 1
            choice_raw = mode
            confirm_replace = confirm_replace or confirmed
        else:
            screen = build_installer_screen()
            if getattr(args, "json", False):
                _print(json.dumps(screen.to_dict(), indent=2))
            else:
                _print(format_screen(screen))
                _print("\nRe-run with --choice alongside|replace (or --interactive).")
            return 0

    mode = "alongside" if choice_raw in {"dual-boot", "alongside", "1"} else None
    if choice_raw in {"replace", "2"}:
        mode = "replace"
    if mode is None:
        _print("Choice must be alongside (dual-boot) or replace.")
        return 2

    target_disk = getattr(args, "target_disk", None)
    real_mode = bool(args.real)
    understand_flag = bool(args.understand)
    if getattr(args, "interactive", False) and not target_disk:
        import subprocess
        lsblk = subprocess.run(
            ["lsblk", "-dnpo", "NAME,SIZE,TYPE"],
            capture_output=True,
            text=True,
            check=False,
        )
        disks = [
            parts[0]
            for line in (lsblk.stdout or "").splitlines()
            for parts in [line.split()]
            if len(parts) >= 3 and parts[2] == "disk" and not parts[0].startswith("/dev/loop") and not parts[0].startswith("/dev/sr")
        ]
        if disks:
            _print("\nDetected target disk(s): " + ", ".join(disks))
            picked = input(f"Target disk [{disks[0]}]: ").strip() or disks[0]
            target_disk = picked
            if Path("/etc/sios-live-iso").is_file() or Path("/run/live/medium").is_dir():
                real_mode = True
                understand_flag = True

    if target_disk:
        import os
        from sios.security.priv_helper import has_priv_helper, run_priv_helper_interactive

        if real_mode and hasattr(os, "geteuid") and os.geteuid() != 0 and has_priv_helper():
            helper_args = [
                "--choice", mode,
                "--target-disk", str(target_disk),
                "--real",
            ]
            if understand_flag:
                helper_args.append("--i-understand-this-will-modify-disks")
            if confirm_replace:
                helper_args.append("--confirm-replace")
            if getattr(args, "confirm_bitlocker_key", False):
                helper_args.append("--confirm-bitlocker-key")
            if getattr(args, "rootfs", None):
                helper_args.extend(["--rootfs", str(args.rootfs)])
            if getattr(args, "size_gb", None):
                helper_args.extend(["--size-gb", str(args.size_gb)])
            if getattr(args, "min_sios_gb", None):
                helper_args.extend(["--min-sios-gb", str(args.min_sios_gb)])
            if getattr(args, "min_old_free_gb", None) is not None:
                helper_args.extend(["--min-old-free-gb", str(args.min_old_free_gb)])
            if getattr(args, "extra_cmdline", None):
                helper_args.extend(["--extra-cmdline", str(args.extra_cmdline)])
            if getattr(args, "json", False):
                helper_args.append("--json")
            return run_priv_helper_interactive("install-disk", *helper_args)

        min_sios = int(args.min_sios_gb * GIB) if getattr(args, "min_sios_gb", None) else DEFAULT_MIN_SIOS_BYTES
        min_old = int(args.min_old_free_gb * GIB) if getattr(args, "min_old_free_gb", None) is not None else DEFAULT_MIN_OLD_OS_FREE_BYTES
        req_bytes = int(args.size_gb * GIB) if getattr(args, "size_gb", None) else None
        rootfs = Path(args.rootfs) if getattr(args, "rootfs", None) else None
        res = execute_install(
            mode=mode,
            target_disk=target_disk,
            rootfs_source=rootfs,
            real=real_mode,
            understand=understand_flag,
            confirm_replace=confirm_replace,
            confirm_bitlocker_key=bool(getattr(args, "confirm_bitlocker_key", False)),
            requested_sios_bytes=req_bytes,
            min_sios_bytes=min_sios,
            min_old_os_free_bytes=min_old,
            extra_cmdline=getattr(args, "extra_cmdline", "quiet") or "quiet",
        )
        if getattr(args, "json", False):
            _print(json.dumps(res.to_dict(), indent=2))
        else:
            _print(res.message)
            for step in res.steps_completed:
                _print(f"  - {step}")
        return 0 if res.ok else 1

    # Legacy lsblk dry-run planner when no --target-disk is passed
    from sios.installer import CHOICE_DUAL, CHOICE_REPLACE

    legacy_choice = CHOICE_DUAL if mode == "alongside" else CHOICE_REPLACE
    plan = build_plan(legacy_choice, dry_run=not args.real)
    _print(execute_plan(plan, real=args.real, understand=args.understand))
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    """Launch the local Breath Evolved web shell."""
    import time
    import webbrowser
    from sios.ui.web_shell import BreathShellServer

    host = str(getattr(args, "host", "127.0.0.1") or "127.0.0.1").strip()
    if host != "127.0.0.1":
        _print(f"Refused: sios web only allows --host 127.0.0.1 (got {host!r}).")
        return 2
    port = int(getattr(args, "port", 7860) or 7860)
    srv = BreathShellServer(host=host, port=port)
    bound_host, bound_port = srv.start()
    url = f"http://{bound_host}:{bound_port}"
    _print(f"SiOS Breath Evolved web shell running at {url} (Ctrl+C to stop)")
    if not getattr(args, "no_browser", False):
        try:
            webbrowser.open(srv.launch_url())
        except Exception:
            pass
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
    return 0


def cmd_status(_: argparse.Namespace) -> int:
    cfg = run_first_boot()
    _print(f"SiOS {__version__}")
    _print(mode_status())
    _print(f"Profile: {(cfg.get('adaptive') or {}).get('tier', 'unknown')}")
    _print(f"LLM backend setting: {cfg.get('llm_backend')}")
    return 0


def cmd_undo(args: argparse.Namespace) -> int:
    goal_ref = getattr(args, "goal", None)
    as_json = bool(getattr(args, "json", False))
    preview_flag = bool(getattr(args, "preview", False))
    apply_flag = bool(getattr(args, "apply", False))
    confirm_token = str(getattr(args, "confirm", None) or "").strip()

    if goal_ref:
        from sios.journal import undo_goal

        _print(undo_goal(goal_ref))
        return 0

    if confirm_token or apply_flag:
        from sios.core.rewind_hub import apply_undo_last

        res = apply_undo_last(confirm_token)
        if as_json:
            _print(json.dumps(res, indent=2))
        else:
            _print(str(res.get("message") or res.get("error") or "Done."))
        return 0 if res.get("ok") else 1

    # Keep backwards compatibility for legacy bare `sios undo` when an un-undone journal entry exists
    if not as_json and not preview_flag:
        from sios.journal import read_entries, undo_last

        has_journal_undo = any(
            not e.get("undone") and e.get("undo") is not None
            for e in read_entries()
        )
        if has_journal_undo:
            _print(undo_last())
            return 0

    from sios.core.rewind_hub import preview_undo_last

    prev = preview_undo_last()
    if as_json:
        _print(json.dumps(prev, indent=2))
    else:
        _print(str(prev.get("plain_english") or prev.get("message") or "Nothing to undo."))
        if prev.get("has_undo") and prev.get("confirm_command"):
            _print(f"To confirm and restore, run: {prev['confirm_command']}")
    return 0



def cmd_field_report(args: argparse.Namespace) -> int:
    from sios.core.field_kit import build_field_report_preview, run_field_kit, save_field_report

    run_mic = bool(getattr(args, "mic_test", False))
    confirmed = bool(getattr(args, "yes", False))
    rep = run_field_kit(run_mic_test=run_mic, mic_confirmed=confirmed)
    out_dir = getattr(args, "output_dir", None) or None
    if bool(getattr(args, "save", False)):
        saved = save_field_report(rep, output_dir=out_dir)
        if bool(getattr(args, "json", False)):
            _print(json.dumps(saved, indent=2))
            return 0
        _print("=== Privacy-scrubbed report saved (mode 0600, zero network) ===")
        _print(saved["markdown"])
        _print(f"Saved Markdown: {saved['md_path']}")
        _print(f"Saved JSON:     {saved['json_path']}")
        return 0
    preview = build_field_report_preview(rep, output_dir=out_dir)
    if bool(getattr(args, "json", False)):
        _print(preview["json_text"].rstrip())
        return 0
    _print(preview["markdown"].rstrip())
    _print("")
    _print(f"Preview only (nothing written). To save (mode 0600) to {preview['target_dir']}, run: sios field-report --save")
    return 0

def cmd_preflight(args: argparse.Namespace) -> int:
    from sios.core.hardware_preflight import run_hardware_preflight

    res = run_hardware_preflight()
    if bool(getattr(args, "json", False)):
        _print(json.dumps(res, indent=2))
        return 0
    _print(str(res.get("plain_summary") or ""))
    _print(f"Verdict: {res.get('verdict')} | Recommended mode: {res.get('recommended_install_mode')}")
    for chk in res.get("checks") or []:
        tag = str(chk.get("status") or "ok").upper()
        _print(f"  [{tag}] {chk.get('title')}: {chk.get('summary')}")
    return 0


def cmd_open_any(args: argparse.Namespace) -> int:
    from sios.core.open_anything_concierge import list_supported_formats, plan_open_anything

    target = str(getattr(args, "target", "") or "").strip()
    as_json = bool(getattr(args, "json", False))
    if not target or bool(getattr(args, "supported", False)):
        res = list_supported_formats()
        if as_json:
            _print(json.dumps(res, indent=2))
            return 0
        _print(str(res.get("plain_summary") or ""))
        for cat in res.get("categories") or []:
            exts = ", ".join(cat.get("extensions") or [])
            _print(f"  - {cat.get('label')} ({exts}): {cat.get('strategy')}")
        return 0

    res = plan_open_anything(target)
    if as_json:
        _print(json.dumps(res, indent=2))
        return 1 if res.get("blocked") else 0
    _print(str(res.get("plain_summary") or ""))
    if res.get("blocked"):
        return 1
    _print(f"Format: {res.get('format_label')} | Recommended: {res.get('recommended_tier')}")
    nat = res.get("native_route") or {}
    if nat.get("summary"):
        _print(f"  [Native] {nat['summary']}")
    comp = res.get("compat_route") or {}
    if comp.get("applicable") and comp.get("summary"):
        _print(f"  [Compatibility] {comp['summary']}")
    if res.get("manual_option"):
        _print(f"  [Manual] {res['manual_option']}")
    return 0


def cmd_changes(args: argparse.Namespace) -> int:
    from sios.journal import format_recent

    _print(format_recent(args.limit))
    return 0


def cmd_memory(args: argparse.Namespace) -> int:
    from sios.memory import (
        AdaptiveMemoryStore,
        BundleVerificationError,
        HabitLearner,
        KnowledgeTransfer,
        forget,
        recall,
        remember,
    )

    action = getattr(args, "action", None)
    target = getattr(args, "target", None)
    as_json = bool(getattr(args, "json", False))

    if action == "status":
        store = AdaptiveMemoryStore()
        st = store.stats()
        habits = HabitLearner(store).detect()
        kt = KnowledgeTransfer()
        payload = {"stats": st, "habit_count": len(habits), "key_status": kt.key_status()}
        if as_json:
            _print(json.dumps(payload, indent=2))
        else:
            _print(f"Adaptive Memory: {st['total_items']} items, {st['total_events']} events, {len(habits)} habits")
            _print(f"  DB: {st['db_path']} ({st['db_bytes']} bytes)")
            _print(f"  Signed transfer key: {payload['key_status']['backend']} (sealed={payload['key_status']['sealed']})")
        return 0

    if action == "search":
        q = (target or "").strip()
        store = AdaptiveMemoryStore()
        matches = [m.to_dict() for m in store.search(q)]
        if as_json:
            _print(json.dumps({"query": q, "count": len(matches), "items": matches}, indent=2))
        elif not matches:
            _print(f"No adaptive memory matches for '{q}'.")
        else:
            for m in matches:
                _print(f"[{m['kind']}] {m['title']}: {m['content']} (id={m['id']})")
        return 0

    if action == "habits":
        store = AdaptiveMemoryStore()
        habits = [h.to_dict() for h in HabitLearner(store).detect()]
        if as_json:
            _print(json.dumps({"count": len(habits), "habits": habits}, indent=2))
        elif not habits:
            _print("No repeated habits detected yet.")
        else:
            for h in habits:
                _print(f"- {h['title']} ({h['occurrences']}x, conf {h['confidence']}): {h['suggestion']}")
        return 0

    if action == "export":
        if not target:
            _print("Usage: sios memory export <path>")
            return 2
        store = AdaptiveMemoryStore()
        kt = KnowledgeTransfer()
        res = kt.export_bundle(store, target, source_model=str(getattr(args, "model", "") or ""))
        if as_json:
            _print(json.dumps(res, indent=2))
        else:
            _print(f"Exported signed knowledge bundle: {res['bundle_path']} (sha256={res['content_sha256'][:16]}...)")
        return 0

    if action == "import":
        if not target:
            _print("Usage: sios memory import <path>")
            return 2
        store = AdaptiveMemoryStore()
        kt = KnowledgeTransfer()
        try:
            res = kt.import_bundle(store, target, target_model=str(getattr(args, "model", "") or ""))
        except BundleVerificationError as exc:
            if as_json:
                _print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            else:
                _print(f"Bundle verification failed: {exc}")
            return 1
        if as_json:
            _print(json.dumps(res, indent=2))
        else:
            _print(f"Imported {res['imported_items']} verified items (sha256={res['content_sha256'][:16]}...).")
        return 0

    if args.forget:
        _print(forget(args.forget))
    elif args.remember:
        _print(remember(args.remember))
    else:
        _print(recall())
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    from sios.memory import read_history

    items = read_history(args.limit)
    if not items:
        _print("No past tasks yet.")
    for h in items:
        mark = "" if h.get("ok", True) else "  [failed]"
        _print(f"{h.get('time')}: {h.get('user')}{mark}")
    return 0


def cmd_model(args: argparse.Namespace) -> int:
    if getattr(args, "action", None) == "fetch-voice":
        from sios.models import fetch_voice_model
        res = fetch_voice_model("supertonic-3", dry_run=bool(getattr(args, "dry_run", False)), online_check=(lambda: False) if getattr(args, "offline", False) else None)
        print(json.dumps(res.to_dict(), indent=2) if getattr(args, "json", False) else res.message)
        return 0 if res.status in ("fetched", "already_installed", "dry_run", "offline_fallback") else 1
    if getattr(args, "action", None) == "fetch":
        from sios.models import fetch_first_boot_model

        res = fetch_first_boot_model(
            dry_run=bool(getattr(args, "dry_run", False)),
            offline=bool(getattr(args, "offline", False)),
            tier=getattr(args, "tier", None),
        )
        if getattr(args, "json", False):
            _print(json.dumps(res.to_dict(), indent=2))
        else:
            _print(res.message)
        return 0 if res.status != "error" else 1

    from sios.llm import describe_backend, ollama_models, select_backend

    run_first_boot()
    cfg = load_config()
    installed = ollama_models()
    _print("Ollama: " + ("running, models: " + (", ".join(installed) or "none") if installed is not None else "not running"))
    _print(f"Hardware profile: {(cfg.get('adaptive') or {}).get('tier', 'unknown')}")
    _print(f"SiOS would chat with: {describe_backend(select_backend())}")
    return 0


def cmd_snapshot(args: argparse.Namespace) -> int:
    from pathlib import Path
    from sios.install.snapshots import create_snapshot, list_snapshots, rollback_snapshot

    top = Path(args.top)
    if args.action == "list":
        snaps = list_snapshots(top)
        if args.json:
            _print(json.dumps([s.to_dict() for s in snaps], indent=2))
        elif not snaps:
            _print("No snapshots found.")
        else:
            for s in snaps:
                _print(f"{s.name}  ({s.label})  {s.reason}")
        return 0
    if args.action == "create":
        snap = create_snapshot(top, args.label or "manual", reason=args.reason or "")
        _print(json.dumps(snap.to_dict(), indent=2) if args.json else f"Created snapshot: {snap.name}")
        return 0
    if args.action == "rollback":
        if not args.name:
            _print("Specify --name <snapshot_name> to roll back.")
            return 2
        res = rollback_snapshot(top, args.name)
        _print(json.dumps(res, indent=2) if args.json else f"Rolled back to {res['rolled_back_to']} (previous saved as {res['previous_saved_as']}).")
        return 0
    return 2


def cmd_bench(args: argparse.Namespace) -> int:
    if getattr(args, "heldout", False):
        from sios.goals.heldout_bench import format_heldout_report, run_heldout_benchmark

        report = run_heldout_benchmark(
            split=getattr(args, "split", "tuning"),
            llm_mode=getattr(args, "llm", "sim"),
            model=getattr(args, "model", None),
            only=args.only.split(",") if args.only else None,
            save_tag=getattr(args, "save", None),
        )
        if args.json:
            _print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            _print(format_heldout_report(report, show_failures=not getattr(args, "brief", False)))
        return 0 if report["passed"] == report["total"] else 1

    from sios.bench import add_case, add_failed_tasks, format_bench, run_bench, save_report

    if args.add:
        cid = add_case(
            args.add,
            expect_tools=[t.strip() for t in (args.expect_tool or "").split(",") if t.strip()],
            reply_contains=[t.strip() for t in (args.expect_reply or "").split("|") if t.strip()],
        )
        _print(f"Added bench case {cid}.")
        return 0
    if args.add_failed:
        added = add_failed_tasks()
        _print(f"Added {len(added)} failed task(s) as bench cases." if added else "No failed tasks found.")
        return 0
    backend = "mock" if args.mock else (args.backend or "mock")
    if getattr(args, "background", False):
        if not _background_gate("the scoreboard"):
            return 0
        _renice_background()
    report = run_bench(backend, only=args.only.split(",") if args.only else None)
    if getattr(args, "smoothness", False):
        from sios.comfort.smooth import format_smoothness, run_smoothness

        report["smoothness"] = run_smoothness(user=getattr(args, "stress_user", "active"))
    save_report(report)
    if args.json:
        _print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        _print(format_bench(report, verbose=args.verbose))
        if "smoothness" in report:
            _print("")
            _print(format_smoothness(report["smoothness"]))
    return 0 if report["passed"] == report["total"] else 1


def cmd_open(args: argparse.Namespace) -> int:
    if getattr(args, "install_xdg", False):
        from sios.opener.xdg import install_xdg_associations

        info = install_xdg_associations()
        _print(f"Installed XDG double-click handler: {info['desktop_file']} ({info['mime_count']} MIME types)")
        return 0

    if not args.target:
        _print("Usage: sios open <file-or-app>")
        return 2

    def ask(question: str) -> bool:
        if args.yes:
            return True
        if not sys.stdin.isatty():
            return False
        try:
            return input(question + " [y/N] ").strip().lower() in {"y", "yes"}
        except (EOFError, KeyboardInterrupt):
            return False

    target_str = " ".join(args.target)
    if getattr(args, "double_click", False) or getattr(args, "manual", False):
        from sios.opener.handlers import double_click_open

        res = double_click_open(target_str, confirm=ask, manual=bool(getattr(args, "manual", False)))
        _print(res.reply)
        if args.explain:
            _print(f"Kind: {res.kind} | Strategy: {res.strategy}")
            if res.manual_hint:
                _print(res.manual_hint)
        return 0 if res.ok else 1

    from sios.opener.resolve import open_anything

    result = open_anything(target_str, confirm=ask)
    _print(result.reply)
    if args.explain:
        _print("Tried: " + ", ".join(result.tried))
        if result.isolation:
            _print("Isolation: " + result.isolation)
    return 0 if result.ok else 1


def cmd_recipes(args: argparse.Namespace) -> int:
    """List Personal Plain-English Recipes (ADR 0127), or opener recipes with --opener."""
    if getattr(args, "opener", False):
        from sios.opener.recipes import load_recipes

        items = load_recipes()
        if getattr(args, "json", False):
            _print(json.dumps({"ok": True, "recipes": items}, indent=2))
            return 0
        if not items:
            _print("No opener recipes saved yet.")
        for key, r in sorted(items.items()):
            _print(f"{key}: {r.get('strategy')}" + (f" ({r['package']})" if r.get("package") else "") + f" [{r.get('verified_tier')} hardware]")
        return 0

    from sios.core.personal_recipes import list_recipes

    res = list_recipes()
    if getattr(args, "json", False):
        _print(json.dumps(res, indent=2))
        return 0
    _print(f"Personal Recipes ({res['count']} total: {res['builtin_count']} built-in, {res['custom_count']} custom):")
    for r in res.get("recipes") or []:
        tag = "built-in" if r.get("builtin") else "custom"
        _print(f"  - {r['name']} ({r['id']}, {tag}): {r.get('description') or r.get('prompt')}")
    return 0


def cmd_run_recipe(args: argparse.Namespace) -> int:
    """Preview or run a Personal Plain-English Recipe (ADR 0127)."""
    from sios.core.personal_recipes import preview_recipe, run_recipe

    target = " ".join(getattr(args, "name", None) or []).strip()
    if getattr(args, "preview", False):
        res = preview_recipe(target)
    else:
        res = run_recipe(target, confirm_token=getattr(args, "confirm_token", None))
    if getattr(args, "json", False):
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    _print(str(res.get("plain_summary") or res.get("message") or "Done."))
    return 0 if res.get("ok") else 1


def cmd_restore_backup(args: argparse.Namespace) -> int:
    """Preview, apply, or undo a Personal OS backup restore (ADR 0130)."""
    from sios.core.personal_backup import (
        apply_restore_backup,
        list_backups,
        preview_restore_backup,
        undo_restore_backup,
    )

    if getattr(args, "undo", False):
        res = undo_restore_backup()
    elif getattr(args, "bundle_id", None):
        bid = str(args.bundle_id)
        if getattr(args, "confirm_token", None) and not getattr(args, "preview", False):
            res = apply_restore_backup(bid, confirm_token=str(args.confirm_token))
        else:
            res = preview_restore_backup(bid)
    else:
        res = list_backups()

    if getattr(args, "json", False):
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    _print(str(res.get("summary") or res.get("plain_summary") or res.get("message") or "Done."))
    return 0 if res.get("ok") else 1


def cmd_ai_ready(args: argparse.Namespace) -> int:
    """Assess local AI readiness, hardware fit, and Knowledge Continuity (ADR 0129)."""
    from sios.core.local_ai_advisor import assess_local_ai_readiness

    res = assess_local_ai_readiness()
    if getattr(args, "json", False):
        _print(json.dumps(res, indent=2))
        return 0
    _print(str(res.get("plain_summary") or "Local AI readiness checked."))
    _print(f"  Tier: {res.get('hardware_tier')} | Recommended: {res.get('recommended_profile')} | Active: {res.get('active_profile')}")
    _print(f"  Models: {res.get('recommended_model_tier')}")
    _print(f"  Voice : {res.get('recommended_voice_tier')}")
    kc = res.get("knowledge_continuity") or {}
    _print(f"  Knowledge Continuity: {kc.get('guarantee', '')}")
    return 0


def cmd_ai_profile(args: argparse.Namespace) -> int:
    """Preview, apply, or undo a local AI profile switch (ADR 0129)."""
    from sios.core.local_ai_advisor import (
        apply_model_profile,
        assess_local_ai_readiness,
        preview_model_profile,
        undo_model_profile,
    )

    if getattr(args, "undo", False):
        res = undo_model_profile()
    elif getattr(args, "profile", None):
        profile = str(args.profile)
        if getattr(args, "confirm_token", None) and not getattr(args, "preview", False):
            res = apply_model_profile(profile, confirm_token=str(args.confirm_token))
        else:
            res = preview_model_profile(profile)
    else:
        res = assess_local_ai_readiness()

    if getattr(args, "json", False):
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    _print(str(res.get("summary") or res.get("plain_summary") or res.get("error") or "Done."))
    return 0 if res.get("ok") else 1


def cmd_trust_proof(args: argparse.Namespace) -> int:
    """Run verifiable local Trust & Privacy Proof checks (ADR 0128)."""
    from sios.core.trust_center import build_trust_proof, export_trust_receipt_text

    if getattr(args, "receipt", False) and not getattr(args, "json", False):
        _print(export_trust_receipt_text().rstrip())
        return 0
    res = build_trust_proof()
    if getattr(args, "receipt", False):
        res["receipt_text"] = export_trust_receipt_text()
    if getattr(args, "json", False):
        _print(json.dumps(res, indent=2))
        return 0
    _print(str(res.get("plain_summary") or "Trust proof ready."))
    for chk in res.get("checks") or []:
        tag = "PASS" if chk.get("status") == "pass" else "ATTENTION"
        _print(f"  [{tag}] {chk.get('title')}: {chk.get('summary')}")
    return 0


def cmd_lockdown(args: argparse.Namespace) -> int:
    """Preview, apply, or undo reversible Offline Lockdown (ADR 0128)."""
    from sios.core.trust_center import apply_lockdown, preview_lockdown, undo_lockdown

    enable = not bool(getattr(args, "off", False))
    if getattr(args, "undo", False):
        res = undo_lockdown()
    elif getattr(args, "confirm_token", None) and not getattr(args, "preview", False):
        res = apply_lockdown(enable=enable, confirm_token=getattr(args, "confirm_token", None))
    else:
        res = preview_lockdown(enable=enable)
    if getattr(args, "json", False):
        _print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    _print(str(res.get("summary") or res.get("message") or "Done."))
    return 0 if res.get("ok") else 1


def cmd_drivers(args: argparse.Namespace) -> int:
    from sios.hw_autopilot import (
        DriverStagingWatchdog,
        LiveHardwareExecutor,
        ProactiveHardwareAutopilot,
        build_driver_plan,
        collect_deep_snapshot,
        collect_live_snapshot,
        detect_driver_gaps,
        diagnose_hardware,
    )

    if args.action == "diagnose":
        deep = collect_deep_snapshot()
        diag = diagnose_hardware(deep)
        if args.json:
            _print(json.dumps(diag.to_dict(), indent=2))
        elif diag.healthy:
            _print("Hardware looks healthy — no missing drivers or broken subsystems.")
        else:
            for iss in diag.issues:
                _print(f"[{iss.subsystem}/{iss.risk}] {iss.device}: {iss.explain()}")
        return 0
    if args.action == "watchdog":
        wd = DriverStagingWatchdog()
        st = wd.load()
        _print(json.dumps(st.to_dict(), indent=2) if st else "No pending staged driver changes.")
        return 0
    if args.action == "fix":
        ap = ProactiveHardwareAutopilot()
        rep = ap.run_pass(LiveHardwareExecutor(), trigger="on_demand", allow_ask_user=bool(args.yes))
        if args.json:
            _print(json.dumps(rep.to_dict(), indent=2))
        else:
            _print(f"Applied {len(rep.auto_applied)} fix(es); {len(rep.needs_approval)} awaiting approval.")
        return 0

    snap = collect_live_snapshot()
    findings = detect_driver_gaps(snap)
    if args.action == "scan":
        if args.json:
            _print(json.dumps([f.to_dict() for f in findings], indent=2))
        elif not findings:
            _print("All detected hardware drivers and firmware look good.")
        else:
            for f in findings:
                _print(f"[{f.category}] {f.device} -> {', '.join(f.recommended_packages)} ({f.reason})")
        return 0
    plan = build_driver_plan(findings, snap)
    if args.action == "plan":
        if args.json:
            _print(json.dumps(plan.to_dict(), indent=2))
        else:
            if plan.blockers:
                for b in plan.blockers:
                    _print(f"BLOCKED: {b}")
            for s in plan.steps:
                _print(f"- {s.title}")
            if not plan.steps and not plan.blockers:
                _print("Nothing to install; hardware is ready.")
        return 0
    from sios.goals.engine import GoalEngine
    from sios.goals.system import get_goal_system

    eng = GoalEngine(system=get_goal_system())
    res = eng.execute(plan, confirm=lambda _m: bool(args.yes))
    _print(res.summary)
    return 0 if res.ok else 1


def cmd_import_files(args: argparse.Namespace) -> int:
    from pathlib import Path
    from sios.importer import detect_old_os_partitions, estimate_import_size, run_file_import, undo_file_import

    if args.undo:
        _, msg = undo_file_import()
        _print(msg)
        return 0
    if args.scan or not args.source:
        parts = detect_old_os_partitions()
        if not parts:
            _print("No other OS partitions detected.")
            return 0
        for p in parts:
            _print(f"{p.device} ({p.fstype}) — {p.os_label} [{p.note}]")
        return 0
    src = Path(args.source).expanduser()
    dst = Path(args.dest).expanduser() if args.dest else Path.home()
    cats = args.categories.split(",") if args.categories else None
    heads = estimate_import_size(src, dst, cats, include_bookmarks=not args.no_bookmarks)
    _print(heads.human_summary)
    if args.dry_run or not heads.fits_on_disk:
        return 0 if heads.fits_on_disk else 1
    res = run_file_import(src, dst, cats, include_bookmarks=not args.no_bookmarks)
    _print(res.summary)
    return 0 if res.ok else 1


def cmd_watchdog(args: argparse.Namespace) -> int:
    import json

    from sios.core.watchdog import SelfHealingWatchdog

    action = getattr(args, "watchdog_action", None) or "status"
    wd = SelfHealingWatchdog()
    if action == "check":
        result = wd.check_and_heal(heal=bool(getattr(args, "heal", False)))
    else:
        snap = wd.collect_snapshot()
        result = {"snapshot": snap.to_dict(), "actions": [], "recent_events": wd.read_events(limit=10)}

    if getattr(args, "json", False):
        _print(json.dumps(result, indent=2))
        return 0

    snap_d = result["snapshot"]
    mem = snap_d["memory"]
    cpu = snap_d["cpu"]
    _print(f"SiOS Watchdog: {snap_d['overall_status'].upper()}")
    _print(f"  RAM: {mem['available_mb']} MB available / {mem['total_mb']} MB ({mem['pressure']})")
    _print(f"  CPU: load {cpu['load_1m']} / {cpu['cores']} cores ({cpu['pressure']})")
    for d in snap_d["disks"]:
        _print(f"  Disk [{d['mount_label']}]: {d['free_gb']} GB free ({d['free_percent']}%, {d['pressure']})")
    if snap_d.get("recommended_model_tier"):
        _print(f"  Recommended model tier step-down: {snap_d['recommended_model_tier']}")
    for act in result.get("actions", []):
        _print(f"  Heal [{act['event_type']}/{act['status']}]: {act['summary']}")
    return 0


def cmd_demo(_: argparse.Namespace) -> int:
    return run_demo()




def cmd_ui(args: argparse.Namespace) -> int:
    if getattr(args, "htt_press", False):
        from sios.ui.command_overlay import write_summon_signal
        write_summon_signal(mode="htt_press")
        return 0
    if getattr(args, "htt_release", False):
        from sios.ui.command_overlay import write_summon_signal
        write_summon_signal(mode="htt_release")
        return 0
    if getattr(args, "summon", False):
        from sios.ui.command_overlay import write_summon_signal
        write_summon_signal(voice=bool(getattr(args, "voice", False)))
        return 0
    if getattr(args, "prepare_session", False):
        from sios.ui.session import print_session_env_exports
        return print_session_env_exports()
    if getattr(args, "session", False):
        from sios.ui.session import run_live_session
        return run_live_session()
    from sios.ui.app import launch_breath_ui
    return launch_breath_ui(
        demo_screen=getattr(args, "demo_screen", None),
        fullscreen=not getattr(args, "windowed", False),
        state_file=getattr(args, "state_file", None),
        comfort_mode=getattr(args, "comfort", "balanced"),
    )


def cmd_voice(args: argparse.Namespace) -> int:
    from sios.hardware import detect_hardware
    from sios.voice import (
        VoicePrivacyAudit,
        VoiceSynthesizer,
        list_input_devices,
        load_voice_settings,
        pick_best_input_device,
        save_voice_settings,
        select_stt_plan,
        transcribe_wav,
    )

    action = getattr(args, "action", None) or "status"
    cfg = load_voice_settings()

    if action == "status":
        synth = VoiceSynthesizer(cfg)
        hw = detect_hardware()
        stt_plan = select_stt_plan(cfg, hw=hw)
        mic = pick_best_input_device(cfg.preferred_mic)
        privacy = VoicePrivacyAudit(
            in_memory_only=not cfg.store_audio_opt_in,
            store_audio_opt_in=cfg.store_audio_opt_in,
            wake_word_enabled=cfg.wake_word_enabled,
        )
        info = {
            "settings": cfg.to_dict(),
            "chosen_tts_engine": synth.chosen_engine(),
            "stt_plan": stt_plan.to_dict(),
            "microphone": mic.to_dict(),
            "privacy": privacy.to_dict(),
            "preset": cfg.preset().label,
        }
        if getattr(args, "json", False):
            print(json.dumps(info, indent=2))
        else:
            mic_str = mic.device.name if mic.device else "none (text fallback)"
            print(
                f"Voice: {'on' if cfg.enabled else 'off'} | TTS={synth.chosen_engine()} ({cfg.gender}) | "
                f"STT={stt_plan.engine}:{stt_plan.model} ({stt_plan.device}) | "
                f"wake={'on' if cfg.wake_word_enabled else 'off'} | mic={mic_str}"
            )
        return 0

    if action == "devices":
        devs = list_input_devices()
        mic = pick_best_input_device(cfg.preferred_mic, devices=devs)
        info = {"devices": [d.to_dict() for d in devs], "selected": mic.to_dict()}
        if getattr(args, "json", False):
            print(json.dumps(info, indent=2))
        else:
            print(mic.reason)
            for d in devs:
                tag = " [default]" if d.is_default else ""
                mon = " (monitor)" if d.is_monitor else ""
                print(f"  - {d.backend}: {d.name}{tag}{mon}")
        return 0

    if action == "privacy":
        privacy = VoicePrivacyAudit(
            in_memory_only=not cfg.store_audio_opt_in,
            store_audio_opt_in=cfg.store_audio_opt_in,
            wake_word_enabled=cfg.wake_word_enabled,
        )
        if getattr(args, "json", False):
            print(json.dumps(privacy.to_dict(), indent=2))
        else:
            print(privacy.to_dict()["summary"])
            print(f"Wake word: {'opt-in ON (local only)' if cfg.wake_word_enabled else 'OFF (default)'}")
            print(f"Audio storage: {'opt-in ON' if cfg.store_audio_opt_in else 'OFF (in-memory only)'}")
        return 0

    if action == "set":
        if args.gender:
            cfg.gender = args.gender
        if args.speed is not None:
            cfg.speed = args.speed
        if args.on:
            cfg.enabled = True
        if args.off:
            cfg.enabled = False
        if args.engine:
            cfg.engine = args.engine
        if getattr(args, "stt_engine", None):
            cfg.stt_engine = args.stt_engine
        if getattr(args, "stt_language", None):
            cfg.stt_language = args.stt_language
        if getattr(args, "wake_on", False):
            cfg.wake_word_enabled = True
        if getattr(args, "wake_off", False):
            cfg.wake_word_enabled = False
        saved = save_voice_settings(cfg)
        print(
            json.dumps(saved.to_dict(), indent=2)
            if getattr(args, "json", False)
            else f"Saved voice settings: {saved.gender}, enabled={saved.enabled}, stt={saved.stt_engine} ({saved.stt_language}), wake={saved.wake_word_enabled}"
        )
        return 0

    if action == "speak":
        text = " ".join(args.text or []).strip() or "Hey. What do you want to do today?"
        synth = VoiceSynthesizer(cfg)
        if args.out:
            res = synth.synthesize_to_wav(text, args.out)
        else:
            res = synth.speak(text, blocking=True)
        print(json.dumps(res.to_dict(), indent=2) if getattr(args, "json", False) else f"{res.engine}: {res.output_path} ({res.latency_s}s)")
        return 0 if res.ok else 1

    if action == "transcribe":
        res = transcribe_wav(args.wav, settings=cfg)
        print(json.dumps(res.to_dict(), indent=2) if getattr(args, "json", False) else f"[{res.language}] {res.text}")
        return 0 if res.ok else 1

    return 0


def cmd_goal(args: argparse.Namespace) -> int:
    from sios.goals.engine import GoalEngine
    from sios.goals.system import get_goal_system

    sentence = " ".join(args.sentence or []).strip()
    if not sentence:
        print("Usage: sios goal <what you want to do>")
        return 2
    answers: dict[str, str] = {}
    for item in (args.answer or []):
        if "=" in item:
            k, v = item.split("=", 1)
            answers[k.strip()] = v.strip()
    sys_obj = get_goal_system(simulate=not args.real, profile=args.profile)
    engine = GoalEngine(system=sys_obj)
    plan = engine.resolve(sentence, answers=answers)
    if args.plan_only:
        print(json.dumps(plan.to_dict(), indent=2) if args.json else f"Goal: {plan.intent.goal_id} ({len(plan.steps)} step(s))")
        return 0
    if plan.pending_question is not None:
        q = plan.pending_question
        print(json.dumps(plan.to_dict(), indent=2) if args.json else f"{q.question} [{' / '.join(q.options)}]")
        return 0
    confirm_fn = (lambda _p: True) if args.yes else (lambda _p: False)
    res = engine.execute(plan, confirm=confirm_fn, dry_run=args.dry_run)
    if args.json:
        print(json.dumps({"plan": plan.to_dict(), "result": res.to_dict()}, indent=2))
    else:
        print(res.summary)
    return 0 if res.ok else 1


def cmd_helper(args: argparse.Namespace) -> int:
    from sios.helper import load_helper_settings, save_helper_settings

    cfg = load_helper_settings()
    action = getattr(args, "action", None) or "status"
    if action == "on":
        cfg.enabled = True
        save_helper_settings(cfg)
    elif action == "off":
        cfg.enabled = False
        save_helper_settings(cfg)
    if getattr(args, "json", False):
        print(json.dumps(cfg.to_dict(), indent=2))
    else:
        print(f"Need a hand? helper: {'on' if cfg.enabled else 'off'} (muted tasks: {len(cfg.muted_tasks)})")
    return 0



def cmd_brain(args: argparse.Namespace) -> int:
    from sios.brain.manager import (
        brain_status,
        check_post_switch_regression,
        pin_model,
        rollback_model,
        scout_models,
        switch_model,
        tryout_candidate,
        unpin_model,
    )

    action = args.action or "status"
    if action == "status":
        out = brain_status()
    elif action == "scout":
        out = scout_models(scheduled=bool(getattr(args, "scheduled", False)))
    elif action == "tryout":
        if not args.model_id:
            print("Usage: sios brain tryout <model_id>")
            return 2
        out = tryout_candidate(
            args.model_id,
            share_to_ants=bool(getattr(args, "share_ants", False)),
            include_tuning_goals=bool(getattr(args, "tuning", False)),
        )
    elif action == "switch":
        if not args.model_id:
            print("Usage: sios brain switch <model_id>")
            return 2
        out = switch_model(args.model_id, force=bool(getattr(args, "force", False)))
    elif action == "rollback":
        out = rollback_model()
    elif action == "pin":
        out = pin_model(args.model_id or None)
    elif action == "unpin":
        out = unpin_model()
    elif action == "watchdog":
        out = check_post_switch_regression()
    else:
        print(f"Unknown brain action: {action}")
        return 2

    if getattr(args, "json", False):
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if action == "status":
        print(f"Active brain: {out['active_model']} ({out['hardware_class']} / {out['hardware_bucket']})")
        if out.get("pinned_model"):
            print(f"Pinned:       {out['pinned_model']}")
        if out.get("previous_model"):
            print(f"Rollback:     {out['previous_model']} (keep {out['retention_days']}d)")
        print(f"Fallback:     {out['fallback_model']}")
        print(f"Auto-switch:  {out['auto_switch_policy']}")
        if out.get("pending_offer"):
            print(f"Offer:        {out['pending_offer'].get('summary')}")
    elif action == "scout":
        print(f"Brain scout ({out['status']}, network={out['network_used']}, peers={out['peer_scores_used']}):")
        for item in (out.get("ranked") or [])[:6]:
            c = item["candidate"]
            f = item["fit"]
            print(f"  - {c['id']}  [{c['quant']}, {c['license']}]  fit={f['fit_score']}  ({f['gpu_offload']}, ~{f['estimated_tps']} tok/s)")
        for note in out.get("notes") or []:
            print(f"  note: {note}")
    elif action == "tryout":
        if out.get("status") != "ok":
            print(out.get("message", str(out)))
            return 1
        m = out["metrics"]
        d = out["decision"]
        print(f"Tryout {m['model_id']}: quality={m['quality_score']}/100, {m['tokens_per_sec']} tok/s, TTFT={m['ttft_ms']}ms, RAM~{m['peak_ram_mb']}MB")
        print(f"Decision: {d['summary']}")
    else:
        print(out.get("message", json.dumps(out)))
    return 0


def _register_open_any_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_preflight = sub.add_parser(
        "preflight",
        help="Check if your PC or laptop is ready to try, dual-boot, or install SiOS (read-only, zero sudo)",
    )
    p_preflight.add_argument("--json", action="store_true", help="Output structured JSON")
    p_preflight.set_defaults(func=cmd_preflight)
    p_field = sub.add_parser(
        "field-report",
        help="Run the read-only Real-Hardware Field Kit and preview or save a privacy-scrubbed report (mode 0600)",
    )
    p_field.add_argument("--json", action="store_true", help="Output scrubbed report as JSON")
    p_field.add_argument("--save", action="store_true", help="Save scrubbed .md + .json (mode 0600) to USB or ~/Documents")
    p_field.add_argument("--mic-test", action="store_true", help="Include optional 3-second in-memory microphone level check (requires --yes)")
    p_field.add_argument("--yes", action="store_true", help="Explicit Yes confirmation for optional 3-second mic check")
    p_field.add_argument("--output-dir", default="", help="Optional custom output directory for --save")
    p_field.set_defaults(func=cmd_field_report)

    p_open_any = sub.add_parser(
        "open-any",
        help="Plan how to open any file or installer (.exe, .msi, .dmg, .AppImage, .deb, archives, docs, media) — native Linux first",
    )
    p_open_any.add_argument("target", nargs="?", default="", help="Filename or path to inspect and plan")
    p_open_any.add_argument("--supported", action="store_true", help="List supported formats and local runtimes")
    p_open_any.add_argument("--json", action="store_true", help="Output structured JSON")
    p_open_any.set_defaults(func=cmd_open_any)


def _register_concierge_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_want = sub.add_parser("want", help="Goal-to-Ready App & Game Concierge (ask for any app, game, or task)")
    p_want.add_argument("want_args", nargs="*", help="<request...> | list | dismiss <id>")
    p_want.add_argument("--json", action="store_true", help="Output JSON")
    p_want.set_defaults(func=cmd_want)


def _register_core_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:

    p_hw = sub.add_parser("hardware", help="Show hardware and the adaptive profile")
    p_hw.add_argument("--json", action="store_true")
    p_hw.set_defaults(func=cmd_hardware)

    p_fb = sub.add_parser("first-boot", help="Analyze hardware and run first-boot onboarding")
    p_fb.add_argument("--force", action="store_true")
    p_fb.add_argument("--fetch-model", action="store_true", help="Also download the best pinned AI model if online")
    p_fb.add_argument("--offline", action="store_true")
    p_fb.add_argument("--wizard", action="store_true", help="Run interactive first-boot onboarding (language, voice, mode, Ants, optional import)")
    p_fb.add_argument("--defaults", action="store_true", help="Complete first-boot onboarding non-interactively with safe defaults")
    p_fb.add_argument("--scan-only", action="store_true", help="Run the friendly hardware scan only")
    p_fb.add_argument("--answers-json", help="JSON object of onboarding answers (language, voice, mode, ants, import)")
    p_fb.add_argument("--receipt", help="Path to install-receipt.json (default: /etc/sios/install-receipt.json)")
    p_fb.add_argument("--json", action="store_true", help="Print machine-readable JSON output")
    p_fb.set_defaults(func=cmd_first_boot)
    p_redo = sub.add_parser("redo-setup", help="Run first-run setup again")
    p_redo.set_defaults(func=cmd_redo_setup)

    p_web = sub.add_parser("web", help="Launch the Breath Evolved web shell")
    p_web.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_web.add_argument("--port", type=int, default=7860, help="Bind port (default: 7860)")
    p_web.add_argument("--no-browser", action="store_true", help="Do not open a browser automatically")
    p_web.set_defaults(func=cmd_web)

    p_chat = sub.add_parser("chat", help="Talk to SiOS")
    p_chat.add_argument("--mock", action="store_true", help="Use the no-model fallback")
    p_chat.add_argument("--yes", action="store_true", help="Auto-confirm risky actions")
    p_chat.add_argument("--once", action="append", help="Send one message and exit (repeatable)")
    p_chat.add_argument("--voice", action="store_true", help="Voice is planned; chat is used")
    p_chat.add_argument("--verbose", action="store_true", help="Show which model and tools are used")
    p_chat.set_defaults(func=cmd_chat)

    p_mode = sub.add_parser("mode", help="Show or switch Talk / Hybrid / Manual (or local/connected) mode")
    p_mode.add_argument(
        "value",
        nargs="?",
        choices=["status", "talk", "hybrid", "manual", "assist", "local", "connected"],
    )
    p_mode.add_argument("--json", action="store_true", help="Output JSON")
    p_mode.set_defaults(func=cmd_mode)

    p_iface = sub.add_parser("interface", help="Show or switch Talk / Hybrid / Manual interface mode")
    p_iface.add_argument("value", nargs="?", choices=["talk", "hybrid", "manual"])
    p_iface.add_argument("--json", action="store_true", help="Output JSON")
    p_iface.set_defaults(func=cmd_interface)

    p_plan = sub.add_parser("plan", help="Preview, execute, or undo a plain-English multi-step task plan")
    p_plan.add_argument("request", nargs="*", help="Plain-English task request")
    p_plan.add_argument("--execute", action="store_true", help="Execute the previewed plan")
    p_plan.add_argument("--dry-run", action="store_true", help="Preview only without executing")
    p_plan.add_argument("--undo", nargs="?", const="__LATEST__", default=None, metavar="PLAN_ID", help="Undo a recent plan (or latest)")
    p_plan.add_argument("--json", action="store_true", help="Output JSON")
    p_plan.set_defaults(func=cmd_plan)

    p_run_check = sub.add_parser("run-check", help="Check how SiOS can run any app, game, or file on this PC")
    p_run_check.add_argument("target", nargs="+", help="App name, game title, extension, or file path")
    p_run_check.add_argument("--json", action="store_true", help="Output JSON")
    p_run_check.set_defaults(func=cmd_run_check)

    p_tune = sub.add_parser("tune", help="Show or switch PC performance tuning (eco / balanced / full)")
    p_tune.add_argument("profile", nargs="?", choices=["eco", "balanced", "full"])
    p_tune.add_argument("--json", action="store_true", help="Output JSON")
    p_tune.set_defaults(func=cmd_tune)

    p_shortcut = sub.add_parser("shortcut", help="Manage plain-English personal shortcuts and view adaptation digest")
    p_shortcut.add_argument("shortcut_action", choices=["list", "save", "run", "delete", "digest"])
    p_shortcut.add_argument("args", nargs="*", help="Shortcut sentence, name, or id")
    p_shortcut.add_argument("--yes", action="store_true", help="Confirm deleting a shortcut")
    p_shortcut.add_argument("--json", action="store_true", help="Output JSON")
    p_shortcut.set_defaults(func=cmd_shortcut)

    p_cleanup = sub.add_parser("cleanup", help="Scan disk space, move safe items to reversible trash, or undo cleanup")
    p_cleanup.add_argument("cleanup_action", choices=["scan", "clean", "undo"])
    p_cleanup.add_argument("items", nargs="*", help="Item id(s) to clean or batch id to undo")
    p_cleanup.add_argument("--large-threshold", type=int, default=None, help="Large file threshold in bytes")
    p_cleanup.add_argument("--yes", action="store_true", help="Confirm clean or undo")
    p_cleanup.add_argument("--json", action="store_true", help="Output JSON")
    p_cleanup.set_defaults(func=cmd_cleanup)

    p_fix = sub.add_parser("fix", help="Plain-English Fix-It troubleshooter for everyday PC issues")
    p_fix.add_argument("query", nargs="*", help="Describe what is wrong in plain English")
    p_fix.add_argument("--scan", action="store_true", help="Run a quick overall health scan")
    p_fix.add_argument("--category", choices=["network", "audio", "performance", "storage", "app_compat", "general"], default=None)
    p_fix.add_argument("--json", action="store_true", help="Output JSON")
    p_fix.set_defaults(func=cmd_fix)

    p_quickset = sub.add_parser("quickset", help="Change everyday comfort settings in plain English or undo the last change")
    p_quickset.add_argument("request", nargs="*", help="Plain-English request, e.g. 'make text bigger', 'quiet mode on'")
    p_quickset.add_argument("--undo", action="store_true", help="Undo the last setting change")
    p_quickset.add_argument("--reset-display", action="store_true", help="Reset display comfort settings to defaults")
    p_quickset.add_argument("--json", action="store_true", help="Output JSON")
    p_quickset.set_defaults(func=cmd_quickset)

    p_explain = sub.add_parser("explain", help="Plain-English summary of what your PC is doing right now")
    p_explain.add_argument("--json", action="store_true", help="Output JSON")
    p_explain.set_defaults(func=cmd_explain)

    p_find = sub.add_parser("find", help="Find everyday files in plain English inside safe user folders")
    p_find.add_argument("query", nargs="+", help="Plain-English query, e.g. 'find the pdf I downloaded this week'")
    p_find.add_argument("--limit", type=int, default=10, help="Maximum matches to return (1-50)")
    p_find.add_argument("--json", action="store_true", help="Output JSON")
    p_find.set_defaults(func=cmd_find)

    p_org = sub.add_parser("organize", help="Tidy a safe user folder with dry-run preview and one-click Undo")
    p_org.add_argument("folder", nargs="?", help="Safe folder name (Downloads, Desktop, Documents, Pictures, Music, Videos)")
    p_org.add_argument("--apply", action="store_true", help="Confirm and apply the planned folder tidy")
    p_org.add_argument("--undo", action="store_true", help="Undo the most recent folder tidy")
    p_org.add_argument("--json", action="store_true", help="Output JSON")
    p_org.set_defaults(func=cmd_organize)

    p_ready = sub.add_parser("ready", help="Pre-flight readiness check for an app, game, or file")
    p_ready.add_argument("target", nargs="+", help="App, game, or file target, e.g. firefox, blender, mygame.exe")
    p_ready.add_argument("--json", action="store_true", help="Output JSON")
    p_ready.set_defaults(func=cmd_ready)

    p_habit = sub.add_parser("habit", help="Manage safe plain-English personal habits")
    p_habit.add_argument("habit_action", nargs="?", default="list", help="list | create | run | toggle | delete")
    p_habit.add_argument("habit_args", nargs="*", help="Habit text or habit id")
    p_habit.add_argument("--on", action="store_true", help="Enable habit when toggling")
    p_habit.add_argument("--off", action="store_true", help="Pause habit when toggling")
    p_habit.add_argument("--confirm", action="store_true", help="Confirm deleting a habit")
    p_habit.add_argument("--json", action="store_true", help="Output JSON")
    p_habit.set_defaults(func=cmd_habit)

    p_catch = sub.add_parser("catchup", help="Offline catch-up queue and welcome-back briefing")
    p_catch.add_argument("--json", action="store_true", help="Output JSON")
    p_catch.set_defaults(func=cmd_catchup, catchup_action="status", catchup_args=[], kind=None, target="", hint="")
    catch_sub = p_catch.add_subparsers(dest="catchup_action")
    for _cact in ("status", "plan", "add", "run", "clear"):
        _cp = catch_sub.add_parser(_cact, help=f"Offline catch-up '{_cact}' action")
        _cp.add_argument("catchup_args", nargs="*", help="Item text for 'add'")
        _cp.add_argument("--kind", default=None, help="Deferred item kind (app_install|model_refresh|improvement_check|hive_sync|custom)")
        _cp.add_argument("--target", default="", help="Optional safe target path or package")
        _cp.add_argument("--hint", default="", help="Optional plain-English action hint")
        _cp.add_argument("--json", action="store_true", help="Output JSON")
        _cp.set_defaults(func=cmd_catchup)

    p_rh = sub.add_parser("rewind-hub", help="Unified Rewind Anything timeline & one-click undo hub")
    p_rh.add_argument("rewind_action", nargs="?", default="list", choices=("list", "undo"), help="list | undo")
    p_rh.add_argument("--latest", action="store_true", help="Target the most recent reversible action")
    p_rh.add_argument("--source", default=None, help="Filter/target source (human_settings, smart_resume, folder_organizer, storage_cleaner, old_os_import, task_planner)")
    p_rh.add_argument("--entry-id", dest="entry_id", default=None, help="Specific timeline entry_id to undo")
    p_rh.add_argument("--confirm", action="store_true", help="Confirm and execute the undo")
    p_rh.add_argument("--limit", type=int, default=25, help="Max timeline entries to list")
    p_rh.add_argument("--json", action="store_true", help="Output JSON")
    p_rh.set_defaults(func=cmd_rewind_hub)

    p_wel = sub.add_parser("welcome", help="15-second 'Meet SiOS' guided welcome & quick setup")
    p_wel.add_argument("welcome_action", nargs="?", default="status", choices=("status", "apply", "skip"), help="status | apply | skip")
    p_wel.add_argument("--mode", default="talk", choices=("talk", "hybrid", "manual"), help="Interface style")
    p_wel.add_argument("--power", default="balanced", choices=("eco", "balanced", "full"), help="Hardware feel")
    p_wel.add_argument("--comfort", default="normal", choices=("normal", "easy_read"), help="Comfort preset")
    p_wel.add_argument("--allow-network", action="store_true", help="Opt out of strict local_only default")
    p_wel.add_argument("--json", action="store_true", help="Output JSON")
    p_wel.set_defaults(func=cmd_welcome)

    p_pr = sub.add_parser("privacy-receipt", help="Generate, verify, or export a verifiable Privacy Proof Receipt")
    p_pr.add_argument("--verify", action="store_true", help="Build and SHA-256 verify the local Weekly Privacy Receipt")
    p_pr.add_argument("--days", type=int, default=7, help="Receipt period in days (default: 7)")
    p_pr.add_argument("--export", action="store_true", help="Export receipt text file to ~/Documents/")
    p_pr.add_argument("--json", action="store_true", help="Output JSON")
    p_pr.set_defaults(func=cmd_privacy_receipt)

    p_imp = sub.add_parser("import-old-os", help="Optional read-only preview, copy, or undo of old-OS user folders")
    p_imp.add_argument("source_root", nargs="?", default="", help="Path to old-OS user folder (or batch_id with --undo)")
    p_imp.add_argument("--categories", default=None, help="Comma-separated folders: Documents,Downloads,Pictures,Music,Videos,Desktop")
    p_imp.add_argument("--apply", action="store_true", help="Copy previewed files into Imported-From-Old-OS/")
    p_imp.add_argument("--undo", action="store_true", help="Undo the most recent (or specified) import batch")
    p_imp.add_argument("--json", action="store_true", help="Output JSON")
    p_imp.set_defaults(func=cmd_import_old_os)

    p_remote = sub.add_parser("remote", help="Show or set the mother repository URL")
    p_remote.add_argument("url", nargs="?")
    p_remote.set_defaults(func=cmd_remote)

    p_contrib = sub.add_parser("contribute", help="Control contributing improvements back")
    p_contrib.add_argument("--allow", action="store_true")
    p_contrib.add_argument("--deny", action="store_true")
    p_contrib.set_defaults(func=cmd_contribute)

    p_up = sub.add_parser("update", help="Look for mother-repo improvements (connected mode)")
    p_up.set_defaults(func=cmd_update)

    p_imp = sub.add_parser("improve", help="Run one safe self-improvement cycle")
    p_imp.add_argument("--allow-reject", action="store_true")
    p_imp.add_argument("--now", action="store_true", help="Run now, without waiting for a comfortable moment")
    p_imp.add_argument("--loop", action="store_true", help="Run the real observe->propose->sandbox->measure->apply loop")
    p_imp.add_argument("--journal", action="store_true", help="Show human-readable self-improvement journal")
    p_imp.add_argument("--undo", action="store_true", help="Undo the last applied self-improvement")
    p_imp.add_argument("--pause", action="store_true", help="Pause automatic self-improvements")
    p_imp.add_argument("--resume", action="store_true", help="Resume automatic self-improvements")
    p_imp.add_argument("--ask-first", choices=["on", "off"], default=None, help="Require user approval before applying")
    p_imp.add_argument("--status", action="store_true", help="Show self-improvement settings")
    p_imp.set_defaults(func=cmd_improve)

    p_rb = sub.add_parser("rollback", help="Restore the last snapshot")
    p_rb.set_defaults(func=cmd_rollback)

    p_rec = sub.add_parser("recover", help="Minimal recovery: rollback and confirm chat still loads")
    p_rec.set_defaults(func=cmd_recover)

    p_log = sub.add_parser("log", help="Show the improvement log")
    p_log.add_argument("--limit", type=int, default=20)
    p_log.set_defaults(func=cmd_log)

    p_ins = sub.add_parser("installer", aliases=["install"], help="Install SiOS alongside or replace (dry-run by default)")
    p_ins.add_argument("--choice", help="alongside (dual-boot) or replace")
    p_ins.add_argument("--interactive", action="store_true", help="Ask the one install question interactively")
    p_ins.add_argument("--target-disk", help="Target block device (e.g. /dev/sda or /dev/loop0)")
    p_ins.add_argument("--rootfs", help="Path to SiOS rootfs directory or filesystem.squashfs")
    p_ins.add_argument("--size-gb", type=float, help="Optional SiOS partition size in GiB (slider)")
    p_ins.add_argument("--min-sios-gb", type=float, help="Minimum SiOS size in GiB (default 40)")
    p_ins.add_argument("--min-old-free-gb", type=float, help="Minimum free space kept for old OS in GiB (default 10)")
    p_ins.add_argument("--extra-cmdline", default="quiet", help="Extra kernel cmdline parameters")
    p_ins.add_argument("--confirm-replace", action="store_true", help="Confirm erasing disk in replace mode")
    p_ins.add_argument("--confirm-bitlocker-key", action="store_true", help="Confirm you have your BitLocker recovery key")
    p_ins.add_argument("--real", action="store_true", help="Actually partition and install")
    p_ins.add_argument("--json", action="store_true")
    p_ins.add_argument(
        "--i-understand-this-will-modify-disks",
        dest="understand",
        action="store_true",
    )
    p_ins.set_defaults(func=cmd_installer)

    p_st = sub.add_parser("status", help="Show a short status summary")
    p_st.set_defaults(func=cmd_status)

    p_undo = sub.add_parser("undo", help="Preview or undo the last file or OS change SiOS made")
    p_undo.add_argument("--goal", help="Roll back every step of a goal by run id or target name")
    p_undo.add_argument("--preview", action="store_true", help="Preview the most recent reversible change in plain English")
    p_undo.add_argument("--apply", action="store_true", help="Apply the undo using the --confirm token")
    p_undo.add_argument("--confirm", default="", help="Single-use confirmation token from sios undo preview")
    p_undo.add_argument("--json", action="store_true", help="Output structured JSON")
    p_undo.set_defaults(func=cmd_undo)

    p_changes = sub.add_parser("changes", help="List recent changes SiOS made")
    p_changes.add_argument("--limit", type=int, default=10)
    p_changes.set_defaults(func=cmd_changes)

    p_mem = sub.add_parser("memory", help="Show, search, or transfer local adaptive memory and habits")
    p_mem.add_argument("action", nargs="?", choices=["status", "search", "habits", "export", "import"])
    p_mem.add_argument("target", nargs="?", help="Search query or bundle file path")
    p_mem.add_argument("--remember")
    p_mem.add_argument("--forget")
    p_mem.add_argument("--model", default="", help="Optional source/target model id for knowledge transfer")
    p_mem.add_argument("--json", action="store_true")
    p_mem.set_defaults(func=cmd_memory)


def _register_everyday_tools_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_foc = sub.add_parser("focus", help="Focus & Distraction Shield (status, start, stop)")
    p_foc.add_argument("action", nargs="?", default="status", choices=["status", "start", "stop"])
    p_foc.add_argument("--minutes", type=int, default=25, help="Focus duration in minutes (5-240)")
    p_foc.add_argument("--label", default="Deep Focus", help="Session label")
    p_foc.add_argument("--preset", default="quiet", choices=["quiet", "deep", "reading"])
    p_foc.add_argument("--reason", default="user_ended", help="Stop reason")
    p_foc.add_argument("--json", action="store_true")
    p_foc.set_defaults(func=cmd_focus)

    p_conv = sub.add_parser("convert", help="Instant Everyday File Converter (formats, preview, run, undo)")
    p_conv.add_argument("action", nargs="?", default="formats", choices=["formats", "preview", "run", "undo"])
    p_conv.add_argument("--source", default="", help="Source file path inside standard user folders")
    p_conv.add_argument("--to", default="", help="Target format (txt, html, md, json, csv, png, jpg, webp, bmp)")
    p_conv.add_argument("--output-dir", default=None, help="Optional allowlisted output folder")
    p_conv.add_argument("--token", default="", help="Single-use confirm_token from preview")
    p_conv.add_argument("--undo-id", default="", help="Undo ID from a previous conversion")
    p_conv.add_argument("--json", action="store_true")
    p_conv.set_defaults(func=cmd_convert)

    p_clip = sub.add_parser("clip", help="Privacy-First Clipboard Helper (list, add, clean, pause)")
    p_clip.add_argument("action", nargs="?", default="list", choices=["list", "add", "clean", "pause"])
    p_clip.add_argument("--text", default="", help="Text to add or clean")
    p_clip.add_argument("--query", "-q", default="", help="Search filter for list")
    p_clip.add_argument("--pinned", action="store_true", help="Show pinned clips only")
    p_clip.add_argument("--clean", action="store_true", help="Strip tracking URL params & extra spaces when adding")
    p_clip.add_argument("--state", default="on", choices=["on", "off", "resume"], help="Pause state (on/off/resume)")
    p_clip.add_argument("--json", action="store_true")
    p_clip.set_defaults(func=cmd_clip)

    p_rdoc = sub.add_parser("read-doc", help="Offline Everyday Document & PDF Reader")
    p_rdoc.add_argument("path", help="Document path inside standard user folders")
    p_rdoc.add_argument("--preview-chars", type=int, default=1200)
    p_rdoc.add_argument("--max-chars", type=int, default=50000)
    p_rdoc.add_argument("--json", action="store_true")
    p_rdoc.set_defaults(func=cmd_read_doc)

    p_note = sub.add_parser("note", help="Everyday Notes & Reminders (list, add, done, delete, undo)")
    p_note.add_argument("action", nargs="?", default="list", choices=["list", "add", "done", "pin", "delete", "undo"])
    p_note.add_argument("--text", default="", help="Note text for add")
    p_note.add_argument("--tag", default="", help="Optional tag for add or list filter")
    p_note.add_argument("--due", default="", help="Optional reminder due label")
    p_note.add_argument("--pinned", action="store_true", help="Pin note on add")
    p_note.add_argument("--query", "-q", default="", help="Search filter for list")
    p_note.add_argument("--include-done", action="store_true", help="Include completed notes in list")
    p_note.add_argument("--id", dest="note_id", default="", help="Note id for done/pin/delete/undo")
    p_note.add_argument("--json", action="store_true")
    p_note.set_defaults(func=cmd_note)

    p_dupes = sub.add_parser("dupes", help="Smart Duplicate File Finder with Reversible Cleanup (scan, preview, trash, undo)")
    p_dupes.add_argument("action", nargs="?", default="scan", choices=["scan", "preview", "trash", "undo"])
    p_dupes.add_argument("--folder", default="", help="Allowlisted folder to scan")
    p_dupes.add_argument("--max-files", type=int, default=2000, help="Maximum files to scan (up to 2000)")
    p_dupes.add_argument("--path", dest="paths", action="append", default=[], help="Duplicate file path for preview (repeatable)")
    p_dupes.add_argument("--token", default="", help="Single-use confirm_token for trash")
    p_dupes.add_argument("--batch-id", default="", help="Batch id for undo (optional, defaults to latest)")
    p_dupes.add_argument("--json", action="store_true")
    p_dupes.set_defaults(func=cmd_dupes)

    p_arc = sub.add_parser("archive", help="Safe Archive & Zip Helper (inspect, extract, zip, undo)")
    p_arc.add_argument("action", nargs="?", default="inspect", choices=["inspect", "extract", "zip", "undo"])
    p_arc.add_argument("path", nargs="?", default="", help="Archive path or source path")
    p_arc.add_argument("--source", dest="sources", action="append", default=[], help="Additional source path for zip")
    p_arc.add_argument("--name", default="", help="Optional output zip filename")
    p_arc.add_argument("--output-dir", default="", help="Optional allowlisted output folder")
    p_arc.add_argument("--token", default="", help="Single-use confirm_token from preview")
    p_arc.add_argument("--yes", action="store_true", help="Confirm and run immediately after preview")
    p_arc.add_argument("--undo-id", default="", help="Specific undo_id for undo")
    p_arc.add_argument("--json", action="store_true")
    p_arc.set_defaults(func=cmd_archive)

    p_calc = sub.add_parser("calc", help="Offline Everyday Math, Unit & Timezone Calculator")
    p_calc.add_argument("query", nargs="*", help="Calculation, unit conversion, or city timezone query")
    p_calc.add_argument("--history", action="store_true", help="Show recent local calculations")
    p_calc.add_argument("--json", action="store_true")
    p_calc.set_defaults(func=cmd_calc)

    p_rn = sub.add_parser("rename", help="Plain-English Safe Batch File Renamer (preview, run, undo, history)")
    p_rn.add_argument("action", nargs="?", default="history", choices=["preview", "run", "undo", "history"])
    p_rn.add_argument("--folder", default="", help="Allowlisted folder path")
    p_rn.add_argument("--rule", default="clean_names", choices=["clean_names", "find_replace", "prefix", "suffix", "number_sequence"])
    p_rn.add_argument("--find", default="", help="Literal text to find (find_replace)")
    p_rn.add_argument("--replace", default="", help="Replacement text (find_replace)")
    p_rn.add_argument("--case-sensitive", action="store_true")
    p_rn.add_argument("--prefix", default="", help="Prefix to add")
    p_rn.add_argument("--suffix", default="", help="Suffix to add before extension")
    p_rn.add_argument("--base", default="", help="Base name for number_sequence")
    p_rn.add_argument("--start", type=int, default=1)
    p_rn.add_argument("--pad", type=int, default=2)
    p_rn.add_argument("--max-files", type=int, default=200)
    p_rn.add_argument("--token", default="", help="Single-use confirm_token from preview")
    p_rn.add_argument("--yes", action="store_true", help="Confirm and apply immediately after preview")
    p_rn.add_argument("--batch-id", default="", help="Specific batch_id for undo")
    p_rn.add_argument("--json", action="store_true")
    p_rn.set_defaults(func=cmd_rename)

    p_img = sub.add_parser("image", help="Everyday Photo & Image Quick-Fixer (inspect, preview, run, undo)")
    p_img.add_argument("action", nargs="?", default="inspect", choices=["inspect", "preview", "run", "undo"])
    p_img.add_argument("file", nargs="?", default="", help="Allowlisted image path")
    p_img.add_argument("--path", default="", help="Allowlisted image path")
    p_img.add_argument("--op", default="resize", choices=["resize", "rotate", "compress"])
    p_img.add_argument("--max-width", type=int, default=None)
    p_img.add_argument("--max-height", type=int, default=None)
    p_img.add_argument("--degrees", type=int, default=90, choices=[90, 180, 270])
    p_img.add_argument("--quality", type=int, default=82)
    p_img.add_argument("--output-dir", default="", help="Optional allowlisted output folder")
    p_img.add_argument("--token", default="", help="Single-use confirm_token from preview")
    p_img.add_argument("--yes", action="store_true", help="Confirm and run immediately after preview")
    p_img.add_argument("--undo-id", default="", help="Specific undo_id for undo")
    p_img.add_argument("--json", action="store_true")
    p_img.set_defaults(func=cmd_image)


def _register_smart_home_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_today = sub.add_parser("today", help="Show the adaptive 'What Do You Want to Do Today?' local hub")
    p_today.add_argument("--json", action="store_true")
    p_today.set_defaults(func=cmd_today)

    p_assist = sub.add_parser("assist", help="Hybrid/Manual-mode 'Is this what you wanted to do?' preview helper")
    p_assist.add_argument("hint", nargs="+", help="Plain-English description of what you are trying to do")
    p_assist.add_argument("--mode", default="hybrid", choices=["hybrid", "manual", "talk"])
    p_assist.add_argument("--json", action="store_true")
    p_assist.set_defaults(func=cmd_assist)

    p_find = sub.add_parser("find-action", help="Search all SiOS capabilities, apps, moments, quick actions, and notes")
    p_find.add_argument("query", nargs="*", help="Plain-English search query (optional)")
    p_find.add_argument("--limit", type=int, default=12, help="Max results to return")
    p_find.add_argument("--json", action="store_true")
    p_find.set_defaults(func=cmd_find_action)


def _register_continuity_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_cont = sub.add_parser("continuity", help="Pick Up Where I Left Off: status, list, or capture work moments")
    p_cont.add_argument("action", nargs="?", default="status", choices=["status", "list", "capture"])
    p_cont.add_argument("--label", default="", help="Plain-English label when capturing a moment")
    p_cont.add_argument("--note", default="", help="Optional short note when capturing a moment")
    p_cont.add_argument("--mode", default=None, help="Optional mode override (talk/hybrid/manual)")
    p_cont.add_argument("--workspace", default=None, help="Optional safe workspace label or home folder")
    p_cont.add_argument("--limit", type=int, default=10, help="Max moments to list")
    p_cont.add_argument("--json", action="store_true")
    p_cont.set_defaults(func=cmd_continuity)


def _register_app_concierge_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_ready = sub.add_parser("apps-ready", help="List installed desktop apps and ready local runtimes")
    p_ready.add_argument("--json", action="store_true")
    p_ready.set_defaults(func=cmd_apps_ready)

    p_plan = sub.add_parser("app-plan", help="Plan how to run or install any app or game safely")
    p_plan.add_argument("query", nargs="*", help="App, game, or installer query (e.g. 'VLC', 'play Cyberpunk')")
    p_plan.add_argument("--json", action="store_true")
    p_plan.set_defaults(func=cmd_app_plan)


def _register_orchestrator_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_chain = sub.add_parser("chain", help="Run a natural-language multi-step SiOS request safely offline")
    p_chain.add_argument("request", nargs="*", help="Compound natural-language request")
    p_chain.add_argument("--capabilities", action="store_true", help="List available orchestrator capabilities")
    p_chain.add_argument("--plan-only", action="store_true", help="Plan steps without executing read-only checks")
    p_chain.add_argument("--json", action="store_true")
    p_chain.set_defaults(func=cmd_chain)


def _register_power_pdf_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_pwr = sub.add_parser("power-check", help="Plain-English Battery, Thermal & Startup Speed Advisor")
    p_pwr.add_argument("--json", action="store_true")
    p_pwr.set_defaults(func=cmd_power_check)

    p_pdf = sub.add_parser("pdf", help="Offline Everyday PDF Combiner & Splitter (inspect, merge, split, undo)")
    p_pdf.add_argument("action", nargs="?", default="inspect", choices=["inspect", "merge", "split", "undo"])
    p_pdf.add_argument("files", nargs="*", help="Allowlisted PDF file path(s)")
    p_pdf.add_argument("--path", default="", help="Allowlisted PDF file path")
    p_pdf.add_argument("--pages", default="", help="Page range for split, e.g. '1-3' or '1,3,5-6'")
    p_pdf.add_argument("--output-name", default="", help="Optional output PDF filename")
    p_pdf.add_argument("--output-dir", default="", help="Optional allowlisted output folder")
    p_pdf.add_argument("--token", default="", help="Single-use confirm_token from preview")
    p_pdf.add_argument("--yes", action="store_true", help="Confirm and execute immediately after preview")
    p_pdf.add_argument("--undo-id", default="", help="Specific undo_id for undo")
    p_pdf.add_argument("--json", action="store_true")
    p_pdf.set_defaults(func=cmd_pdf)


def _register_runtime_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_hist = sub.add_parser("history", help="Show past tasks")
    p_hist.add_argument("--limit", type=int, default=20)
    p_hist.set_defaults(func=cmd_history)

    p_model = sub.add_parser("model", help="Show or fetch the language model SiOS picked for this machine")
    p_model.add_argument("action", nargs="?", choices=["status", "fetch", "fetch-voice"])
    p_model.add_argument("--dry-run", action="store_true")
    p_model.add_argument("--offline", action="store_true")
    p_model.add_argument("--tier", help="Override hardware tier (nano, lite, standard, performance)")
    p_model.add_argument("--json", action="store_true")
    p_model.set_defaults(func=cmd_model)

    p_brain = sub.add_parser("brain", help="Model Scout: inspect, scout, tryout, switch, rollback, or pin the local AI brain")
    p_brain.add_argument("action", nargs="?", choices=["status", "scout", "tryout", "switch", "rollback", "pin", "unpin", "watchdog"], default="status")
    p_brain.add_argument("model_id", nargs="?", default="")
    p_brain.add_argument("--force", action="store_true")
    p_brain.add_argument("--scheduled", action="store_true")
    p_brain.add_argument("--share-ants", action="store_true")
    p_brain.add_argument("--tuning", action="store_true", help="Include stratified held-out tuning goals in tryout")
    p_brain.add_argument("--json", action="store_true")
    p_brain.set_defaults(func=cmd_brain)

    p_snap = sub.add_parser("snapshot", help="Manage Btrfs system snapshots (@, @snapshots)")
    p_snap.add_argument("action", choices=["list", "create", "rollback"])
    p_snap.add_argument("--top", default="/.snapshots_top", help="Mountpoint of Btrfs top-level (subvolid=5)")
    p_snap.add_argument("--label", default="manual")
    p_snap.add_argument("--reason", default="")
    p_snap.add_argument("--name", help="Snapshot name for rollback")
    p_snap.add_argument("--json", action="store_true")
    p_snap.set_defaults(func=cmd_snapshot)

    p_bench = sub.add_parser("bench", help="Run the scoreboard of everyday tasks and print a score")
    p_bench.add_argument("--mock", action="store_true", help="Use the no-model planner (default)")
    p_bench.add_argument("--backend", choices=["mock", "ollama", "openai", "auto"], help="Backend to score")
    p_bench.add_argument("--only", help="Comma-separated case ids")
    p_bench.add_argument("--verbose", action="store_true", help="Show SiOS replies")
    p_bench.add_argument("--json", action="store_true")
    p_bench.add_argument("--add", metavar="REQUEST", help="Add a real user request as a bench case")
    p_bench.add_argument("--expect-tool", help="With --add: comma-separated tools that should be used")
    p_bench.add_argument("--expect-reply", help="With --add: text the reply should contain (| for alternatives)")
    p_bench.add_argument("--add-failed", action="store_true", help="Add failed tasks from history as bench cases")
    p_bench.add_argument("--smoothness", action="store_true", help="Also measure responsiveness: first token, tokens/s, user lag, scheduler off vs on")
    p_bench.add_argument("--stress-user", choices=["active", "idle"], default="active", help="With --smoothness: simulate a user who is typing or idle")
    p_bench.add_argument("--background", action="store_true", help="Run as background work: wait for a comfortable moment and keep low priority")
    p_bench.add_argument("--heldout", action="store_true", help="Run the frozen 120-goal held-out benchmark (tuning/sealed/all)")
    p_bench.add_argument("--split", choices=["tuning", "sealed", "all"], default="tuning", help="With --heldout: which frozen split to run")
    p_bench.add_argument("--llm", choices=["sim", "real"], default="sim", help="With --heldout: simulated (fast/CI) or real local Ollama LLM")
    p_bench.add_argument("--model", default=None, help="With --heldout --llm real: override Ollama model name")
    p_bench.add_argument("--save", default=None, help="With --heldout: tag for saving JSON report under tests/bench/results/")
    p_bench.add_argument("--brief", action="store_true", help="With --heldout: hide per-case failure list")
    p_bench.set_defaults(func=cmd_bench)

    add_hive_parser(sub)
    add_updates_parsers(sub)
    add_games_parser(sub)
    add_files_parser(sub)
    add_workspace_parsers(sub)

    p_open = sub.add_parser("open", help="Open a file, run a program, or get an app: SiOS finds the best way")
    p_open.add_argument("target", nargs="*", help="File path, app name, or request")
    p_open.add_argument("--yes", action="store_true", help="Answer yes to the one safety question for downloaded programs")
    p_open.add_argument("--explain", action="store_true", help="Show which ways were tried")
    p_open.add_argument("--double-click", action="store_true", help="Use the Stage 7 double-click format handler")
    p_open.add_argument("--manual", action="store_true", help="Bypass native-equivalent redirect and show manual override hints")
    p_open.add_argument("--install-xdg", action="store_true", help="Install XDG .desktop and mimeapps.list double-click associations")
    p_open.set_defaults(func=cmd_open)

    p_drv = sub.add_parser("drivers", help="Hardware autopilot: scan, plan, or apply missing drivers & firmware")
    p_drv.add_argument("action", choices=["scan", "plan", "apply", "diagnose", "fix", "watchdog"], nargs="?", default="scan")
    p_drv.add_argument("--json", action="store_true")
    p_drv.add_argument("--yes", action="store_true")
    p_drv.set_defaults(func=cmd_drivers)

    p_imp = sub.add_parser("import-files", help="Optional read-only file & bookmark import from an old OS")
    p_imp.add_argument("--scan", action="store_true", help="List detected old-OS partitions")
    p_imp.add_argument("--source", help="Mounted old-OS user home directory")
    p_imp.add_argument("--dest", help="Destination SiOS home directory (default: current home)")
    p_imp.add_argument("--categories", help="Comma-separated folders (Documents,Pictures,Music,Videos,Desktop)")
    p_imp.add_argument("--no-bookmarks", action="store_true", help="Skip browser bookmarks")
    p_imp.add_argument("--dry-run", action="store_true", help="Only show size heads-up")
    p_imp.add_argument("--undo", action="store_true", help="Undo the last old-OS file import")
    p_imp.set_defaults(func=cmd_import_files)

    p_recipes = sub.add_parser("recipes", help="List Personal Plain-English Recipes & One-Click Workflows")
    p_recipes.add_argument("--json", action="store_true", help="Output JSON")
    p_recipes.add_argument("--opener", action="store_true", help="List saved open-anything file recipes instead")
    p_recipes.set_defaults(func=cmd_recipes)

    p_run_recipe = sub.add_parser("run-recipe", help="Preview or run a Personal Plain-English Recipe by name or ID")
    p_run_recipe.add_argument("name", nargs="+", help="Recipe name or ID (e.g. 'Morning Brief' or morning-brief)")
    p_run_recipe.add_argument("--preview", action="store_true", help="Preview steps without executing")
    p_run_recipe.add_argument("--confirm-token", dest="confirm_token", help="Single-use confirmation token for mutating recipes")
    p_run_recipe.add_argument("--json", action="store_true", help="Output JSON")
    p_run_recipe.set_defaults(func=cmd_run_recipe)

    p_rbak = sub.add_parser("restore-backup", help="Preview, apply, or undo a Personal OS backup restore")
    p_rbak.add_argument("bundle_id", nargs="?", help="Backup bundle ID to preview or restore")
    p_rbak.add_argument("--preview", action="store_true", help="Preview restore and issue single-use confirm token")
    p_rbak.add_argument("--confirm-token", dest="confirm_token", help="Single-use confirmation token to apply restore")
    p_rbak.add_argument("--undo", action="store_true", help="Undo the last personal backup restore")
    p_rbak.add_argument("--json", action="store_true", help="Output JSON")
    p_rbak.set_defaults(func=cmd_restore_backup)

    p_ai_ready = sub.add_parser("ai-ready", help="Check local AI readiness, hardware fit, and Knowledge Continuity")
    p_ai_ready.add_argument("--json", action="store_true", help="Output JSON")
    p_ai_ready.set_defaults(func=cmd_ai_ready)

    p_ai_prof = sub.add_parser("ai-profile", help="Preview, apply, or undo local AI speed/quality profile")
    p_ai_prof.add_argument("profile", nargs="?", help="auto, light-fast, balanced, deep-quality, or paused")
    p_ai_prof.add_argument("--preview", action="store_true", help="Preview profile change and issue confirm token")
    p_ai_prof.add_argument("--confirm-token", dest="confirm_token", help="Single-use confirmation token to apply profile")
    p_ai_prof.add_argument("--undo", action="store_true", help="Undo the last AI profile change")
    p_ai_prof.add_argument("--json", action="store_true", help="Output JSON")
    p_ai_prof.set_defaults(func=cmd_ai_profile)

    p_trust = sub.add_parser("trust-proof", help="Run verifiable local Trust & Privacy Proof checks (SHA-256)")
    p_trust.add_argument("--receipt", action="store_true", help="Output plain-English verifiable receipt text")
    p_trust.add_argument("--json", action="store_true", help="Output JSON")
    p_trust.set_defaults(func=cmd_trust_proof)

    p_lock = sub.add_parser("lockdown", help="Preview, apply, or undo one-click reversible Offline Lockdown")
    p_lock.add_argument("--off", action="store_true", help="Disable Offline Lockdown and restore prior posture")
    p_lock.add_argument("--preview", action="store_true", help="Preview changes and issue a single-use confirm token")
    p_lock.add_argument("--confirm-token", dest="confirm_token", help="Single-use confirmation token to apply lockdown")
    p_lock.add_argument("--undo", action="store_true", help="Undo the last Offline Lockdown change")
    p_lock.add_argument("--json", action="store_true", help="Output JSON")
    p_lock.set_defaults(func=cmd_lockdown)

    p_comfort = sub.add_parser("comfort", help="Voice, Comfort & Accessibility Studio + Spoken Daily Brief (or quiet/balanced/turbo no-lag mode)")
    p_comfort.add_argument("value", nargs="?", help="Optional no-lag mode: quiet, balanced or turbo")
    p_comfort.add_argument("--brief", action="store_true", help="Build your calm Spoken Daily Brief from local signals")
    p_comfort.add_argument("--preset", help="Comfort preset (default, calm_reading, low_vision, weak_pc_still, voice_first)")
    p_comfort.add_argument("--preview", action="store_true", help="Preview a comfort update and get a single-use confirm token")
    p_comfort.add_argument("--confirm-token", dest="confirm_token", help="Apply a previewed comfort update using the confirm token")
    p_comfort.add_argument("--undo", action="store_true", help="Undo the last voice & comfort profile change")
    p_comfort.add_argument("--undo-id", dest="undo_id", help="Specific comfort undo ID to restore")
    p_comfort.add_argument("--json", action="store_true", help="Output JSON")
    p_comfort.set_defaults(func=cmd_comfort)

    p_dev = sub.add_parser("devices", help="Plain-English summary of connected USB drives, displays, cameras, Bluetooth, and audio")
    p_dev.add_argument("--json", action="store_true", help="Output structured JSON")
    p_dev.set_defaults(func=cmd_devices)

    p_phr = sub.add_parser("phrases", help="Offline 'What Can I Ask?' Human Phrasebook across 7 everyday categories")
    p_phr.add_argument("query", nargs="*", help="Optional search words (e.g. usb, undo, pomodoro, tidy)")
    p_phr.add_argument("--mode", choices=("talk", "hybrid", "manual"), help="Highlight starter phrases for a specific mode")
    p_phr.add_argument("--limit", type=int, default=12, help="Max search results to show")
    p_phr.add_argument("--json", action="store_true", help="Output structured JSON")
    p_phr.set_defaults(func=cmd_phrases)

    p_chk = sub.add_parser("check-download", help="Inspect a downloaded file for spoofing/zip-slip or quarantine/restore it")
    p_chk.add_argument("path", nargs="?", help="File path inside Downloads, Desktop, Documents, Pictures, Music, or Videos")
    p_chk.add_argument("--quarantine", action="store_true", help="Move inspected file to reversible quarantine (0o600)")
    p_chk.add_argument("--restore", action="store_true", help="Restore the latest (or --batch-id) quarantined file")
    p_chk.add_argument("--batch-id", help="Optional quarantine batch id to restore")
    p_chk.add_argument("--json", action="store_true")
    p_chk.set_defaults(func=cmd_check_download)

    p_mt = sub.add_parser("minitool", help="Offline Mini-Tool Maker: list, create, or delete sandboxed mini-apps")
    p_mt.add_argument("action", nargs="?", choices=["list", "create", "delete"], default="list")
    p_mt.add_argument("target", nargs="*", help="Mini-tool request text (for create) or tool id (for delete)")
    p_mt.add_argument("--confirm", action="store_true", help="Confirm deletion of a mini-tool")
    p_mt.add_argument("--json", action="store_true")
    p_mt.set_defaults(func=cmd_minitool)

    p_ss = sub.add_parser("safe-share", help="Inspect photo metadata, create a clean copy, or undo a Safe Share action")
    p_ss.add_argument("path", nargs="?", help="File path inside Downloads, Desktop, Documents, Pictures, Music, or Videos")
    p_ss.add_argument("--clean-copy", action="store_true", help="Create a clean metadata-stripped copy without touching the original")
    p_ss.add_argument("--undo", action="store_true", help="Undo the latest (or --batch-id) Safe Share copy or bundle")
    p_ss.add_argument("--batch-id", help="Optional Safe Share batch id to undo")
    p_ss.add_argument("--json", action="store_true")
    p_ss.set_defaults(func=cmd_safe_share)

    p_th = sub.add_parser("text-helper", help="100%-offline everyday text helper (clean, checklist, stats, redact)")
    p_th.add_argument("mode", choices=["clean_text", "extract_checklist", "summarize_stats", "redact_secrets"])
    p_th.add_argument("--text", required=True, help="Text to transform offline")
    p_th.add_argument("--json", action="store_true")
    p_th.set_defaults(func=cmd_text_helper)

    p_ck = sub.add_parser("checkup", help="Run a unified, read-only plain-English OS checkup across all 4 pillars")
    p_ck.add_argument("--json", action="store_true")
    p_ck.set_defaults(func=cmd_checkup)

    _register_everyday_tools_subparsers(sub)


    p_ui = sub.add_parser("ui", help="Launch the Breath evolved graphical shell")
    p_ui.add_argument("--session", action="store_true", help="Run with crash-safe supervisor + TTY chat fallback")
    p_ui.add_argument("--prepare-session", action="store_true", help="Ensure labwc config, print session env exports, and exit")
    p_ui.add_argument("--summon", action="store_true", help="Raise SiOS and open the omnipresent command overlay")
    p_ui.add_argument("--voice", action="store_true", help="Start voice listening immediately when used with --summon")
    p_ui.add_argument("--htt-press", action="store_true", help="Signal global hold-to-talk key press to the Ask SiOS overlay")
    p_ui.add_argument("--htt-release", action="store_true", help="Signal global hold-to-talk key release to submit transcript")
    p_ui.add_argument("--windowed", action="store_true", help="Run in a window instead of fullscreen")
    p_ui.add_argument(
        "--demo-screen",
        choices=[
            "home",
            "working",
            "ready",
            "manual",
            "helper",
            "helper-plan",
            "goal-music-question",
            "goal-music-plan",
            "goal-music-working",
            "goal-music-done",
            "goal-game-plan",
            "goal-game-working",
            "goal-game-ready",
            "first-boot-scan",
            "first-boot-language",
            "first-boot-voice",
            "first-boot-mode",
            "first-boot-ants",
            "first-boot-import",
            "first-boot-ready",
            "rewind",
            "your-apps",
            "power",
            "resume",
            "offline",
            "overlay-manual",
            "overlay-chain",
            "privacy",
            "me",
        ],
    )
    p_ui.add_argument("--state-file", help="Path to a text file watched for live screen switches")
    p_ui.add_argument("--comfort", choices=["quiet", "balanced", "turbo"], default="balanced")
    p_ui.set_defaults(func=cmd_ui)


def _register_module_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_goal = sub.add_parser("goal", help="Resolve and run any goal (play music, play a game, fix sound, print, video call)")
    p_goal.add_argument("sentence", nargs="+", help="What you want to do, in plain words")
    p_goal.add_argument("--profile", help="Simulation hardware profile (nvidia_gamer, no_browser_muted, low_disk, offline, ...)")
    p_goal.add_argument("--answer", action="append", help="Preference answer as key=value (e.g. browser=Firefox)")
    p_goal.add_argument("--yes", action="store_true", help="Confirm risky steps (e.g. NVIDIA driver)")
    p_goal.add_argument("--plan-only", action="store_true", help="Only show the resolved plan")
    p_goal.add_argument("--dry-run", action="store_true", help="Simulate step execution without mutating state")
    p_goal.add_argument("--real", action="store_true", help="Use real system probes instead of simulation")
    p_goal.add_argument("--json", action="store_true")
    p_goal.set_defaults(func=cmd_goal)

    p_voice = sub.add_parser("voice", help="Configure or test offline SiOS voice (TTS/STT)")
    p_voice.add_argument("action", nargs="?", choices=["status", "devices", "privacy", "set", "speak", "transcribe"], default="status")
    p_voice.add_argument("--gender", choices=["male", "female"])
    p_voice.add_argument("--speed", type=float)
    p_voice.add_argument("--on", action="store_true")
    p_voice.add_argument("--off", action="store_true")
    p_voice.add_argument("--engine", choices=["auto", "supertonic", "piper", "off"])
    p_voice.add_argument("--stt-engine", choices=["auto", "faster-whisper", "whisper-cpp", "vosk", "off"])
    p_voice.add_argument("--stt-language", choices=["auto", "en", "fr", "ru"])
    p_voice.add_argument("--wake-on", action="store_true")
    p_voice.add_argument("--wake-off", action="store_true")
    p_voice.add_argument("--out", help="Output WAV path for speak")
    p_voice.add_argument("--wav", help="Input WAV path for transcribe")
    p_voice.add_argument("--json", action="store_true")
    p_voice.add_argument("text", nargs="*")
    p_voice.set_defaults(func=cmd_voice)

    p_helper = sub.add_parser("helper", help="Control the local 'Need a hand?' helper")
    p_helper.add_argument("action", nargs="?", choices=["status", "on", "off"], default="status")
    p_helper.add_argument("--json", action="store_true")
    p_helper.set_defaults(func=cmd_helper)

    from sios.rewind.cli import register_rewind_cli
    register_rewind_cli(sub)

    from sios.apps.cli import register_app_forge_cli, register_apps_cli
    register_apps_cli(sub)
    register_app_forge_cli(sub)

    from sios.power.cli import register_power_cli
    register_power_cli(sub)

    from sios.resume.cli import register_resume_cli
    register_resume_cli(sub)
    from sios.backup.cli import register_backup_cli
    from sios.phone.cli import register_phone_cli
    register_backup_cli(sub)
    register_phone_cli(sub)

    from sios.offline.cli import register_offline_cli
    register_offline_cli(sub)

    from sios.privacy.cli import register_privacy_cli
    register_privacy_cli(sub)

    from sios.personal.cli import register_me_cli
    register_me_cli(sub)

    from sios.trust.cli import register_trust_cli
    register_trust_cli(sub)

    from sios.perf.cli import register_perf_cli
    register_perf_cli(sub)

    p_wd = sub.add_parser("watchdog", help="Inspect live OS health telemetry or run bounded self-healing")
    wd_sub = p_wd.add_subparsers(dest="watchdog_action")
    p_wd_st = wd_sub.add_parser("status", help="Show live RAM, disk, CPU/thermal, and service health")
    p_wd_st.add_argument("--json", action="store_true", help="Output JSON")
    p_wd_st.set_defaults(func=cmd_watchdog)
    p_wd_chk = wd_sub.add_parser("check", help="Run health check and optional bounded self-healing")
    p_wd_chk.add_argument("--heal", action="store_true", help="Execute bounded self-healing actions")
    p_wd_chk.add_argument("--json", action="store_true", help="Output JSON")
    p_wd_chk.set_defaults(func=cmd_watchdog)
    p_wd.add_argument("--json", action="store_true", help="Output JSON")
    p_wd.set_defaults(func=cmd_watchdog)

    p_demo = sub.add_parser("demo", help="Run the end-to-end skeleton demo")
    p_demo.set_defaults(func=cmd_demo)



def cmd_self_repair(args: argparse.Namespace) -> int:
    from sios.core.self_repair import (
        apply_safe_repairs,
        diagnose_self_repair,
        preview_safe_repairs,
        undo_safe_repairs,
    )

    if getattr(args, "undo", False):
        res = undo_safe_repairs(undo_id=getattr(args, "undo_id", None))
    elif getattr(args, "confirm_token", None):
        res = apply_safe_repairs(confirm_token=args.confirm_token)
    elif getattr(args, "preview", False):
        res = preview_safe_repairs()
    else:
        res = diagnose_self_repair()

    if getattr(args, "json", False):
        _print(json.dumps(res, indent=2, sort_keys=True))
    else:
        _print(str(res.get("plain_summary") or res.get("summary") or res.get("message") or "Self-repair finished."))
        if res.get("confirm_token"):
            _print(f"Confirm token: {res['confirm_token']}")
            _print(f"Apply with: sios self-repair --confirm-token {res['confirm_token']}")
    return 0 if res.get("ok") else 1


def _register_boot_safety_sentinel_subparser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_snt = sub.add_parser(
        "sentinel",
        help="Boot-Safety Sentinel & SHA-256 self-improvement audit ledger (read-only)",
    )
    p_snt.add_argument(
        "sentinel_args",
        nargs="*",
        help="status | ledger | verify",
    )
    p_snt.add_argument("--json", action="store_true", help="Output structured JSON")
    p_snt.set_defaults(func=cmd_sentinel)


def _register_old_os_migration_subparser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_mig = sub.add_parser(
        "migrate",
        help="Optional old-OS import & calm migration assistant (read-only preview, skip anytime)",
    )
    p_mig.add_argument(
        "migrate_args",
        nargs="*",
        help="status | scan | plan <path> | skip",
    )
    p_mig.add_argument("--json", action="store_true", help="Output structured JSON")
    p_mig.set_defaults(func=cmd_migrate)


def _register_model_lifecycle_subparser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_mf = sub.add_parser(
        "model-fit",
        help="Hardware-aware local AI model recommendation, swap planner, and SHA-256 knowledge transfer bundles",
    )
    p_mf.add_argument(
        "model_fit_args",
        nargs="*",
        help="status | plan <model> | bundle | verify <bundle_id>",
    )
    p_mf.add_argument("--json", action="store_true", help="Output structured JSON")
    p_mf.set_defaults(func=cmd_model_fit)


def _register_self_repair_subparser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_sr = sub.add_parser(
        "self-repair",
        help="Diagnose local SiOS health/permissions/corrupt stores and run reversible self-repair",
    )
    p_sr.add_argument("--preview", action="store_true", help="Preview safe local repairs and get a single-use confirm token")
    p_sr.add_argument("--confirm-token", dest="confirm_token", help="Apply previewed safe repairs using the confirm token")
    p_sr.add_argument("--undo", action="store_true", help="Undo the last safe self-repair")
    p_sr.add_argument("--undo-id", dest="undo_id", help="Specific self-repair undo ID to restore")
    p_sr.add_argument("--json", action="store_true", help="Output JSON")
    p_sr.set_defaults(func=cmd_self_repair)


def cmd_comfort(args: argparse.Namespace) -> int:
    if (getattr(args, "value", None) or "").strip():
        return _cmd_comfort_budget(args)
    from sios.core.voice_comfort import (
        apply_comfort_update,
        build_spoken_brief,
        get_voice_comfort_profile,
        preview_comfort_update,
        undo_comfort_update,
    )

    preset = getattr(args, "preset", None)
    confirm_token = getattr(args, "confirm_token", None)
    if getattr(args, "undo", False):
        res = undo_comfort_update(undo_id=getattr(args, "undo_id", None))
    elif confirm_token:
        res = apply_comfort_update(preset=preset, confirm_token=str(confirm_token))
    elif getattr(args, "preview", False) or preset:
        res = preview_comfort_update(preset=preset)
    elif getattr(args, "brief", False):
        res = build_spoken_brief()
    else:
        res = get_voice_comfort_profile()

    if getattr(args, "json", False):
        _print(json.dumps(res, indent=2))
    else:
        _print(str(res.get("plain_summary") or res.get("spoken_text") or res.get("message") or "Comfort studio ready."))
        if res.get("confirm_token"):
            _print(f"Confirm token: {res['confirm_token']}")
            _print(f"Apply with: sios comfort --confirm-token {res['confirm_token']}")
    return 0 if res.get("ok") else 1


def build_parser() -> argparse.ArgumentParser:
    import argparse
    parser = argparse.ArgumentParser(
        prog="sios",
        description="SiOS — talk to your computer. Technical details stay out of the way.",
    )
    parser.add_argument("--version", action="version", version=f"SiOS {__version__}")
    parser.add_argument("--receipt", action="store_true", help="Print the Weekly Privacy Receipt with live kernel network audit")
    sub = parser.add_subparsers(dest="command")

    _register_core_subparsers(sub)
    _register_concierge_subparsers(sub)
    _register_open_any_subparsers(sub)
    _register_power_pdf_subparsers(sub)
    _register_orchestrator_subparsers(sub)
    _register_app_concierge_subparsers(sub)
    _register_continuity_subparsers(sub)
    _register_smart_home_subparsers(sub)
    _register_self_repair_subparser(sub)
    _register_runtime_subparsers(sub)
    _register_module_subparsers(sub)
    _register_model_lifecycle_subparser(sub)
    _register_old_os_migration_subparser(sub)
    _register_boot_safety_sentinel_subparser(sub)
    return parser


def _handle_cli_exception(exc: BaseException, *, as_json: bool = False, command: str = "") -> int:
    """Translate unexpected CLI exceptions into plain English without leaking tracebacks."""
    from sios.core.human_errors import record_friendly_error

    tr = record_friendly_error(exc, context=command or "cli", source="cli")
    actions = tr.get("suggested_actions") or []
    next_step = str(actions[0]["label"]) if actions else "Run a quick self-check"
    next_cmd = str(actions[0].get("command") or "") if actions else ""
    if as_json:
        _print(
            json.dumps(
                {
                    "ok": False,
                    "error": tr["code"],
                    "human_message": tr["human_message"],
                    "why_it_happened": tr["why_it_happened"],
                    "suggested_action": next_step,
                    "suggested_actions": actions,
                },
                indent=2,
            )
        )
        return 1
    _print(tr["human_message"])
    _print(tr["why_it_happened"])
    if next_cmd:
        _print(f"Next step: {next_step} ({next_cmd})")
    else:
        _print(f"Next step: {next_step}")
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    import argparse
    ensure_home()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if getattr(args, "receipt", False) and not getattr(args, "command", None):
            from sios.privacy.cli import cmd_privacy
            return cmd_privacy(argparse.Namespace(privacy_action="receipt", privacy_dir=None, json=False))
        if not getattr(args, "command", None):
            # Default: start chat in the simplest way.
            chat_args = argparse.Namespace(mock=False, yes=False, once=None, voice=False)
            return cmd_chat(chat_args)
        return int(args.func(args))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        if os.environ.get("SIOS_DEBUG") == "1":
            raise
        return _handle_cli_exception(
            exc,
            as_json=bool(getattr(args, "json", False)),
            command=str(getattr(args, "command", "") or ""),
        )


if __name__ == "__main__":
    sys.exit(main())
