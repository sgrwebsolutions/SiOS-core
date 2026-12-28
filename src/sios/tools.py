"""System actions the agent can take, with permission levels."""

from __future__ import annotations

import os
import re
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable

from sios.config import load_config, run_first_boot
from sios.hardware import AdaptiveConfig, HardwareProfile, adapt, detect_hardware, format_hardware_report
from sios.modes import mode_status, set_mode
from sios.protected import agent_may_write, is_system_protected

Risk = str  # safe | confirm | deny

DANGEROUS_COMMAND = re.compile(
    r"(?:^|\s)(?:mkfs|dd|shutdown|reboot|poweroff|halt|userdel|passwd)\b|"
    r"rm\s+(-[a-zA-Z]*f[a-zA-Z]*\s+)?/|"
    r":\(\)\s*\{|"
    r">\s*/dev/sd|"
    r"of=/dev/",
    re.I,
)


@dataclass
class ToolSpec:
    name: str
    description: str
    risk: Risk
    handler: Callable[[dict[str, Any]], str]
    parameters: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})


class _TitleParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_title = False
        self.title = ""
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if len("".join(self._chunks)) < 400:
            text = data.strip()
            if text:
                self._chunks.append(text)

    def snippet(self) -> str:
        return " ".join(self._chunks)[:400]


