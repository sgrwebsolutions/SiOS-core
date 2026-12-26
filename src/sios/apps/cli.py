"""CLI for SiOS Ask-for-an-App: `sios apps find|make|list|edit|rollback|run|remove|share`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from sios.apps.finder import discover_apps
from sios.apps.maker import AppMaker, AppPermissions


def cmd_apps(args: argparse.Namespace) -> int:
    root = Path(args.apps_dir) if getattr(args, "apps_dir", None) else None
    maker = AppMaker(root=root)
    action = getattr(args, "apps_action", "list") or "list"
    as_json = bool(getattr(args, "json", False))
    rest = list(getattr(args, "rest", []) or [])

    if action == "list":
        apps = maker.list_apps()
        if as_json:
            print(json.dumps([a.to_dict() for a in apps], indent=2))
        else:
            if not apps:
                print("No custom mini-apps yet. Try: sios apps make \"a timer that beeps every 25 min\"")
            for a in apps:
                print(f"  {a.id:24s} v{a.version:<2d} [{a.template:10s}] {a.name} — {a.permissions.human_summary()}")
        return 0

    if action == "find":
        prompt = " ".join(rest).strip()
        if not prompt:
            print("Describe what you need: sios apps find \"cut my videos\"")
            return 1
        disc = discover_apps(prompt)
        if as_json:
            print(json.dumps(disc.to_dict(), indent=2))
        else:
            print(disc.reason)
            for p in disc.proven_apps:
                print(f"  - {p.name} ({p.source}: {p.install_ref}) — {p.why}")
            if disc.recommend_custom_build:
                print(f"  + Or build a custom '{disc.suggested_template}' mini-app with: sios apps make \"{prompt}\"")
        return 0

    if action == "make":
        prompt = " ".join(rest).strip()
        if not prompt:
            print("Describe the app you want: sios apps make \"track my fuel expenses\"")
            return 1
        perms = None
        if getattr(args, "allow_files", None) or getattr(args, "allow_net", False) or getattr(args, "allow_mic", False):
            perms = AppPermissions(
                files=list(getattr(args, "allow_files", None) or []),
                network=bool(getattr(args, "allow_net", False)),
                mic=bool(getattr(args, "allow_mic", False)),
            )
        ok, spec, verify = maker.build_app(
            prompt,
            use_llm=not bool(getattr(args, "offline", False)),
            permissions_override=perms,
        )
        if as_json:
            print(json.dumps({"ok": ok, "spec": spec.to_dict(), "verify": verify.to_dict()}, indent=2))
        else:
            if ok:
                print(f"Built and verified: {spec.name} ({spec.id}, v{spec.version}, {verify.backend})")
                print(f"  Permissions: {spec.permissions.human_summary()}")
            else:
                print(f"Build failed sandbox check: {verify.error}")
        return 0 if ok else 1

    if action == "edit":
        if len(rest) < 2:
            print("Usage: sios apps edit <app_id> <what to change>")
            return 1
        app_id, instr = rest[0], " ".join(rest[1:])
        ok, spec, verify, msg = maker.edit_app(app_id, instr, use_llm=not bool(getattr(args, "offline", False)))
        if as_json:
            print(json.dumps({"ok": ok, "message": msg, "spec": spec.to_dict() if spec else None, "verify": verify.to_dict() if verify else None}, indent=2))
        else:
            print(msg)
        return 0 if ok else 1

    if action == "rollback":
        if not rest:
            print("Usage: sios apps rollback <app_id> [--version N]")
            return 1
        ok, msg = maker.rollback_app(rest[0], version=getattr(args, "version", None))
        print(json.dumps({"ok": ok, "message": msg}) if as_json else msg)
        return 0 if ok else 1

    if action == "run":
        if not rest:
            print("Usage: sios apps run <app_id> [--smoke|--cli]")
            return 1
        ok, out = maker.run_app(rest[0], smoke=bool(getattr(args, "smoke", False)), cli=bool(getattr(args, "cli", False)))
        print(json.dumps({"ok": ok, "output": out}) if as_json else out)
        return 0 if ok else 1

    if action == "remove":
        if not rest:
            print("Usage: sios apps remove <app_id>")
            return 1
        ok, msg = maker.remove_app(rest[0])
        print(json.dumps({"ok": ok, "message": msg}) if as_json else msg)
        return 0 if ok else 1

    if action == "share":
        if not rest:
            print("Usage: sios apps share <app_id> --allow")
            return 1
        ok, res = maker.share_app_to_ants(rest[0], allow_share=bool(getattr(args, "allow", False)))
        if as_json:
            print(json.dumps({"ok": ok, "result": res}, indent=2))
        else:
            print(f"Shared signed bundle for {rest[0]} to Ants." if ok else str(res))
        return 0 if ok else 1

    print(f"Unknown apps action: {action}")
    return 1


def register_apps_cli(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("apps", help="Ask for an app, get an app: find, make, list, edit, rollback, remove")
    p.add_argument("apps_action", nargs="?", choices=["find", "make", "list", "edit", "rollback", "run", "remove", "share"], default="list")
    p.add_argument("rest", nargs="*", help="App need description or <app_id> [edit instruction]")
    p.add_argument("--offline", action="store_true", help="Use offline template path without calling local LLM")
    p.add_argument("--allow-files", action="append", help="Grant folder access to the mini-app")
    p.add_argument("--allow-net", action="store_true", help="Grant network access to the mini-app")
    p.add_argument("--allow-mic", action="store_true", help="Grant microphone access to the mini-app")
    p.add_argument("--version", type=int, help="Target version for rollback")
    p.add_argument("--smoke", action="store_true")
    p.add_argument("--cli", action="store_true")
    p.add_argument("--allow", action="store_true", help="Explicit user consent for sharing to Ants")
    p.add_argument("--apps-dir", help="Override apps directory")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_apps)


def cmd_app(args: argparse.Namespace) -> int:
    """CLI handler for `sios app create|list|verify|remove`."""
    from sios.apps.forge import AppForge
    from sios.security.broker import PermissionBroker

    home = Path(args.home) if getattr(args, "home", None) else None
    forge = AppForge(home=home)
    action = getattr(args, "app_action", None) or "list"
    as_json = bool(getattr(args, "json", False))

    if action == "list":
        apps = forge.list_apps()
        if as_json:
            print(json.dumps({"ok": True, "apps": apps}, indent=2))
        elif not apps:
            print('No local forged apps yet. Try: sios app create "Pomodoro focus timer"')
        else:
            for item in apps:
                status = "verified" if item["verified"] else f"UNVERIFIED ({item['verify_reason']})"
                print(f"  {item['app_id']:28s} [{item['kind']:6s}] {item['title']} — {status}")
        return 0

    if action == "create":
        prompt = " ".join(getattr(args, "prompt", []) or []).strip()
        if not prompt:
            msg = 'Describe the app to forge: sios app create "Pomodoro focus timer"'
            print(json.dumps({"ok": False, "error": msg}) if as_json else msg)
            return 1
        res = forge.forge_app(
            prompt,
            kind=str(getattr(args, "kind", "web") or "web"),
            title=getattr(args, "title", None),
            app_id=getattr(args, "app_id", None),
            use_llm=bool(getattr(args, "llm", False)),
        )
        if as_json:
            print(json.dumps(res.to_dict(), indent=2))
        elif res.ok:
            print(f"Forged and verified: {res.title} ({res.app_id}, kind={res.kind}, sandbox={res.sandbox.backend})")
            print(f"  Location: {res.app_dir}")
        else:
            print(f"App forge rejected: {res.error}")
        return 0 if res.ok else 1

    if action == "verify":
        app_id = str(getattr(args, "app_id", "") or "").strip()
        ver = forge.verify_app(app_id)
        if as_json:
            print(json.dumps(ver.to_dict(), indent=2))
        elif ver.ok:
            print(f"VERIFIED: {ver.app_id} ({ver.files_checked} files, signer={ver.signer_pubkey[:16]}...)")
        else:
            print(f"VERIFICATION FAILED for {ver.app_id}: {ver.reason}")
        return 0 if ver.ok else 1

    if action == "remove":
        app_id = str(getattr(args, "app_id", "") or "").strip()
        yes = bool(getattr(args, "yes", False))
        broker = PermissionBroker(
            confirm=(lambda _prompt: True) if yes else None,
            base_dir=forge.home,
        )
        res = forge.remove_app(app_id, broker=broker)
        if as_json:
            print(json.dumps(res, indent=2))
        elif res.get("ok"):
            print(f"Removed {app_id} (rewind snapshot: {res.get('rewind_snapshot_id') or 'none'})")
        else:
            print(f"Remove failed for {app_id}: {res.get('error')}")
        return 0 if res.get("ok") else 1

    print(f"Unknown app action: {action}")
    return 1


def register_app_forge_cli(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register modular `sios app create|list|verify|remove` subcommands."""
    p = sub.add_parser("app", help="Sandboxed Local App Forge: create, list, verify, remove")
    app_sub = p.add_subparsers(dest="app_action")

    p_create = app_sub.add_parser("create", help="Forge, bwrap-verify, sign, and install a local app")
    p_create.add_argument("prompt", nargs="+", help="Plain-language description of the app")
    p_create.add_argument("--kind", choices=["web", "python"], default="web")
    p_create.add_argument("--title", help="Optional display title")
    p_create.add_argument("--id", dest="app_id", help="Optional explicit app_id")
    p_create.add_argument("--llm", action="store_true", help="Attempt local Ollama generation before offline builder")
    p_create.add_argument("--home", help="Override SIOS_HOME")
    p_create.add_argument("--json", action="store_true")
    p_create.set_defaults(func=cmd_app)

    p_list = app_sub.add_parser("list", help="List installed forged apps with live verification status")
    p_list.add_argument("--home", help="Override SIOS_HOME")
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_app)

    p_verify = app_sub.add_parser("verify", help="Verify Ed25519 signature and file SHA-256 integrity of an app")
    p_verify.add_argument("app_id", help="App ID to verify")
    p_verify.add_argument("--home", help="Override SIOS_HOME")
    p_verify.add_argument("--json", action="store_true")
    p_verify.set_defaults(func=cmd_app)

    p_rm = app_sub.add_parser("remove", help="Remove an installed app (PermissionBroker + Rewind gated)")
    p_rm.add_argument("app_id", help="App ID to remove")
    p_rm.add_argument("--yes", action="store_true", help="Approve removal via PermissionBroker")
    p_rm.add_argument("--home", help="Override SIOS_HOME")
    p_rm.add_argument("--json", action="store_true")
    p_rm.set_defaults(func=cmd_app)

    p.add_argument("--home", help="Override SIOS_HOME")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_app)