def _resolve_user_path(raw: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve()


def tool_hardware_info(_: dict[str, Any]) -> str:
    cfg = run_first_boot()
    hw = cfg.get("hardware") or detect_hardware().to_dict()
    ad = cfg.get("adaptive") or adapt(detect_hardware()).to_dict()
    profile = HardwareProfile(
        hostname=hw.get("hostname", "unknown"),
        os_name=hw.get("os_name", ""),
        os_version=hw.get("os_version", ""),
        kernel=hw.get("kernel", ""),
        arch=hw.get("arch", ""),
        cpu_model=hw.get("cpu_model", ""),
        cpu_cores=int(hw.get("cpu_cores") or 1),
        cpu_threads=int(hw.get("cpu_threads") or 1),
        ram_mb=int(hw.get("ram_mb") or 0),
        ram_available_mb=int(hw.get("ram_available_mb") or 0),
        gpus=[],
        storage_total_gb=float(hw.get("storage_total_gb") or 0),
        storage_free_gb=float(hw.get("storage_free_gb") or 0),
        storage_path=hw.get("storage_path") or "/",
        has_battery=bool(hw.get("has_battery")),
    )
    from sios.hardware import GpuInfo

    profile.gpus = [GpuInfo(**g) if isinstance(g, dict) else g for g in hw.get("gpus") or []]
    adaptive = AdaptiveConfig(
        tier=ad.get("tier", "standard"),
        concurrency=int(ad.get("concurrency") or 1),
        llm_preference=ad.get("llm_preference", ""),
        local_model_size=ad.get("local_model_size"),
        enable_local_llm=bool(ad.get("enable_local_llm")),
        enable_gpu=bool(ad.get("enable_gpu")),
        enable_voice=bool(ad.get("enable_voice")),
        enable_desktop=bool(ad.get("enable_desktop")),
        features=list(ad.get("features") or []),
        notes=list(ad.get("notes") or []),
    )
    report = format_hardware_report(profile, adaptive)
    try:
        from sios.llm import hardware_llm_profile

        llm_prof = hardware_llm_profile(profile, tier=adaptive.tier)
        report = f"{report}\nLocal AI tuning: {llm_prof.plain_summary}"
    except (ImportError, OSError, ValueError):
        pass
    return report


def tool_list_dir(args: dict[str, Any]) -> str:
    from sios.security.guard import check_user_file_access, is_secret_path
    from sios.toolkit import resolve_path

    raw_p = str(args.get("path") or ".")
    confirmed = bool(args.get("_confirmed"))
    blocked_sec, why_sec = is_secret_path(raw_p)
    if blocked_sec:
        return f"Refused: {why_sec}."
    path = resolve_path(raw_p)
    ok_res, _, why_res = check_user_file_access(path, operation="read", confirmed=confirmed)
    if not ok_res:
        return f"Refused: {why_res}."
    if is_system_protected(path) and str(path) not in {"/"}:
        # Listing /usr is noisy but not destructive; still keep boot paths closed.
        if str(path).startswith("/boot") or str(path).startswith("/etc/shadow"):
            return f"I cannot list {path}."
    if not path.exists():
        return f"{path} does not exist."
    if not path.is_dir():
        return f"{path} is not a folder."
    try:
        names = [n for n in sorted(os.listdir(path)) if not is_secret_path(path / n)[0]]
    except OSError as exc:
        return f"I could not list {path}: {exc}"
    if not names:
        return f"{path} is empty."
    shown = names[:50]
    extra = f"\n… and {len(names) - 50} more" if len(names) > 50 else ""
    return f"{path}:\n" + "\n".join(shown) + extra


def tool_read_file(args: dict[str, Any]) -> str:
    from sios.security.guard import check_user_file_access, is_secret_path
    raw_p = str(args.get("path") or "")
    confirmed = bool(args.get("_confirmed"))
    blocked_sec, why_sec = is_secret_path(raw_p)
    if blocked_sec:
        return f"I will not read that file: {why_sec}."
    path = _resolve_user_path(raw_p)
    ok_res, _, why_res = check_user_file_access(path, operation="read", confirmed=confirmed)
    if not ok_res:
        return f"I will not read that file: {why_res}."
    if not path.is_file():
        return f"{path} is not a readable file."
    if is_system_protected(path) and path.name in {"shadow", "sudoers"}:
        return f"I cannot read {path}."
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"I could not read {path}: {exc}"
    if len(text) > 8000:
        text = text[:8000] + "\n… (truncated)"
    return text


def tool_write_file(args: dict[str, Any]) -> str:
    from sios.security.guard import is_secret_path
    raw_p = str(args.get("path") or "")
    blocked_sec, why_sec = is_secret_path(raw_p)
    if blocked_sec:
        return f"Refused: {why_sec}."
    path = _resolve_user_path(raw_p)
    blocked_res, why_res = is_secret_path(path)
    if blocked_res:
        return f"Refused: {why_res}."
    allowed, reason = agent_may_write(path)
    if not allowed:
        return f"I will not write that file: {reason}."
    from sios import journal

    content = str(args.get("content") or "")
    if args.get("append") in (True, "true", "yes") and path.is_file():
        content = path.read_text(encoding="utf-8", errors="replace") + content
    entry_id = journal.new_id()
    items = []
    created = []
    if path.exists():
        from sios.core.file_recovery import snapshot_before_change

        snapshot_before_change(path, reason="write_overwrite")
        items.append({"original": str(path), "trash": str(journal.move_to_trash(path, entry_id))})
    else:
        created.append(str(path))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    except OSError as exc:
        return f"I could not write {path}: {exc}"
    journal.record(
        "write",
        f"{'Changed' if items else 'Created'} the file {path.name}",
        {"type": "restore_trash", "items": items, "created": created},
        entry_id=entry_id,
    )
    return f"Wrote {path}."


def tool_run_command(args: dict[str, Any]) -> str:
    command = str(args.get("command") or "").strip()
    if not command:
        return "No command was given."
    from sios.security.guard import is_dangerous_command
    bad_cmd, _why_cmd = is_dangerous_command(command)
    if bad_cmd:
        return "I will not run that command because it can damage the machine or expose private secrets."
    try:
        proc = subprocess.run(
            command,
            shell=True,
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except subprocess.TimeoutExpired:
        return "The command took too long and was stopped."
    out = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    out = out.strip() or "(no output)"
    if len(out) > 4000:
        out = out[:4000] + "\n… (truncated)"
    return f"Exit {proc.returncode}\n{out}"


def tool_browse(args: dict[str, Any]) -> str:
    url = str(args.get("url") or "").strip()
    from sios.security.guard import safe_urlopen, validate_safe_url
    ok_url, why_url = validate_safe_url(url)
    if not ok_url:
        return f"I will not open that address: {why_url}"
    req = urllib.request.Request(url, headers={"User-Agent": "SiOS/0.1"})
    try:
        with safe_urlopen(req, timeout=10) as resp:
            raw = resp.read(200_000)
            content_type = resp.headers.get("Content-Type", "")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return f"I could not open that page: {exc}"
    if "html" not in content_type.lower() and not raw.lstrip().startswith(b"<"):
        return f"Fetched {url} ({len(raw)} bytes, {content_type or 'unknown type'})."
    parser = _TitleParser()
    parser.feed(raw.decode("utf-8", errors="replace"))
    title = parser.title.strip() or "(no title)"
    snippet = parser.snippet()
    return f"{title}\n{url}\n{snippet}".strip()


def tool_install_software(args: dict[str, Any]) -> str:
    package = str(args.get("package") or "").strip()
    if not package or not re.fullmatch(r"[A-Za-z0-9.+_-]+", package):
        return "Please name a single software package."
    from sios.toolkit import tool_install_software as _install

    return _install(args)


def tool_set_mode(args: dict[str, Any]) -> str:
    from sios import journal

    previous = load_config().get("mode")
    result = set_mode(str(args.get("mode") or ""))
    current = load_config().get("mode")
    if current != previous:
        journal.record(
            "setting",
            f"Switched to {current} mode",
            {"type": "config", "previous": {"mode": previous}},
        )
    return result


def tool_mode_status(_: dict[str, Any]) -> str:
    return mode_status()


def tool_improve_self(args: dict[str, Any]) -> str:
    from sios.improve import run_improvement_cycle

    result = run_improvement_cycle(demo=bool(args.get("demo", True)))
    return result.summary()


def tool_rollback(_: dict[str, Any]) -> str:
    from sios.improve import rollback_last

    if rollback_last():
        return "Restored the previous version."
    return "There is no earlier version to restore."


def tool_settings(_: dict[str, Any]) -> str:
    cfg = load_config()
    adaptive = cfg.get("adaptive") or {}
    return (
        f"Mode: {cfg.get('mode')}\n"
        f"Language backend: {cfg.get('llm_backend')}\n"
        f"Hardware profile: {adaptive.get('tier', 'not set yet')}\n"
        f"Confirm risky actions: {cfg.get('confirm_risky')}"
    )


def _S(desc: str, **props: str) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {k: {"type": "string", "description": v} for k, v in props.items()},
        "required": [k for k, v in props.items() if v.startswith("!")],
    }


from sios import toolkit as tk  # noqa: E402

def tool_run_goal(args: dict[str, Any]) -> str:
    from sios.goals.engine import GoalEngine

    sentence = str(args.get("goal") or args.get("sentence") or "").strip()
    if not sentence:
        return "What do you want to do?"
    answers = args.get("answers") if isinstance(args.get("answers"), dict) else {}
    engine = GoalEngine()
    plan = engine.resolve(sentence, answers=answers)
    if plan.pending_question is not None:
        q = plan.pending_question
        opts = " / ".join(q.options)
        # When running non-interactively with a default, mention the question clearly.
        return f"{q.question} ({opts})"
    if plan.blockers:
        return "I cannot finish that yet: " + " ".join(plan.blockers)
    confirm_fn = OPEN_CONFIRM or (lambda _prompt: False)
    res = engine.execute(plan, confirm=confirm_fn)
    return res.summary


def tool_open_anything(args: dict[str, Any]) -> str:
    from sios.opener.resolve import open_anything
    from sios.security.guard import is_secret_path

    target = str(args.get("target") or args.get("path") or args.get("app") or "").strip()
    if not target:
        return "What should I open?"
    blocked_sec, why_sec = is_secret_path(target)
    if blocked_sec:
        return f"Refused: {why_sec}."
    return open_anything(target, confirm=OPEN_CONFIRM).reply


# Set by the agent for each turn so the opener can ask its one plain question.
OPEN_CONFIRM = None


def tool_hive(args: dict[str, Any]) -> str:
    from sios.ants import impact, node, privacy, settings

    action = str(args.get("action") or "status").strip().lower()
    level = str(args.get("level") or "").strip().lower()
    target_level = level if level in settings.LEVELS else (action if action in settings.LEVELS else "")
    if target_level:
        confirm_fn = OPEN_CONFIRM or (lambda _prompt: False)
        if not confirm_fn(f"Change Ants sharing level to {target_level}?"):
            return "Okay, I will not change your Ants sharing level."
        _, msg = settings.set_level(target_level, confirm=True)
        return msg
    if action == "shared":
        return privacy.format_shared(node.HiveLog(node.log_dir()))
    if action == "audit":
        return privacy.format_audit(privacy.audit(node.HiveLog(node.log_dir())))
    if action == "impact":
        return impact.format_impact(impact.my_impact(node.HiveLog(node.log_dir())))
    if action == "ledger":
        from sios.ants.ledger import PrivacyLedger

        return PrivacyLedger().format_human(limit=25)
    if action == "proof":
        from sios.ants.ledger import privacy_proof_report

        return privacy_proof_report()
    if action == "peers":
        from sios.ants.seeds import PeerCache, load_configured_seeds

        cached = PeerCache().load()
        seeds = load_configured_seeds()
        return f"Ants P2P peers: {len(cached)} cached peer(s), {len(seeds)} configured seed(s)."
    return node.status_text()


def tool_comfort(args: dict[str, Any]) -> str:
    from sios.comfort.budget import MODES, compute, describe, get_mode, set_mode
    from sios.comfort.sensors import sample

    mode = str(args.get("mode") or "").strip().lower()
    if mode in MODES:
        set_mode(mode)
    return describe(compute(sample(), get_mode()))



def tool_hardware_autopilot(args: dict[str, Any]) -> str:
    """Scan for missing/suboptimal drivers and produce a boot-safe Goal Engine plan (ADR 0025)."""
    from sios.hw_autopilot import build_driver_plan, collect_live_snapshot, detect_driver_gaps

    snap = collect_live_snapshot()
    findings = detect_driver_gaps(snap)
    if not findings:
        return "Hardware autopilot scan complete: all detected drivers and firmware look good."
    plan = build_driver_plan(findings, snap)
    summary = "; ".join(f"{f.category}: {', '.join(f.recommended_packages)}" for f in findings)
    return f"Hardware autopilot found {len(findings)} driver/firmware item(s) ({summary}) with {len(plan.steps)} boot-safe plan step(s)."


def tool_old_os_import(args: dict[str, Any]) -> str:
    """Offer or run optional read-only file import from an old OS (ADR 0027)."""
    from sios.importer.state import get_first_boot_offer, record_offer_response

    action = str(args.get("action") or "offer").lower()
    old_os = str(args.get("old_os") or "Windows")
    if action in ("never", "not_now", "yes"):
        offer = record_offer_response(action, old_os)
        return f"Old-OS file import choice saved: {offer.state}. You can still run it anytime from Settings or chat."
    offer = get_first_boot_offer(old_os)
    return f"{offer.question} Options: {', '.join(offer.options)}. (Read-only copy, never moves your old OS files; full undo included.)"


def tool_brain_control(args: dict[str, Any]) -> str:
    """Inspect, scout, pin, switch, or roll back the SiOS local AI brain (ADR 0021)."""
    from sios.brain.manager import (
        brain_status,
        pin_model,
        rollback_model,
        scout_models,
        switch_model,
        unpin_model,
    )

    act = str(args.get("action") or "status").strip().lower()
    model_id = str(args.get("model_id") or "").strip()
    if act == "rollback":
        res = rollback_model()
        return res.get("message", str(res))
    if act in ("scout", "upgrade"):
        st = brain_status()
        if act == "upgrade" and st.get("pinned_model"):
            return f"Brain is pinned to {st['pinned_model']}. Unpin it first if you want to upgrade."
        res = scout_models()
        ranked = res.get("ranked") or []
        if not ranked:
            return f"No fitting upgrade candidates found for {st['hardware_class']} ({st['hardware_bucket']}). Active brain remains {st['active_model']}."
        top_cand = ranked[0]["candidate"]
        top_fit = ranked[0]["fit"]
        if act == "upgrade":
            if top_cand["id"] == st["active_model"]:
                return f"Already using the best fitting model for this PC: {st['active_model']} ({top_fit['reason']})."
            return (
                f"Best upgrade candidate for this PC ({st['hardware_class']}): {top_cand['name']} "
                f"({top_fit['reason']}, mode={res.get('mode')}, network={res.get('network_used')}). "
                f"Run 'sios brain tryout {top_cand['id']}' to test it before switching."
            )
        return f"Scouted {len(ranked)} fitting model(s) (top: {top_cand['name']}, network={res.get('network_used')})."
    if act == "pin":
        res = pin_model(model_id or None)
        return res.get("message", str(res))
    if act == "unpin":
        res = unpin_model()
        return res.get("message", str(res))
    if act == "switch" and model_id:
        res = switch_model(model_id)
        return res.get("message", str(res))
    st = brain_status()
    pin = f", pinned={st['pinned_model']}" if st.get("pinned_model") else ""
    prev = f", rollback={st['previous_model']}" if st.get("previous_model") else ""
    stt = st.get("stt_model") or "base"
    tts = st.get("tts_model") or "piper-medium"
    tier = (st.get("recommended_stack") or {}).get("tier") or st["hardware_class"]
    return f"Active brain: {st['active_model']} | STT: whisper-{stt} | TTS: {tts} (tier={tier}, {st['hardware_class']} / {st['hardware_bucket']}{pin}{prev})."



def tool_count_files(args: dict[str, Any]) -> str:
    """Count files in a user folder (optional extension filter), bounded and secret-safe."""
    from sios.security.guard import check_user_file_access, is_secret_path
    from sios.toolkit import resolve_path, user_home

    raw_p = str(args.get("path") or str(user_home() / "Documents")).strip()
    raw_clean = re.sub(r"^my\s+", "", raw_p, flags=re.I).strip()
    if raw_clean.lower() in {"documents", "downloads", "desktop", "pictures", "music", "videos", "home"}:
        raw_p = str(user_home()) if raw_clean.lower() == "home" else str(user_home() / raw_clean.capitalize())
    ext = str(args.get("extension") or args.get("ext") or "").strip().lower()
    if ext and not ext.startswith("."):
        ext = "." + ext
    blocked_raw, why_raw = is_secret_path(raw_p)
    if blocked_raw:
        return f"Refused: {why_raw}."
    root = resolve_path(raw_p)
    ok_res, _, why_res = check_user_file_access(root, operation="read", confirmed=bool(args.get("_confirmed")))
    if not ok_res:
        return f"Refused: {why_res}."
    if not root.is_dir():
        return f"{root} is not a folder."
    count = 0
    scanned = 0
    samples: list[str] = []
    root_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        if len(cur.parts) - root_depth >= 6:
            dirnames[:] = []
        else:
            dirnames[:] = [
                d for d in dirnames
                if not d.startswith(".")
                and d not in {"node_modules", "__pycache__"}
                and not is_secret_path(cur / d)[0]
            ]
        for name in filenames:
            scanned += 1
            if scanned > 5000:
                break
            cand = cur / name
            if is_secret_path(cand)[0]:
                continue
            if not ext or name.lower().endswith(ext):
                count += 1
                if len(samples) < 5:
                    samples.append(name)
        if scanned > 5000:
            break
    label = f"{ext} file" if ext else "file"
    plural = label if count == 1 else f"{label}s"
    if count == 0:
        return f"There are 0 {plural} in {root}."
    shown = ", ".join(samples)
    more = f" (and {count - len(samples)} more)" if count > len(samples) else ""
    return f"Found {count} {plural} in {root}: {shown}{more}."


def tool_batch_rename(args: dict[str, Any]) -> str:
    """Safely rename matching files in one folder (undoable, secret-safe, protected-core-safe)."""
    from sios import journal
    from sios.core.file_recovery import snapshot_before_change
    from sios.security.guard import check_user_file_access, is_secret_path
    from sios.toolkit import resolve_path

    raw_p = str(args.get("path") or "").strip()
    if not raw_p:
        return "Which folder should I rename files in?"
    blocked_raw, why_raw = is_secret_path(raw_p)
    if blocked_raw:
        return f"Refused: {why_raw}."
    folder = resolve_path(raw_p)
    ok_res, _, why_res = check_user_file_access(folder, operation="write", confirmed=True)
    if not ok_res:
        return f"Refused: {why_res}."
    if not folder.is_dir():
        return f"{folder} is not a folder."
    ext = str(args.get("extension") or args.get("ext") or "").strip().lower()
    if ext and not ext.startswith("."):
        ext = "." + ext
    suffix = str(args.get("suffix") or "").strip()
    prefix = str(args.get("prefix") or "").strip()
    if not suffix and not prefix:
        return "Please specify a suffix or prefix to add when renaming."
    if any(sep in suffix or sep in prefix for sep in ("/", "\\", "..")):
        return "Refused: rename prefix/suffix cannot contain path separators."

    renamed: list[dict[str, str]] = []
    for entry in sorted(folder.iterdir()):
        if not entry.is_file() or entry.is_symlink():
            continue
        if is_secret_path(entry)[0]:
            continue
        if ext and entry.suffix.lower() != ext:
            continue
        new_name = f"{prefix}{entry.stem}{suffix}{entry.suffix}"
        dest = folder / new_name
        if dest == entry or dest.exists():
            continue
        ok_w1, _ = agent_may_write(entry)
        ok_w2, _ = agent_may_write(dest)
        if not ok_w1 or not ok_w2:
            continue
        try:
            snapshot_before_change(entry, reason="batch_rename")
        except (OSError, RuntimeError, ValueError):
            pass
        entry.rename(dest)
        renamed.append({"from": str(entry), "to": str(dest)})
        if len(renamed) >= 100:
            break
    if not renamed:
        return f"No matching files were renamed in {folder}."
    journal.record(
        "batch_rename",
        f"Renamed {len(renamed)} file(s) in {folder}",
        {
            "type": "restore_trash",
            "items": [],
            "created": [],
            "message": f"Restored {len(renamed)} renamed file(s).",
            "then_move_back": renamed,
        },
    )
    return f"Renamed {len(renamed)} file(s) in {folder}. Say 'undo' anytime to put them back."


def tool_personal_recipe(args: dict[str, Any]) -> str:
    """List, save, preview, run, or delete personal plain-English recipes safely."""
    from sios.core.personal_recipes import (
        delete_recipe,
        list_recipes,
        preview_recipe,
        run_recipe,
        save_recipe,
    )

    action = str(args.get("action") or "list").strip().lower()
    name = str(args.get("name") or args.get("recipe") or "").strip()
    prompt = str(args.get("prompt") or "").strip()
    if action == "list":
        res = list_recipes()
        names = [str(r.get("name") or "") for r in (res.get("recipes") or [])[:8]]
        return "Personal recipes: " + (", ".join(names) if names else "none yet.")
    if action == "save":
        res = save_recipe(name, prompt)
        return str(res.get("message") or "Recipe checked.")
    if action == "delete":
        res = delete_recipe(name)
        return str(res.get("message") or "Recipe checked.")
    if action == "preview":
        res = preview_recipe(name)
        return str(res.get("plain_summary") or res.get("message") or "Recipe previewed.")
    if action == "run":
        res = run_recipe(name, confirm_token=args.get("confirm_token"))
        return str(res.get("plain_summary") or res.get("message") or "Recipe checked.")
    return "Supported recipe actions are list, save, preview, run, and delete."


TOOLS: dict[str, ToolSpec] = {
    spec.name: spec
    for spec in [
        ToolSpec("hardware_info", "Describe this computer and the chosen profile.", "safe", tool_hardware_info),
        ToolSpec("system_info", "Show memory (RAM), CPU, storage, battery or uptime.", "safe", tk.tool_system_info,
                 _S("What to show.", topic="all, memory, cpu, disk, battery, uptime or os")),
        ToolSpec("disk_usage", "Show what is taking disk space: free space and the biggest files/folders.", "safe", tk.tool_disk_usage,
                 _S("Folder to inspect.", path="folder, e.g. home or Downloads (default: home)")),
        ToolSpec("list_dir", "List files in a folder.", "safe", tool_list_dir,
                 _S("Folder.", path="folder path or name like Downloads")),
        ToolSpec("count_files", "Count files in a folder (optionally filtered by file extension like .pdf).", "safe", tool_count_files,
                 _S("Count files.", path="folder path (e.g. ~/Documents)", extension="optional file extension like .pdf")),
        ToolSpec("batch_rename", "Rename matching files in a folder by adding a suffix or prefix (undoable, requires confirmation).", "confirm", tool_batch_rename,
                 _S("Batch rename.", path="!folder path", extension="optional extension like .txt", suffix="suffix to add before extension", prefix="prefix to add")),
        ToolSpec("personal_recipe", "List, save, preview, run, or delete personal multi-step recipes.", "safe", tool_personal_recipe,
                 _S("Personal recipe.", action="list, save, preview, run, or delete", name="recipe name", prompt="plain-English steps when saving")),
        ToolSpec("find_files", "Find files or folders by name.", "safe", tk.tool_find_files,
                 _S("Search.", query="!part of the file name or a pattern like *.pdf", path="folder to search (default: home)")),
        ToolSpec("read_file", "Read a text file.", "safe", tool_read_file,
                 _S("File.", path="!file path")),
        ToolSpec("file_info", "Show a file's size and date.", "safe", tk.tool_file_info,
                 _S("File.", path="!file path")),
        ToolSpec("write_file", "Create or change a text file (the old version can be restored with undo).", "confirm", tool_write_file,
                 _S("File.", path="!file path", content="!text to write")),
        ToolSpec("make_folder", "Create a folder.", "safe", tk.tool_make_folder,
                 _S("Folder.", path="!folder path")),
        ToolSpec("move_file", "Move or rename a file or folder.", "safe", tk.tool_move_file,
                 _S("Move.", source="!file to move", destination="!new path or folder")),
        ToolSpec("copy_file", "Copy a file or folder.", "safe", tk.tool_copy_file,
                 _S("Copy.", source="!file to copy", destination="!new path or folder")),
        ToolSpec("delete_file", "Delete a file or folder (moved to the SiOS trash, undoable).", "confirm", tk.tool_delete_file,
                 _S("Delete.", path="!file or folder to delete")),
        ToolSpec("organize_folder", "Sort the loose files in a folder into subfolders by type (Images, Documents, ...).", "safe", tk.tool_organize_folder,
                 _S("Folder.", path="folder to organize (default: Downloads)")),
        ToolSpec("undo", "Undo the last change SiOS made, or roll back an entire goal by id or name.", "safe", tk.tool_undo,
                 _S("Undo.", goal="optional goal id or target name to roll back completely")),
        ToolSpec("recent_changes", "List recent changes SiOS made.", "safe", tk.tool_recent_changes),
        ToolSpec("hardware_autopilot", "Scan for missing drivers/firmware and plan boot-safe installs.", "safe", tool_hardware_autopilot,
                 _S("Hardware autopilot.", action="scan | plan")),
        ToolSpec("old_os_import", "Optionally copy files and browser bookmarks from an old OS (read-only, undoable).", "safe", tool_old_os_import,
                 _S("Old OS file import.", action="offer | yes | not_now | never", old_os="optional old OS name")),
        ToolSpec("brain_control", "Inspect, scout, pin, or roll back the local AI brain.", "safe", tool_brain_control,
                 _S("Brain control.", action="status | scout | rollback | pin | unpin | switch", model_id="optional model id")),
        ToolSpec("run_command", "Run a shell command.", "confirm", tool_run_command,
                 _S("Command.", command="!shell command")),
        ToolSpec("browse", "Fetch a web page title and short summary.", "safe", tool_browse,
                 _S("Page.", url="!web address starting with http")),
        ToolSpec("web_search", "Search the web.", "safe", tk.tool_web_search,
                 _S("Search.", query="!what to search for")),
        ToolSpec("search_software", "Search for software that can be installed.", "safe", tk.tool_search_software,
                 _S("Search.", query="!software name")),
        ToolSpec("install_software", "Install a software package.", "confirm", tool_install_software,
                 _S("Package.", package="!software name, e.g. vlc")),
        ToolSpec("remove_software", "Remove an installed software package.", "confirm", tk.tool_remove_software,
                 _S("Package.", package="!software name")),
        ToolSpec("list_installed", "List or check installed software.", "safe", tk.tool_list_installed,
                 _S("Filter.", query="optional name filter")),
        ToolSpec("settings", "Show simple SiOS settings.", "safe", tool_settings),
        ToolSpec("change_setting", "Change a SiOS setting.", "safe", tk.tool_change_setting,
                 _S("Setting.", name="!model", value="!new value")),
        ToolSpec("set_mode", "Switch local or connected improvement mode.", "confirm", tool_set_mode,
                 _S("Mode.", mode="!local or connected")),
        ToolSpec("mode_status", "Show the current improvement mode.", "safe", tool_mode_status),
        ToolSpec("remember", "Save a fact or preference about the user for later.", "safe", tk.tool_remember,
                 _S("Memory.", fact="!what to remember")),
        ToolSpec("recall", "Recall saved facts and preferences about the user.", "safe", tk.tool_recall,
                 _S("Memory.", query="optional topic")),
        ToolSpec("forget", "Forget saved facts about the user.", "safe", tk.tool_forget,
                 _S("Memory.", query="!what to forget")),
        ToolSpec("improve_self", "Run one safe self-improvement cycle.", "confirm", tool_improve_self),
        ToolSpec("rollback", "Restore the previous SiOS version.", "confirm", tool_rollback),
        ToolSpec("open_anything", "Open a file, run a downloaded program, or get an app the user asks for. "
                 "SiOS finds the best way by itself: a native Linux app, a Linux alternative, or Windows compatibility (Wine).",
                 "safe", tool_open_anything, _S("What to open.", target="!file path, app name, or the user's request")),
        ToolSpec("hive_control", "Manage the Ants network: set level (full, receive, off), show what this computer shared, run privacy audit, or show impact and honey.",
                 "safe", tool_hive, _S("Hive action.", action="status, shared, audit, impact, or a level", level="full, receive, or off")),
        ToolSpec("comfort_status", "Say how much of the computer the AI is using right now and why it holds back "
                 "(no-lag mode), or switch no-lag mode to quiet, balanced or turbo.",
                 "safe", tool_comfort, _S("No-lag mode.", mode="quiet, balanced or turbo; empty to just show the status")),
        ToolSpec("run_goal", "Resolve and execute any high-level user goal (play music, play a game, fix sound, print a document, start a video call, open a website) by checking capabilities and running undo-backed provider recipes.",
                 "safe", tool_run_goal, _S("Goal.", goal="!what the user wants to do")),
    ]
}


def tool_catalog() -> list[dict[str, Any]]:
    return [
        {
            "name": spec.name,
            "description": spec.description,
            "risk": spec.risk,
            "parameters": spec.parameters,
        }
        for spec in TOOLS.values()
    ]


def describe_action(name: str, arguments: dict[str, Any]) -> str:
    a = arguments
    if name == "write_file":
        return f"write the file {a.get('path')}"
    if name == "run_command":
        return f"run `{a.get('command')}`"
    if name == "install_software":
        return f"install {tk.normalize_package(str(a.get('package') or ''))}"
    if name == "remove_software":
        return f"remove {tk.normalize_package(str(a.get('package') or ''))}"
    if name == "batch_rename":
        return f"rename matching files in {a.get('path')} (undoable)"
    if name == "delete_file":
        return f"delete {a.get('path')} (it goes to the trash, so it can be restored)"
    if name == "improve_self":
        return "try a self-improvement"
    if name == "rollback":
        return "restore the previous version"
    return name.replace("_", " ")
