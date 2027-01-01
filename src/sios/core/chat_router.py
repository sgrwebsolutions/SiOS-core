"""Offline-capable natural-language chat router for the Breath Evolved glass bar (ADR 0089).

Maps everyday phrases typed or spoken into the central glass bar to live, local
subsystem data (watchdog health, kernel network privacy, games compatibility,
Smart Files, Rewind, phone pairing, adaptive memory, workspace modes,
self-improvement and signed updates). Everything runs offline.

Safety contract:
- Destructive or state-mutating requests (cleanup, Rewind restore, backup run,
  memory wipe, clipboard clear, self-improvement rollback, app deletion,
  offline sync) only ever return a read-only preview or status and say that the
  explicit two-step confirmation in the matching Control Center tab is required.
- "remember that ..." goes through AdaptiveMemoryStore secret scrubbing, so
  passwords, API keys, SSH keys, bearer tokens and seed phrases are never stored.
- Unmatched messages return handled=False so the existing chat pipeline runs.
"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

_CONFIRM_NOTE = (
    "Nothing has been changed yet. Open {tab} whenever you want to review and confirm this."
)


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    n = int(count or 0)
    word = singular if n == 1 else (plural or f"{singular}s")
    return f"{n} {word}"

_ROUTER_ERRORS: tuple[type[BaseException], ...] = (
    ImportError,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    LookupError,
    sqlite3.Error,
)

_TAB_LABELS = {
    "files": "Files",
    "rewind": "Rewind",
    "backup": "Backup & Phone",
    "memory": "Memory & Habits",
    "self-improve": "Self-Improve",
    "games": "Games & Devices",
    "apps": "Local Apps",
    "profiles": "Profiles & Access",
    "privacy": "Privacy",
}


@dataclass
class ChatRouteResult:
    """Structured outcome of routing one chat message."""

    handled: bool
    reply: str = ""
    intent: str = ""
    suggested_tab: str = ""
    data: dict[str, Any] = field(default_factory=dict)


def _unhandled(intent: str = "unmatched", data: dict[str, Any] | None = None) -> ChatRouteResult:
    return ChatRouteResult(handled=False, intent=intent, data=data or {})


def _result(reply: str, intent: str, tab: str, data: dict[str, Any]) -> ChatRouteResult:
    return ChatRouteResult(handled=True, reply=reply, intent=intent, suggested_tab=tab, data=data)


def _confirm_note(tab: str) -> str:
    return _CONFIRM_NOTE.format(tab=_TAB_LABELS.get(tab, tab.title()))


# --------------------------------------------------------------------------
# Destructive / state-mutating requests: preview or status only.
# --------------------------------------------------------------------------


def _route_memory_wipe(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(r"\b(wipe|clear|erase|delete|forget)\b.*\b(memory|memories|habits)\b", low):
        return None
    from sios.core.maintenance_actions import preview_memory_wipe_action

    reply, data = preview_memory_wipe_action(base_dir)
    return _result(reply, "memory_wipe_preview", "memory", data)


def _route_cleanup(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(r"\b(clean\s*up|cleanup|tidy|organi[sz]e|declutter)\b", low):
        return None
    from sios.core.maintenance_actions import preview_files_cleanup_action

    reply, data = preview_files_cleanup_action(base_dir)
    return _result(reply, "files_cleanup_preview", "files", data)


def _has_secret_path_mention(text: str) -> bool:
    for raw_tok in text.split():
        tok = raw_tok.strip(".,;:!?()[]{}'\"<>")
        if not tok:
            continue
        if any(ch in tok for ch in ("/", "\\", "~")) or tok.startswith("."):
            # Load the guard only when a token looks like a path (ADR 0202).
            from sios.security.guard import is_secret_path

            if is_secret_path(tok)[0]:
                return True
    return False


def _route_file_recovery(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    from sios.core.multilingual_fastpath import is_multistep_request

    if is_multistep_request(text):
        return None
    if _has_secret_path_mention(text) and re.search(
        r"\b(?:rewind|undo|restore|recover|roll\s*back)\b|\bannule\w*\b|\brestaure\w*\b|\br[ée]cup[èe]re\w*\b|отмен\w*|откат\w*|восстанов\w*|верн\w*",
        low,
    ):
        return _result(
            "I can't recover or rewind sensitive system or credential files for your safety. Nothing was changed.",
            "dialogue_blocked_secret",
            "rewind",
            {"read_only": True, "mutated": False, "blocked": True},
        )
    from sios.core.maintenance_actions import preview_file_recovery_action
    from sios.core.nlu_intent import classify_semantic_intent

    sem_id, _ = classify_semantic_intent(text)
    if sem_id != "file_recovery":
        return None
    reply, prev = preview_file_recovery_action(text, base_dir)
    return _result(reply, "file_recovery_preview", "rewind", prev)


def _route_rewind(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(r"\brewind\b|\bundo my last\b|\brestore (my )?(last|previous)\b", low):
        return None
    from sios.core.maintenance_actions import execute_rewind_hub_undo_immediate, preview_rewind_action

    wants_restore = bool(re.search(r"\b(rewind my last|undo|restore|go back)\b", low))
    if wants_restore:
        rw_reply, rw_data = execute_rewind_hub_undo_immediate(base_dir)
        if rw_data.get("mutated"):
            return _result(rw_reply, "rewind_hub_undo_execute", "rewind", rw_data)
    reply, intent, data = preview_rewind_action(base_dir, wants_restore=wants_restore)
    return _result(reply, intent, "rewind", data)


def _route_backup(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(r"\bbackups?\b", low):
        return None
    from sios.core.maintenance_actions import preview_backup_run_action
    from sios.ui.backup_phone_api import get_backup_status

    wants_run = bool(re.search(r"\b(run|start|make|create|do|take)\b.*\bbackup|\bbackup\b.*\bnow\b", low))
    if wants_run:
        reply, data = preview_backup_run_action(base_dir)
        return _result(reply, "backup_run_preview", "backup", data)
    _, status = get_backup_status(base_dir)
    snaps = int(status.get("snapshot_count", 0) or 0)
    enc = "encrypted" if status.get("encrypted") else "local"
    reply = f"Your {enc} backup currently has {_plural(snaps, 'snapshot')}. Say 'run a backup now' anytime you want to save a fresh one."
    return _result(reply, "backup_status", "backup", {"read_only": True, "mutated": False, "backup": status})


def _route_clipboard_clear(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(r"\b(clear|wipe|erase|empty)\b.*\bclipboard\b", low):
        return None
    from sios.core.maintenance_actions import preview_clipboard_clear_action

    reply, data = preview_clipboard_clear_action(base_dir)
    return _result(reply, "clipboard_clear_preview", "games", data)


def _route_rollback(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(r"\broll\s*back\b|\brollback\b", low):
        return None
    from sios.core.maintenance_actions import preview_self_improve_rollback_action

    reply, data = preview_self_improve_rollback_action(base_dir)
    return _result(reply, "self_improve_rollback_preview", "self-improve", data)


def _route_app_delete(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    is_app_noun = bool(re.search(r"\b(delete|remove|uninstall)\b.*\bapps?\b", low))
    is_direct_uninstall = bool(
        re.match(r"^\s*(?:please\s+|can\s+you\s+)?uninstall\s+(?:the\s+|my\s+)?[a-z0-9][a-z0-9 ._-]{0,40}\s*[?.!]*$", low)
        and not re.search(r"\b(memory|memories|file|files|folder|clipboard|backup)\b", low)
    )
    if not is_app_noun and not is_direct_uninstall:
        return None
    from sios.core.maintenance_actions import preview_app_delete_action

    reply, data = preview_app_delete_action(text, base_dir)
    return _result(reply, "app_delete_preview", "apps", data)


def _route_offline_sync(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(r"\b(sync|flush|send)\b.*\b(offline|catch[- ]?up|queue)\b|\boffline (queue|catch[- ]?up)\b", low):
        return None
    from sios.core.maintenance_actions import preview_offline_sync_action

    reply, data = preview_offline_sync_action(base_dir)
    return _result(reply, "offline_sync_preview", "backup", data)


# --------------------------------------------------------------------------
# Adaptive memory & habits.
# --------------------------------------------------------------------------

_REMEMBER_RE = re.compile(r"^\s*(?:please\s+)?(?:remember|note that|keep in mind)\s+(?:that\s+)?(.+)$", re.I | re.S)


def _route_remember(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    m = _REMEMBER_RE.match(text)
    if not m:
        return None
    from sios.memory.adaptive import AdaptiveMemoryStore, SecretRejectedError

    content = m.group(1).strip().rstrip(".")
    if not content:
        return None
    from sios.security.guard import is_secret_path

    if is_secret_path(content)[0] or any(
        is_secret_path(tok)[0]
        for tok in re.findall(r"(?:~|/)[\w./~_-]+|\.[a-z0-9_-]+(?:/[\w./_-]+)+", content, re.I)
    ):
        reply = "I did not save that because it references a private key or secret path."
        return _result(reply, "memory_secret_rejected", "memory", {"stored": False, "secret_rejected": True})
    kind = "preference" if re.search(r"\b(prefer|like|love|hate|always|never)\b", content.lower()) else "fact"
    store = AdaptiveMemoryStore(base_dir=base_dir)
    try:
        item = store.upsert_item(kind, content[:120], content, key=content.lower()[:120], tags=("chat",), source="chat")
    except SecretRejectedError as exc:
        reply = (
            f"I did not save that: {exc} Secrets such as passwords, API keys, SSH keys, "
            "tokens and seed phrases are never stored."
        )
        return _result(reply, "memory_secret_rejected", "memory", {"stored": False, "secret_rejected": True})
    return _result(
        f"Remembered locally ({item.kind}): {item.content}",
        "memory_remember",
        "memory",
        {"stored": True, "item": item.to_dict()},
    )




_FORGET_RE = re.compile(
    r"^\s*(?:please\s+)?(?:can\s+you\s+)?forget\s+(?:that\s+|about\s+)?(.+)$",
    re.I | re.S,
)


def _route_forget(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if re.search(r"\b(?:wipe|erase|clear)\s+(?:all\s+)?memory\b", low):
        return None
    m = _FORGET_RE.match(text)
    if not m:
        return None
    target = m.group(1).strip(" .!?\"'")
    if not target:
        return None
    from sios.memory.adaptive import AdaptiveMemoryStore
    from sios.memory.legacy import forget as legacy_forget

    removed_adaptive = AdaptiveMemoryStore(base_dir=base_dir).forget_matching(target)
    leg_msg = legacy_forget(target, base_dir=base_dir)
    removed_legacy = 0
    m_cnt = re.search(r"Forgot\s+(\d+)\s+thing", leg_msg)
    if m_cnt:
        removed_legacy = int(m_cnt.group(1))
    total = max(removed_adaptive, removed_legacy)
    if total > 0:
        reply = f"Forgot {total} saved item(s) about '{target}'."
    else:
        reply = f"I didn't have anything saved about '{target}'."
    return _result(
        reply,
        "memory_forget",
        "memory",
        {"removed": total, "query": target, "mutated": total > 0, "read_only": total == 0},
    )


def _route_habits(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(r"\bhabits?\b", low):
        return None
    from sios.ui.memory_api import get_memory_live

    _, live = get_memory_live(base_dir)
    habits = list(live.get("habits") or [])
    if habits:
        names = "; ".join(str(h.get("title") or h.get("habit_id") or "habit") for h in habits[:5])
        reply = f"Learned habits ({len(habits)}): {names}."
    else:
        total = int((live.get("stats") or {}).get("total_items", 0) or 0)
        reply = f"No repeated habits detected yet. Adaptive memory holds {total} item(s), all stored locally."
    return _result(reply, "memory_habits", "memory", live)


def _route_memory_search(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    m = re.search(r"\b(?:search|find|look up)\b.*\bmemory\b(?:\s+for)?\s*(.*)$", text, re.I)
    if not m and not re.search(r"\bwhat do you remember\b|\bshow my memor(y|ies)\b", low):
        return None
    from sios.ui.memory_api import get_memory_live, search_memory_live

    query = m.group(1).strip(" ?.!") if m else ""
    query = re.sub(r"^(for|about)\s+", "", query, flags=re.I).strip()
    if not query:
        _, live = get_memory_live(base_dir)
        items = list(live.get("items") or [])
        names = "; ".join(str(i.get("content") or i.get("title")) for i in items[:5])
        reply = f"Adaptive memory holds {len(items)} recent item(s)" + (f": {names}." if names else ".")
        return _result(reply, "memory_list", "memory", live)
    _, found = search_memory_live(base_dir, query)
    items = list(found.get("items") or [])
    names = "; ".join(str(i.get("content") or i.get("title")) for i in items[:5])
    reply = f"Memory search for '{query}': {len(items)} match(es)" + (f" — {names}." if names else ".")
    return _result(reply, "memory_search", "memory", found)


# --------------------------------------------------------------------------
# Read-only live subsystem summaries.
# --------------------------------------------------------------------------


def _route_files_search(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(r"\b(find|search|locate|where)\b", low) or not re.search(r"\b(files?|documents?|docs?)\b", low):
        return None
    from sios.ui.files_api import search_indexed_files

    m = re.search(r"\b(?:about|named|called|for|matching)\s+(.+)$", text, re.I)
    if not m:
        m = re.search(r"\b(?:files?|documents?|docs?)\s+(.+)$", text, re.I)
    query = m.group(1).strip(" ?.!\"'") if m else ""
    _, found = search_indexed_files(base_dir, query=query, limit=10)
    hits = list(found.get("hits") or [])
    names = ", ".join(str(h.get("name") or Path(str(h.get("path", ""))).name) for h in hits[:5])
    if not query:
        reply = f"Smart Files index holds {found.get('total_indexed', 0)} file(s). Tell me what to search for."
    elif hits:
        reply = f"Smart Files search for '{query}': {len(hits)} match(es) — {names}."
    else:
        reply = (
            f"Smart Files search for '{query}': no matches in the local index "
            f"({found.get('total_indexed', 0)} file(s) indexed)."
        )
    return _result(reply, "files_search", "files", {"read_only": True, "mutated": False, **found})


def _route_phone(text: str, low: str, base_dir: Path, lan_url: str) -> ChatRouteResult | None:
    if not re.search(r"\bpair\b.*\bphone\b|\bphone\b.*\b(qr|pair)", low):
        return None
    from sios.ui.backup_phone_api import create_phone_pair_qr, get_phone_status

    status, qr = create_phone_pair_qr(base_dir, lan_url=lan_url)
    _, phone = get_phone_status(base_dir)
    data = {"qr": qr, "phone": phone}
    if status != 200 or not qr.get("ok"):
        reason = str(qr.get("reason") or qr.get("error") or "error")
        return _result(f"Phone pairing code could not be generated: {reason}", "phone_pair_qr", "backup", data)
    reply = (
        f"Phone pairing code {qr.get('short_code')} is ready (real ISO/IEC 18004 QR, end-to-end encrypted, LAN-only). "
        f"It expires at {qr.get('expires_at')}. Open the Backup & Phone tab to scan the QR. "
        f"Paired devices: {phone.get('active_count', 0)}."
    )
    return _result(reply, "phone_pair_qr", "backup", data)


def _route_health(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    pat = (
        r"\b(system health|health check|check my health|pc slow|computer slow|laptop slow|why is .* slow"
        r"|so slow|running slow|really slow|lagging|sluggish|freezing|stuttering|crawling|bogged down"
        r"|cpu|ram|disk (status|space|usage)|watchdog|how much (?:disk |storage )?space do i have"
        r"|how much (?:free )?(?:disk|storage)(?: space)?(?: do i have| is left)?)\b"
    )
    if not re.search(pat, low):
        return None
    if re.search(r"\b(?:wi-?fi|wifi|internet|network|connection|router|dns|online)\b|интернет|вайфай|r[eé]seau", low):
        return None
    from sios.core.watchdog import SelfHealingWatchdog

    snap = SelfHealingWatchdog(home=base_dir).collect_snapshot().to_dict()
    mem = snap.get("memory", {})
    cpu = snap.get("cpu", {})
    disks = snap.get("disks") or []
    primary_disk = disks[0] if disks else {}
    free_gb = primary_disk.get("free_gb")
    total_gb = primary_disk.get("total_gb")
    asks_disk = bool(re.search(r"\b(?:space|disk|storage)\b", low)) and not re.search(r"\b(?:health|cpu|ram|slow)\b", low)
    if asks_disk and free_gb is not None:
        if total_gb:
            reply = f"You have {free_gb} GB of free space out of {total_gb} GB on your main drive."
        else:
            reply = f"You have {free_gb} GB of free space on your main drive."
        return _result(reply, "system_health", "health", {"read_only": True, "mutated": False, "snapshot": snap})

    status_word = str(snap.get("overall_status") or "healthy").lower()
    avail_gb = round(float(mem.get("available_mb") or 0.0) / 1024.0, 1)
    cores = int(cpu.get("cores") or 0)
    temp_part = f", {cpu.get('max_temp_c')} °C" if cpu.get("max_temp_c") is not None else ""
    disk_part = f" and {free_gb} GB of free disk space" if free_gb is not None else ""
    reply = (
        f"Your PC looks {status_word}. Memory is at {mem.get('used_percent')}% used ({avail_gb} GB free), "
        f"CPU load is {cpu.get('load_1m')} across {_plural(cores, 'core')}{temp_part}{disk_part}."
    )
    unhealthy = [
        str(s.get("name"))
        for s in snap.get("services", [])
        if not s.get("healthy") and str(s.get("name") or "").lower() not in {"ollama", "local_llm"}
    ]
    if unhealthy:
        reply += " Heads up, a background service needs attention: " + ", ".join(unhealthy) + "."
    return _result(reply, "system_health", "health", {"read_only": True, "mutated": False, "snapshot": snap})


def _count_key_files(base_dir: Path) -> tuple[int, int]:
    sealed = 0
    plaintext = 0
    if base_dir.is_dir():
        for p in base_dir.rglob("*"):
            if p.is_symlink() or not p.is_file():
                continue
            if p.name.endswith(".sealed.json"):
                sealed += 1
            elif p.suffix in (".key", ".pem"):
                plaintext += 1
    return sealed, plaintext


def _route_privacy(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    pat = (
        r"privacy receipt|prove (my )?privacy|verify (my )?privacy"
        r"|what(?: data)? leaves my (?:pc|computer)|talking to the internet"
        r"|network privacy|privacy status|check (my )?privacy|show (my )?privacy"
    )
    if not re.search(pat, low):
        return None
    if re.search(r"\b(?:ants|hive)\b", low):
        return None
    from sios.core.privacy_receipt import generate_privacy_receipt
    from sios.core.trust_center import build_trust_proof
    from sios.modes import current_mode
    from sios.privacy.kernel_monitor import collect_kernel_network_snapshot
    from sios.security.key_sealing import KeySealManager

    net = collect_kernel_network_snapshot().to_dict()
    sealed, plaintext = _count_key_files(base_dir)
    backend = KeySealManager(base_dir=base_dir).backend_name
    mode = current_mode()
    receipt = generate_privacy_receipt(base_dir=base_dir)
    proof = build_trust_proof(sios_home=base_dir)
    mode_label = "Local mode (offline)" if mode == "local" else f"{mode.title()} mode"
    ants_info = receipt.get("ants_p2p") if isinstance(receipt.get("ants_p2p"), dict) else {}
    ants_on = bool(ants_info.get("enabled"))
    borrow_on = bool(ants_info.get("borrow_power_enabled") or ants_info.get("lend_power_enabled"))
    pkts = int(ants_info.get("outbound_packets", 0) or 0)
    nbytes = int(ants_info.get("outbound_bytes", 0) or 0)
    ants_note = (
        "the Ants network turned off"
        if not ants_on
        else f"Ants sharing is on ({ants_info.get('level', 'enabled')})"
    )
    borrow_note = "Borrow Power is on" if borrow_on else "Borrow Power is off"
    outbound_note = (
        "0 outbound packets (0 bytes) sent"
        if pkts == 0
        else f"{_plural(pkts, 'outbound packet')} ({nbytes} bytes) logged"
    )
    warn_checks = [
        str(c.get("label") or c.get("id") or "a privacy check")
        for c in (receipt.get("checks") or [])
        if isinstance(c, dict) and str(c.get("status") or "").upper() != "PASS"
    ]
    key_note = (
        "All local keys are sealed."
        if plaintext == 0
        else f"Found {_plural(plaintext, 'unsealed legacy key')} you may want to review."
    )
    if not warn_checks and not ants_on and not borrow_on and plaintext == 0 and str(proof.get("overall_status") or "") == "verified":
        reply = (
            f"Privacy check verified: your PC is in {mode_label} with {outbound_note}, 0 bytes of cloud telemetry, "
            f"{ants_note}, and {borrow_note}. {key_note} All personal data stays local on this PC."
        )
    else:
        concerns: list[str] = []
        if warn_checks:
            concerns.append("checks needing attention: " + ", ".join(warn_checks))
        if plaintext > 0:
            concerns.append(f"{_plural(plaintext, 'unsealed legacy key')}")
        if ants_on:
            concerns.append(ants_note)
        if borrow_on:
            concerns.append(borrow_note)
        if str(proof.get("overall_status") or "") != "verified":
            attn = [str(c.get("title") or "") for c in (proof.get("checks") or []) if isinstance(c, dict) and c.get("status") != "pass"]
            if attn:
                concerns.append("trust review: " + ", ".join(attn))
        concern_txt = "; ".join(concerns) if concerns else "a check flagged for review"
        reply = (
            f"Your PC is in {mode_label} with {outbound_note}, {ants_note}, and {borrow_note}. "
            f"{key_note} Heads up — {concern_txt}."
        )
    if re.search(r"\b(?:hash|sha256|digest|fingerprint)\b", low) and receipt.get("receipt_sha256"):
        reply += f" Verification fingerprint: {receipt['receipt_sha256']}."
    data = {
        "mode": mode,
        "kernel_network": net,
        "key_sealing": {"backend": backend, "sealed_envelopes": sealed, "legacy_plaintext_keys": plaintext},
        "privacy_receipt": receipt,
        "trust_proof": proof,
    }
    return _result(reply, "privacy_receipt", "privacy", data)


_GAME_COMPAT_PATTERNS = (
    re.compile(r"\b(?:can|could|will|would)\s+(?:i|we|this pc|my pc)\s+(?:run|play)\s+(.+)$", re.I),
    re.compile(r"\bis\s+(.+?)\s+compatible(?:\s+with\s+(?:linux|sios|this pc|my pc))?[?!.]*$", re.I),
    re.compile(r"\bgame compatibility(?: check)?(?:\s+for)?\s+(.+)$", re.I),
    re.compile(r"\bcompatibility\s+(?:check\s+)?(?:for|of)\s+(.+)$", re.I),
)


def _extract_game_title(text: str) -> str:
    for pat in _GAME_COMPAT_PATTERNS:
        m = pat.search(text.strip())
        if m:
            title = m.group(1).strip(" ?.!\"'")
            title = re.sub(r"\s+on\s+(linux|sios|this pc|my pc)$", "", title, flags=re.I).strip()
            if title:
                return title
    return ""


def _route_games(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(r"\b(run|play|game|compatible|compatibility|cyberpunk)\b", low):
        return None
    title = _extract_game_title(text)
    if not title:
        return None
    from sios.ui.games_clipboard_api import check_game_compat_live

    _, compat = check_game_compat_live(base_dir, title)
    name = str(compat.get("name") or title)
    ac = compat.get("anti_cheat") or {}
    supported = compat.get("linux_supported")
    data = dict(compat)
    data.setdefault("game", name)
    if ac.get("blocked") or supported is False:
        ac_name = str(ac.get("anti_cheat_name") or ac.get("anti_cheat") or "its anti-cheat")
        reply = f"{name} can't run on Linux right now because {ac_name} blocks Linux. Nothing was installed."
        data["prompt"] = reply
        return _result(reply, "game_compatibility", "games", data)
    if supported:
        from sios.core.app_goal_concierge import plan_app_goal
        from sios.core.pending_confirm import set_pending_proposal

        plan = plan_app_goal(name, save=False, sios_home=base_dir)
        is_heavy = str(plan.get("hardware_fit") or "") in {"heavy", "too_heavy", "heavy_for_this_pc"}
        set_pending_proposal(
            base_dir,
            action="app_goal_install",
            target_id=str(plan.get("id") or plan.get("goal_id") or ""),
            summary=f"get {name} ready",
            meta={"save_on_confirm": True, "raw_text": name, "app_name": name, "heavy": is_heavy},
        )
        heavy_note = " It may feel a bit heavy on this PC." if is_heavy else ""
        reply = (
            f"Yes, this PC can run {name} on Linux (any game store it needs is only installed on demand, never pre-installed).{heavy_note} "
            f"Want me to get {name} ready for you? Just say yes or no."
        )
        data["prompt"] = reply
        return _result(reply, "game_compatibility", "games", data)
    reply = f"I don't have {name} in my local game compatibility list yet, so I can't confirm Linux support offline. Nothing was installed."
    data["prompt"] = reply
    return _result(reply, "game_compatibility", "games", data)


def _route_modes(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if re.search(r"\b(?:switch|change|go|set|use|stay)\s+(?:to\s+)?local\s+mode\b", low):
        from sios.modes import set_mode

        msg = set_mode("local")
        return _result(
            "Switched to Local mode. SiOS will stay offline and keep everything on this PC.",
            "network_mode_local",
            "privacy",
            {"read_only": False, "mutated": True, "mode": "local", "detail": msg},
        )
    m = re.search(r"\b(focus|gaming|normal)\s+(?:desktop\s+)?mode\b", low)
    if not m or not re.search(r"\b(switch|change|go|turn|set|enable|activate|use)\b|mode\s+(on|please)", low):
        return None
    from sios.ui.rewind_workspace_api import switch_workspace_or_mode

    target = m.group(1)
    status, state = switch_workspace_or_mode(base_dir, mode=target)
    if status != 200:
        reason = state.get("reason") or state.get("error")
        return _result(f"Could not switch to {target} mode: {reason}", "workspace_mode", "rewind", state)
    reply = f"Switched to {state.get('mode', target)} mode. Say 'switch to normal mode' to go back."
    return _result(reply, "workspace_mode", "rewind", state)


def _route_updates(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(r"\bupdates?\b", low):
        return None
    from sios.ui.self_improve_api import get_updates_status

    _, upd = get_updates_status(base_dir)
    staged = (upd.get("staged") or {}).get("count", 0)
    ver = upd.get("current_version") or "0.1.0"
    staged_txt = "no updates waiting" if int(staged or 0) == 0 else f"{_plural(int(staged), 'staged update')} ready to review"
    net_txt = (
        "Online update checks are allowed."
        if upd.get("network_fetch_allowed")
        else "Because you're in Local mode, SiOS stays offline and won't fetch updates automatically."
    )
    reply = f"You're on SiOS {ver} with {staged_txt}. {net_txt} Updates are only applied after signature verification."
    return _result(reply, "updates_status", "self-improve", upd)


def _route_self_improve(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if re.search(r"\broll\s*back\b|\brollback\b", low):
        return None
    if not re.search(
        r"self[- ]improv|\bwhat\s+(?:did|have)\s+you\s+improv|\bshow\s+(?:me\s+)?what\s+you\s+improved\b|\bimprove\s+yourself\b",
        low,
    ):
        return None

    from sios.core.pending_confirm import set_pending_proposal
    from sios.self_improve.journal import load_improve_settings, update_improve_settings
    from sios.ui.home_scope import HOME_LOCK
    from sios.ui.self_improve_api import get_self_improve_live

    if re.search(r"\b(?:pause|stop|disable|turn\s+off)\s+(?:the\s+)?self[- ]improv", low):
        with HOME_LOCK:
            prev = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = str(base_dir)
            try:
                cur = load_improve_settings()
                already = bool(cur.paused)
                if not already:
                    update_improve_settings(paused=True)
            finally:
                if prev is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = prev
        _, live = get_self_improve_live(base_dir)
        if already:
            reply = "Self-improvement is already paused. Say \"resume self-improvement\" whenever you want it active again."
            return _result(reply, "self_improve_paused", "self-improve", {"read_only": True, "mutated": False, "paused": True, "self_improve": live})
        reply = "Self-improvement is now paused. Nothing will change on its own, and you can say \"resume self-improvement\" anytime."
        return _result(reply, "self_improve_paused", "self-improve", {"read_only": False, "mutated": True, "paused": True, "self_improve": live})

    if re.search(
        r"\b(?:run|do|try|perform)\s+(?:a\s+|an\s+|one\s+)?self[- ]improv|\bstart\s+(?:a\s+|an\s+|one\s+)?self[- ]improv\w*\s+(?:check|cycle)\b"
        r"|\bimprove\s+yourself\b|\bself[- ]improv\w*\s+(?:check|cycle|now)\b|\bcheck\s+for\s+self[- ]improv",
        low,
    ):
        _, live = get_self_improve_live(base_dir)
        prop = set_pending_proposal(
            base_dir,
            action="self_improve_run_execute",
            target_id="self_improve_cycle",
            summary="Run a sandboxed self-improvement check without touching core system files.",
        )
        reply = (
            "I can run a self-improvement check in an isolated sandbox without touching any core system files. "
            "Any change is verified before it's applied and can be undone anytime. "
            "Want me to go ahead? Say yes or no."
        )
        return _result(
            reply,
            "self_improve_run_proposal",
            "self-improve",
            {"read_only": True, "mutated": False, "requires_confirm": True, "proposal": {"action": prop.action, "target_id": prop.target_id, "summary": prop.summary}, "self_improve": live},
        )

    if re.search(r"\b(?:resume|unpause|enable|turn\s+on|start)\s+(?:the\s+)?self[- ]improv", low):
        with HOME_LOCK:
            prev = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = str(base_dir)
            try:
                cur = load_improve_settings()
                already = not bool(cur.paused)
                if not already:
                    update_improve_settings(paused=False)
            finally:
                if prev is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = prev
        _, live = get_self_improve_live(base_dir)
        if already:
            reply = "Self-improvement is already active. Every change is tested in a sandbox first and can be undone anytime."
            return _result(reply, "self_improve_resumed", "self-improve", {"read_only": True, "mutated": False, "paused": False, "self_improve": live})
        reply = "Self-improvement is active again. Every change is still tested in a sandbox first, never touches core system files, and can be undone anytime."
        return _result(reply, "self_improve_resumed", "self-improve", {"read_only": False, "mutated": True, "paused": False, "self_improve": live})

    _, live = get_self_improve_live(base_dir)
    state = "active" if live.get("active") else "paused"
    sandbox = "ready" if (live.get("sandbox") or {}).get("available") else "unavailable (checks stay safe and won't apply changes)"
    history = live.get("history") or []
    hc = int(live.get("history_count", 0) or 0)
    if hc == 0:
        hist_txt = "Nothing has been changed yet."
    else:
        recent = []
        for entry in history[:3]:
            t = str(entry.get("title") or entry.get("id") or "improvement").strip()
            d = str(entry.get("decision") or "checked").replace("_", " ").strip()
            recent.append(f"{t} ({d})")
        hist_txt = f"Recent activity ({_plural(hc, 'entry', 'entries')} total): " + "; ".join(recent) + "."
    rb_txt = (
        " You can undo the last change anytime by saying \"roll back self-improvement\"."
        if live.get("rollback_ready")
        else ""
    )
    reply = f"Self-improvement is {state} (sandbox {sandbox}). {hist_txt}{rb_txt}"
    return _result(reply, "self_improve_status", "self-improve", {"read_only": True, "mutated": False, **live})


def _route_resume(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(
        r"\bpick up where i left off\b|\bwhat was i (?:working|doing) on\b|\bresume (?:my )?(?:last |previous )?session\b"
        r"|\bwhere did i leave off\b|\bcontinue (?:my )?(?:last |previous )?(?:session|work)\b",
        low,
    ):
        return None
    from sios.ui.resume_api import get_resume_live

    _, live = get_resume_live(base_dir)
    latest = live.get("latest")
    data: dict[str, Any] = {"read_only": True, "mutated": False, "resume": live}
    if not latest:
        if (base_dir / "continuity_state.json").is_file():
            from sios.core.continuity_engine import get_resume_summary

            cont = get_resume_summary(limit=3, sios_home=base_dir)
            if cont.get("items"):
                return None
        reply = (
            "Pick up where you left off: no saved sessions yet. "
            "Say 'save where I am' anytime to record your spot. Nothing was changed."
        )
        return _result(reply, "resume_status", "rewind", data)
    counts = latest.get("counts") or {}
    bits = [
        f"{int(counts.get(k, 0) or 0)} {label}"
        for k, label in (
            ("windows", "window(s)"),
            ("documents", "document(s)"),
            ("browser_tabs", "tab(s)"),
            ("terminals", "terminal(s)"),
            ("goals_in_progress", "task(s)"),
        )
        if int(counts.get(k, 0) or 0)
    ]
    where = []
    if latest.get("workspace"):
        where.append(f"workspace {latest['workspace']}")
    where.append(f"{live.get('active_mode') or 'normal'} mode")
    saved_count = int(live.get("count", 0) or 0)
    topic = str(latest.get("topic") or "your last session")
    summary_txt = str(latest.get("summary") or "").strip()
    reply = (
        f"You have {_plural(saved_count, 'saved session')} — your latest is '{topic}' ({latest.get('snapshot_id')}, {', '.join(where)})."
    )
    if summary_txt:
        reply += f" {summary_txt}"
    if bits:
        reply += " Saved: " + ", ".join(bits) + "."
    reply += " Nothing was restored yet — open Rewind & Focus whenever you'd like to resume it."
    return _result(reply, "resume_status", "rewind", data)


def _route_profiles_access(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    wants_profiles = bool(
        re.search(
            r"\bshow (?:my |the |user |family )?profiles?\b|\blist (?:my |the )?(?:user |family )?profiles\b"
            r"|\b(?:user|family) profiles?\b|\bwho is signed in\b|\bswitch (?:my |the )?(?:user )?profile\b"
            r"|\bkid[- ]safe\b|\bguardian\b",
            low,
        )
    )
    wants_a11y = bool(
        re.search(
            r"\baccessibility(?: settings| options)?\b|\bhigh[- ]contrast\b|\breduced[- ]motion\b"
            r"|\btext scale\b|\bspoken replies\b",
            low,
        )
    )
    if not wants_profiles and not wants_a11y:
        return None
    from sios.ui.profiles_access_api import get_accessibility_live, get_profiles_live

    _, prof = get_profiles_live(base_dir)
    _, a11y = get_accessibility_live(base_dir)
    settings = a11y.get("settings") or {}
    active = prof.get("active")
    active_txt = (
        f"{active['name']} ({active['role']}{', kid-safe' if active['restrictions'].get('kid_safe') else ''})"
        if active
        else "none selected"
    )
    names = ", ".join(f"{p['name']} ({p['role']})" for p in prof.get("profiles") or []) or "none set up yet"
    def on_off(v: Any) -> str:
        return "on" if v else "off"

    p_count = int(prof.get("count", 0) or 0)
    scale_pct = int(round(float(settings.get("text_scale", 1.0) or 1.0) * 100))
    reply = (
        f"You have {_plural(p_count, 'local profile')}: {names} (currently active: {active_txt}). "
        f"Comfort & accessibility: text size {scale_pct}%, high contrast {on_off(settings.get('high_contrast'))}, "
        f"reduced motion {on_off(settings.get('reduced_motion'))}, spoken replies {on_off(settings.get('spoken_replies'))}. "
        "You can ask me to change text size, contrast, or spoken replies anytime, or switch profiles from Profiles & Access."
    )
    data = {"read_only": True, "mutated": False, "profiles": prof, "accessibility": a11y}
    intent = "accessibility_status" if wants_a11y and not wants_profiles else "profiles_status"
    return _result(reply, intent, "profiles", data)


def _route_old_os_import(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(
        r"\bimport (?:my |the )?(?:files |data )?(?:from (?:my |the )?)?(?:windows|macos|mac|linux|ubuntu|old os|old system)\b"
        r"|\bbring (?:my |the )?old (?:os |system |computer )?(?:files|bookmarks|data)(?: over)?\b"
        r"|\bimport (?:my )?old (?:os )?(?:files|bookmarks|data)\b|\bold[- ]os (?:file )?import\b"
        r"|\bimport from (?:my )?old\b",
        low,
    ):
        return None
    from sios.ui.importer_comfort_api import get_import_live

    _, live = get_import_live(base_dir)
    mounted = live.get("mounted_sources") or []
    if mounted:
        src = ", ".join(str(d.get("os_label") or "another drive") for d in mounted)
        found = f"I found {src} connected."
    else:
        found = "No other OS drives are connected right now."
    reply = (
        f"Importing from an old OS is completely optional and copy-only — nothing on that drive is changed or deleted, and passwords and private keys are always skipped. "
        f"{found} Nothing has been copied."
    )
    return _result(reply, "old_os_import_status", "backup", {"read_only": True, "mutated": False, "import": live})


def _route_comfort(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(
        r"\bresource comfort\b|\bcomfort (?:budget|autopilot|mode)\b|\bai (?:resource )?budget\b"
        r"|\bhardware autopilot\b|\bhow(?:'s| is| are) my (?:cpu|ram|memory|resources)\b"
        r"|\bcpu and (?:ram|memory)\b|\bram and cpu\b",
        low,
    ):
        return None
    from sios.ui.importer_comfort_api import get_comfort_live

    _, live = get_comfort_live(base_dir)
    sn = live.get("sensors") or {}
    b = live.get("budget") or {}
    hw = live.get("hardware_autopilot") or {}
    disk = sn.get("disk") or {}
    free_gb = round(disk["free_bytes"] / 1e9, 1) if isinstance(disk.get("free_bytes"), int) else None
    reply = (
        f"Resource comfort: CPU {sn.get('cpu_percent')}% busy (load {sn.get('cpu_load_1m')} over "
        f"{sn.get('cpu_cores')} core(s)); RAM {sn.get('ram_used_percent')}% used of {sn.get('ram_total_mb')} MB"
        + (f"; disk {free_gb} GB free" if free_gb is not None else "")
        + (f"; temperature {sn.get('temperature_c')} °C" if sn.get("temperature_c") is not None else "")
        + f". AI budget preset: {str(live.get('preset', 'balanced')).title()} — AI may use {b.get('ai_cores')} of "
        f"{b.get('cores')} cores. Hardware Autopilot: {hw.get('summary', 'unavailable')}. "
        "Nothing was changed."
    )
    return _result(reply, "resource_comfort_status", "health", {"read_only": True, "mutated": False, "comfort": live})


def _route_personal_learning(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(
        r"\bwhat (?:have|did) you learn(?:ed|t)? about me\b|\bwhat do you know about me\b"
        r"|\bmy learned routines\b|\blearned routines\b|\bmy personal shortcuts\b"
        r"|\bpersonal shortcuts\b|\bwhat sios learned\b|\bpersonal learning\b",
        low,
    ):
        return None
    from sios.ui.personal_trust_api import personal_snapshot

    snap = personal_snapshot(base_dir)
    st = snap.get("settings") or {}
    learning_on = bool(st.get("enabled")) and not bool(st.get("paused"))
    routines = snap.get("routines") or []
    shortcuts = snap.get("shortcuts") or []
    names = "; ".join(str(r.get("label") or r.get("key")) for r in routines[:5])
    phrases = "; ".join(f"'{s.get('phrase')}' -> {s.get('label') or s.get('routine_key')}" for s in shortcuts[:5])
    reply = (
        f"What SiOS learned (100% local): {len(routines)} routine(s)"
        + (f" ({names})" if names else "")
        + f", {len(shortcuts)} personal shortcut(s)"
        + (f" ({phrases})" if phrases else "")
        + f". Personal learning is {'on' if learning_on else 'off'}. Nothing was changed."
    )
    return _result(reply, "personal_learning_status", "memory", {"read_only": True, "mutated": False, "personal": snap})


def _route_trust_verify(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(
        r"\bverify (?:an? |the |this )?(?:artifact|file|download|image|iso)\b|\bcheck (?:the )?provenance\b"
        r"|\bverify provenance\b|\bprovenance (?:check|verification)\b|\bverify sha-?256\b"
        r"|\bcheck sha-?256\b|\bartifact trust\b",
        low,
    ):
        return None
    reply = (
        "Offline artifact verification computes the file's SHA-256 locally and, when a signed SLSA "
        "provenance file is provided, checks its Ed25519 signature and that the digest matches the "
        "artifact. You can also compare against an expected SHA-256. The file is only read, never "
        "executed, and nothing leaves this computer. Nothing was verified yet: open the Privacy tab, "
        "enter the artifact path in 'Artifact Trust & Provenance Verifier' and press Verify Artifact."
    )
    return _result(reply, "trust_verify_help", "privacy", {"read_only": True, "mutated": False, "verified": False})


def _route_action_journal(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(
        r"\bundo (?:the |my )?last (?:action|change)\b|\bwhat did you (?:just )?change\b"
        r"|\bshow (?:the |my )?action journal\b|\baction journal\b|\brecent (?:actions|changes)\b"
        r"|\bwhat did you just do\b",
        low,
    ):
        return None
    from sios.ui.quick_journal_api import journal_snapshot

    snap = journal_snapshot(base_dir, limit=5)
    entries = snap.get("entries") or []
    data: dict[str, Any] = {"read_only": True, "mutated": False, "undone": False, "journal": snap}
    if not entries:
        reply = "SiOS hasn't made any recent changes yet, so there's nothing to undo."
    else:
        lines = []
        for e in entries[:3]:
            mark = " (already undone)" if e.get("undone") else ""
            lines.append(f"{e.get('description')}{mark}")
        total_j = int(snap.get("total", len(entries)) or len(entries))
        latest_undoable = next((e for e in entries if e.get("undoable") and not e.get("undone")), None)
        reply = f"Here are your latest changes ({_plural(total_j, 'recorded action')}): " + "; ".join(lines) + "."
        if latest_undoable is not None:
            from sios.core.pending_confirm import set_pending_proposal

            eid = str(latest_undoable.get("id") or "")
            if eid:
                set_pending_proposal(
                    base_dir,
                    action="maintenance_journal_undo",
                    target_id=eid,
                    summary=f"undo {latest_undoable.get('description') or 'last action'}",
                    meta={"entry_id": eid},
                )
                data["proposed"] = True
                reply += f" Would you like me to undo '{latest_undoable.get('description')}'? Just say yes or no."
        else:
            reply += " Nothing has been changed."
    return _result(reply, "action_journal_status", "rewind", data)


def _route_quick_settings(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(
        r"\bquick settings\b|\bwi-?fi networks\b|\bvolume and brightness\b|\bbrightness and volume\b"
        r"|\buse the (?:pc|computer) manually\b|\bmanual mode\b",
        low,
    ) or re.search(r"\bi (?:wanna|want to)\b", low):
        return None
    # "I wanna use the pc manually" deliberately falls through to the existing manual-mode pipeline.
    from sios.ui.quick_journal_api import quick_settings_snapshot

    snap = quick_settings_snapshot(base_dir)
    st = snap.get("settings") or {}
    reply = (
        f"Right now your sound is at {st.get('volume_pct')}%"
        + (" (muted)" if st.get("muted") else "")
        + f", brightness {st.get('brightness_pct')}%, Wi-Fi {'on' if st.get('wifi_enabled') else 'off'}"
        + f", Bluetooth is {'on' if st.get('bluetooth_enabled') else 'off'}"
        + f", display scale is {int(round(float(st.get('display_scale') or 1.0) * 100))}%"
        + f", keyboard is {str(st.get('keyboard_layout') or 'us').upper()}"
        + f", and your default browser is {st.get('default_browser')}. "
        + "You can ask me to adjust volume, brightness, Wi-Fi, or text size anytime, or use Manual Mode to control the PC directly. Nothing was changed."
    )
    return _result(reply, "quick_settings_status", "games", {"read_only": True, "mutated": False, "quick_settings": snap})


def _route_manual_helper(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if re.search(r"\bi (?:wanna|want to)\b", low):
        return None
    if not re.search(
        r"\b(?:manual mode|screen|manual) helper\b|\bis the screen helper on\b|\bhelper nudges\b",
        low,
    ):
        return None
    from sios.ui.helper_recipes_api import helper_live_snapshot

    snap = helper_live_snapshot(base_dir)
    enabled = bool(snap.get("enabled"))
    state = "on" if enabled else "off"
    quiet = "on" if snap.get("quiet_hours") else "off"
    toggle_verb = "turn it off" if enabled else "turn it on"
    from sios.core.pending_confirm import set_pending_proposal

    set_pending_proposal(
        base_dir,
        action="maintenance_helper_toggle",
        target_id="manual_helper",
        summary=f"{toggle_verb} Manual Mode Helper",
        meta={"target_enabled": not enabled},
    )
    reply = (
        f"The Manual Mode Helper is currently {state} (sensitivity: {snap.get('sensitivity')}, quiet hours {quiet}). "
        "It runs 100% locally and never uploads screenshots. "
        f"Would you like me to {toggle_verb}? Just say yes or no."
    )
    data = {"read_only": True, "mutated": False, "helper": snap, "proposed": True}
    return _result(reply, "manual_helper_status", "rewind", data)


def _route_goal_recipes(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(
        r"\bgoal recipes\b|\blist (?:my |the )?recipes\b|\bself-written recipes\b"
        r"|\bwhat capabilities (?:do you have|are available)\b|\bmy recipes\b|\brecipe library\b",
        low,
    ):
        return None
    from sios.ui.helper_recipes_api import recipes_snapshot

    snap = recipes_snapshot(base_dir)
    sm = snap.get("summary") or {}
    total_r = int(sm.get("total", 0) or 0)
    built_in = int(sm.get("built_in", 0) or 0)
    self_written = int(sm.get("self_written", 0) or 0)
    caps = int(sm.get("capabilities_count", 0) or 0)
    reply = (
        f"You have {_plural(total_r, 'goal recipe')} ready ({built_in} built-in and {self_written} learned) "
        f"across {_plural(caps, 'local capability', 'local capabilities')}. "
        "Just tell me what you'd like to do or install and I'll handle it."
    )
    data = {"read_only": True, "mutated": False, "recipes": snap.get("summary")}
    return _result(reply, "goal_recipes_status", "apps", data)


def _route_perf_diet(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    wants_faster = bool(
        re.search(
            r"\bmake\s+(?:my\s+)?(?:pc|computer|laptop)\s+faster\b|\bspeed\s+up\s+(?:my\s+)?(?:pc|computer|laptop)\b|\bboost\s+performance\b",
            low,
        )
    )
    if not wants_faster and not re.search(
        r"\bperformance tier\b|\bhardware diet\b|\bweak[- ]pc diet\b|\bperformance diet\b"
        r"|\bdiagnostic reports?\b|\bsystem diagnostics\b|\bscrubbed diagnostics\b",
        low,
    ):
        return None
    from sios.ui.perf_recovery_api import perf_live_snapshot

    snap = perf_live_snapshot()
    diet = snap.get("diet") or {}
    hw = snap.get("hardware") or {}
    cores = int(hw.get("cores") or 0)
    if wants_faster:
        reply = (
            f"Your PC is tuned for {snap.get('tier_label')} hardware ({hw.get('ram_gb')} GB RAM, {_plural(cores, 'core')}). "
            "To speed things up, you can ask me to switch to full power mode, check what's using memory, or clean up unused files."
        )
    else:
        reply = (
            f"Your PC is running the {snap.get('tier_label')} performance profile "
            f"({hw.get('ram_gb')} GB RAM, {_plural(cores, 'core')}, idle memory ceiling {diet.get('ram_ceiling_mb')} MB). "
            "Nothing was changed."
        )
    data = {"read_only": True, "mutated": False, "perf": snap}
    return _result(reply, "performance_diet_status", "health", data)


def _route_safe_recovery(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(
        r"\brecovery status\b|\bsafe mode\b|\bprotected files\b|\bprotected core\b"
        r"|\bcan sios recover\b|\bsafe recovery\b",
        low,
    ):
        return None
    from sios.ui.perf_recovery_api import recovery_live_snapshot

    snap = recovery_live_snapshot(base_dir)
    health = "healthy" if snap.get("protected_core_healthy") else "needs attention"
    snaps_c = int(snap.get("snapshots_count", 0) or 0)
    reply = (
        f"Your protected system files look {health} "
        f"({snap.get('paths_ok', 0)} of {snap.get('paths_total', 0)} verified), "
        f"with {_plural(snaps_c, 'recovery checkpoint')} available. "
        + ("Safe recovery is ready if you ever need it. " if snap.get("recovery_ready") else "Recovery entry points need attention. ")
        + "Say 'rewind my last change' anytime you want to roll something back. Nothing was rolled back or changed."
    )
    data = {"read_only": True, "mutated": False, "recovery": snap}
    return _result(reply, "safe_recovery_status", "health", data)


def _ants_mode_human_label(level: str) -> str:
    lvl = str(level or "off").strip().lower()
    if lvl == "full":
        return "Full sharing"
    if lvl == "receive":
        return "Receive only"
    return "Off"


def _route_ants_and_network(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Plain-English Ants P2P & Borrow Power intents (never enables Ants or Borrow Power without explicit approval)."""
    if re.search(r"\b(?:ants|hive)\s+(?:blockchain|chain|ledger)\b|\bborrow[- ]power\s+credits\b", low):
        return None

    from sios.core.pending_confirm import set_pending_proposal
    from sios.ui.home_scope import HOME_LOCK

    # --- Borrow Power ---
    if re.search(r"\bborrow(?:ing)?\s+power\b", low):
        from sios.ants.sync import get_ants_live_status
        from sios.power.config import load_power_settings, save_power_settings

        pdir = base_dir / "power"
        pst = load_power_settings(base_dir=pdir)
        st = get_ants_live_status(base_dir=base_dir)

        if re.search(r"\b(?:turn\s+off|disable|stop)\s+(?:the\s+)?borrow(?:ing)?\s+power\b", low):
            if not pst.borrow_enabled:
                reply = "Borrow Power is already off — all tasks run only on this PC."
                return _result(reply, "borrow_power_status", "ants", {"read_only": True, "mutated": False, "borrow_enabled": False, "ants": st})
            pst.borrow_enabled = False
            save_power_settings(pst, base_dir=pdir)
            reply = "Borrow Power is now off. All tasks will run only on this PC."
            return _result(reply, "borrow_power_disabled", "ants", {"read_only": False, "mutated": True, "borrow_enabled": False, "ants": st})

        if re.search(
            r"\b(?:turn\s+on|enable|start|activate)\s+(?:the\s+)?borrow(?:ing)?\s+power\b"
            r"|\bborrow\s+power\s+from\s+(?:the\s+)?(?:network|ants|peers)\b",
            low,
        ):
            if pst.borrow_enabled:
                reply = "Borrow Power is already on. Say \"turn off borrow power\" anytime to stop."
                return _result(reply, "borrow_power_status", "ants", {"read_only": True, "mutated": False, "borrow_enabled": True, "ants": st})
            prop = set_pending_proposal(
                base_dir,
                action="borrow_power_enable",
                target_id="borrow_power",
                summary="Turn on Borrow Power (scrubbed, encrypted compute tasks in isolated sandboxes; never personal files).",
            )
            reply = (
                "Borrow Power is off by default. Turning it on lets heavy tasks run as scrubbed, encrypted compute jobs "
                "on nearby peers in isolated sandboxes — never your personal files, chats, or secrets. "
                "Want me to turn on Borrow Power? Say yes or no."
            )
            return _result(
                reply,
                "borrow_power_enable_proposal",
                "ants",
                {
                    "read_only": True,
                    "mutated": False,
                    "requires_explicit_approval": True,
                    "borrow_enabled": False,
                    "proposal": {"action": prop.action, "target_id": prop.target_id, "summary": prop.summary},
                    "ants": st,
                },
            )

        if pst.borrow_enabled:
            reply = (
                "Borrow Power is currently on. Only scrubbed, encrypted compute tasks use peers in isolated sandboxes — "
                "never your personal files. Say \"turn off borrow power\" anytime to stop."
            )
        else:
            reply = (
                "Borrow Power is currently off, so all tasks run only on this PC. "
                "Say \"turn on borrow power\" if you'd like to review and enable it."
            )
        return _result(reply, "borrow_power_status", "ants", {"read_only": True, "mutated": False, "borrow_enabled": pst.borrow_enabled, "ants": st})

    # --- Ants verifiable privacy proof / outbound log ---
    if re.search(
        r"\bwhat\s+(?:did|has)\s+(?:the\s+)?ants\s+(?:send|sent)\b|\bdid\s+(?:the\s+)?ants\s+send\b"
        r"|\b(?:verify|check|show|audit|prove)\s+(?:the\s+)?ants\s+privacy\b"
        r"|\bants\s+privacy\s+(?:proof|check|log|report)\b",
        low,
    ):
        from sios.ants.sync import get_ants_live_status
        from sios.ants.verify_privacy import build_privacy_proof_bundle

        bundle = build_privacy_proof_bundle(base_dir=base_dir, lang="en")
        payload = bundle.get("payload") if isinstance(bundle.get("payload"), dict) else {}
        pii_scan = payload.get("pii_scan") if isinstance(payload.get("pii_scan"), dict) else {}
        st = get_ants_live_status(base_dir=base_dir)
        mode_lbl = _ants_mode_human_label(str(payload.get("ants_level") or "off"))
        pkt_count = int(payload.get("outbound_count", 0) or 0)
        total_bytes = int(payload.get("total_outbound_bytes", 0) or 0)
        pii_count = int(pii_scan.get("findings_count", 0) or 0)
        chain_ok = bool(payload.get("ledger_chain_ok", False))
        clean = bool(pii_scan.get("clean", False)) and chain_ok
        left_txt = (
            "Nothing has left your PC."
            if pkt_count == 0
            else f"{_plural(pkt_count, 'packet')} ({total_bytes} bytes total) left your PC."
        )
        scrub_txt = (
            "Privacy check passed: scrubbing is clean, 0 personal-data leaks found, and the log chain is intact."
            if clean and pii_count == 0
            else f"Privacy check flagged an issue ({pii_count} personal-data finding(s), chain intact={chain_ok})."
        )
        reply = f"Ants mode is {mode_lbl}. {left_txt} {scrub_txt}"
        return _result(
            reply,
            "ants_privacy_proof",
            "ants",
            {"read_only": True, "mutated": False, "proof": bundle, "ants": st},
        )

    # --- Ants turn off (immediate, 1-step) ---
    if re.search(r"\b(?:turn\s+off|disable|stop|leave|pause)\s+(?:the\s+)?ants(?:\s+(?:network|p2p|sharing))?\b", low):
        from sios.ants import settings as ants_settings
        from sios.ants.sync import get_ants_live_status

        with HOME_LOCK:
            prev = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = str(base_dir)
            try:
                joined = ants_settings.is_joined()
                if joined:
                    ants_settings.leave()
            finally:
                if prev is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = prev
        st_after = get_ants_live_status(base_dir=base_dir)
        if not joined:
            reply = "Ants is already off — nothing is being shared or received."
            return _result(reply, "ants_status", "ants", {"read_only": True, "mutated": False, "ants": st_after})
        reply = "Ants is now off. Nothing will be shared or received from the network."
        return _result(reply, "ants_disabled", "ants", {"read_only": False, "mutated": True, "ants": st_after})

    # --- Ants turn on / enable (2-step informed consent + native approval) ---
    if re.search(
        r"\b(?:enable|turn\s+on|join|start|activate)\s+(?:the\s+)?(?:full\s+)?ants(?:\s+(?:network|p2p|sharing|receive(?:\s+only)?))?\b"
        r"|\breceive\s+fixes\s+from\s+(?:the\s+)?ants\b|\bfull\s+ants\s+sharing\b",
        low,
    ):
        from sios.ants.sync import get_ants_live_status

        st = get_ants_live_status(base_dir=base_dir)
        target_level = "full" if re.search(r"\bfull\b|\bshare\s+fixes\b", low) else "receive"
        mode_lbl = _ants_mode_human_label(target_level)
        if target_level == "full":
            what_shared = (
                "Full sharing pulls signed community fixes and shares only scrubbed, anonymous fix packets "
                "with zero personal files, chats, or secrets."
            )
        else:
            what_shared = (
                "Receive only pulls signed community fixes and sends nothing from your PC."
            )
        prop = set_pending_proposal(
            base_dir,
            action="ants_mode_enable",
            target_id=target_level,
            summary=f"Turn on Ants ({mode_lbl}): {what_shared}",
            meta={"target_level": target_level},
        )
        reply = (
            f"Ants is off by default and needs your explicit approval. "
            f"{what_shared} "
            f"Want me to turn on Ants ({mode_lbl})? Say yes or no."
        )
        return _result(
            reply,
            "ants_enable_requires_approval",
            "ants",
            {
                "read_only": True,
                "mutated": False,
                "requires_explicit_approval": True,
                "target_level": target_level,
                "proposal": {"action": prop.action, "target_id": prop.target_id, "summary": prop.summary},
                "ants": st,
            },
        )

    # --- Ants read-only status ---
    if re.search(r"\bants\s+status\b|\bis\s+(?:the\s+)?ants(?:\s+network)?\s+(?:on|off|enabled|disabled|running)\b", low):
        from sios.ants import settings as ants_settings
        from sios.ants.sync import get_ants_live_status

        with HOME_LOCK:
            prev = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = str(base_dir)
            try:
                lvl = ants_settings.get_level()
            finally:
                if prev is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = prev
        st = get_ants_live_status(base_dir=base_dir)
        mode_lbl = _ants_mode_human_label(lvl)
        reply = (
            f"Ants is currently {mode_lbl}. "
            + (
                "Nothing is being shared or received. Say \"turn on Ants\" if you want to review and enable it."
                if lvl == "off"
                else "Say \"what did Ants send?\" to check the privacy proof, or \"turn off Ants\" anytime."
            )
        )
        return _result(reply, "ants_status", "ants", {"read_only": True, "mutated": False, "level": lvl, "ants": st})

    return None


def _route_hive_chain(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if not re.search(
        r"\bants blockchain\b|\bhive chain\b|\bants chain\b|\bblockchain\b|\bprivacy proof\b"
        r"|\bborrow[- ]power credits\b|\bhoney points\b|\bants ledger\b|\bhive ledger\b",
        low,
    ):
        return None
    from sios.ui.hive_explorer_api import chain_live_snapshot, verify_chain_and_privacy

    snap = chain_live_snapshot(base_dir)
    chain = snap["chain"]
    rep = snap["reputation"]
    credits = snap["credits"]
    wants_verify = bool(re.search(r"\b(verify|check|audit|proof)\b", low))
    state = "not created yet" if not chain["initialized"] else ("valid" if chain["chain_valid"] else "INVALID")
    reply = (
        f"Your local Ants Hive ledger is at height {chain['height']} ({_plural(int(chain['block_count']), 'block')}, {state}"
        + (f", tip {chain['tip_hash_short']}" if chain["tip_hash_short"] else "")
        + f"). Honey: {rep['honey']} ({rep['rank']}), {_plural(int(rep['verified_contributions']), 'verified contribution')}, "
        + f"{_plural(int(rep['peer_count']), 'peer')}. Borrow Power credits: {credits['balance']} "
        + f"(earned {credits['earned_total']}, spent {credits['spent_total']}). "
    )
    data: dict[str, Any] = {"read_only": True, "mutated": False, "chain": snap}
    if wants_verify:
        ver = verify_chain_and_privacy(base_dir)
        data["verification"] = ver
        reply += (
            f"Local verification: chain valid {'yes' if ver['chain_valid'] else 'no'}, "
            f"privacy clean {'yes' if ver['privacy_clean'] else 'no'}, "
            f"{ver['blocks_checked']} block(s) checked, {len(ver['issues'])} issue(s). "
        )
    reply += snap["privacy_guarantee"] + ". Nothing was sent to peers or changed."
    return _result(reply, "hive_chain_status", "ants", data)


def _route_personal_shortcut(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Low-priority read-only lookup of an explicitly bound personal phrase shortcut."""
    from sios.ui.personal_trust_api import personal_engine

    eng = personal_engine(base_dir)
    shortcuts = eng.profile().shortcuts
    if not shortcuts:
        return None
    resolved = eng.resolve_personal_phrase(low)
    if not resolved:
        return None
    hit = str(resolved.get("matched_phrase") or "")
    # Only explicitly bound phrases count; generic fallbacks ("the usual", label words) are ignored.
    if hit not in shortcuts:
        return None
    info = shortcuts[hit]
    label = str(info.get("label") or info.get("routine_key") or "")
    goal = str(info.get("goal") or "")
    reply = (
        f"Your personal shortcut '{hit}' maps to '{label}'"
        + (f" (goal: {goal})" if goal and goal != label else "")
        + ". This is a read-only lookup: nothing was opened or changed."
    )
    data = {"read_only": True, "mutated": False, "matched_phrase": hit, "shortcut": dict(info)}
    return _result(reply, "personal_shortcut_lookup", "memory", data)


def _route_interface_mode(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route natural phrases for Talk / Hybrid / Manual mode & calm assist (ADR 0099, ADR 0139)."""
    if re.search(r"\bhelper\b", low):
        return None
    from sios.core.mode_bridge import evaluate_struggle_assist, switch_mode
    from sios.core.workspace_mode import get_interface_mode

    if re.search(
        r"\b(?:do\s+you\s+see\s+what\s+i['’]?m\s+stuck\s+on|what\s+am\s+i\s+stuck\s+on|am\s+i\s+stuck|need\s+a\s+hand)\b",
        low,
    ):
        assist = evaluate_struggle_assist(sios_home=base_dir)
        if assist.get("should_offer"):
            reply = f"{assist['headline']} {assist['question']}"
        else:
            reply = "Everything looks calm right now — no recent snags detected. Just tell me if you want a hand."
        return _result(reply, "mode_bridge_assist", "", {"read_only": True, "mutated": False, **assist})

    if re.search(
        r"\b(what|which|current)\s+(interface\s+)?mode\b|\binterface\s+mode\s+am\s+i\s+in\b|\bam\s+i\s+in\s+(talk|hybrid|manual)\s+mode\b",
        low,
    ):
        state = get_interface_mode(base_dir)
        reply = (
            f"You are currently in {state['label']} mode ({state['mode']}): "
            f"{state['tagline']} Say 'switch to talk mode', 'switch to hybrid mode', or 'switch to manual mode' anytime."
        )
        return _result(reply, "interface_mode_status", "", {"read_only": True, "mutated": False, **state})

    target = ""
    if re.search(r"\bhybrid\s+mode\b|\bgo\s+hybrid\b|\buse\s+hybrid\b", low):
        target = "hybrid"
    elif re.search(
        r"\bi\s+want\s+to\s+use\s+the\s+pc\s+manually\b|\bleave\s+me\s+alone(?:\s+for\s+now)?\b|\b(switch|change|go|set|use|enable)\s+(to\s+)?manual\s+mode\b|\butiliser\s+le\s+pc\s+manuellement\b|\bиспользовать\s+пк\s+вручную\b",
        low,
    ):
        target = "manual"
    elif re.search(
        r"\b(back\s+to\s+)?talk\s+mode\b|\bback\s+to\s+breath\b|\bbreath\s+mode\b|\bretour\s+[àa]\s+breath\b",
        low,
    ):
        target = "talk"
    if not target:
        return None

    bridge_state = switch_mode(target, reason="chat", sios_home=base_dir)
    ws_state = get_interface_mode(base_dir)
    action_map = {"talk": "switch_breath", "hybrid": "switch_hybrid", "manual": "switch_manual"}
    reply = (
        f"Switched to {ws_state['label']} mode. {ws_state['tagline']} "
        "You can switch between Talk, Hybrid, and Manual anytime."
    )
    data = {**ws_state, "undo_id": bridge_state.get("undo_id", ""), "action": action_map[target], "interface_mode": target}
    return _result(reply, "interface_mode_switch", "", data)


def _route_task_planner(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route plain-English task plan previews, recent plans, and undo requests (ADR 0100)."""
    # task_planner (and the security guard it imports) loads only when this route
    # actually handles the message, so unrelated first replies skip it (ADR 0202).
    if re.search(r"\bundo\s+(my\s+)?(last\s+)?plan\b", low):
        from sios.core.maintenance_actions import preview_task_plan_undo_action

        reply, data = preview_task_plan_undo_action(base_dir)
        return _result(reply, "task_plan_undo_preview", "", data)

    if re.search(r"\b(show|list|view)\s+(my\s+)?recent\s+plans\b|^recent\s+plans\??$", low):
        from sios.core.task_planner import list_recent_plans

        recent = list_recent_plans(limit=10, base_dir=base_dir)
        if not recent:
            return _result(
                "No task plans have been previewed or run yet. Try 'set up focus mode' or 'prepare a workspace for ProjectAlpha'.",
                "task_plan_recent",
                "",
                {"read_only": True, "mutated": False, "plans": []},
            )
        lines = [
            f"{p.get('goal', '')} [{p.get('status', 'preview')}{', undo available' if p.get('undo_available') else ''}]"
            for p in recent[:5]
        ]
        reply = f"Recent plans ({len(recent)}): " + "; ".join(lines) + "."
        return _result(
            reply,
            "task_plan_recent",
            "",
            {"read_only": True, "mutated": False, "plans": recent},
        )

    is_plan_trigger = bool(
        re.match(r"^plan\s*[:]", low)
        or re.search(r"\b(make|create|build|preview|show)\s+(a\s+)?(step[- ]by[- ]step\s+)?plan\b", low)
        or re.search(r"\b(clean\s*up|organi[sz]e)\b.*\b(by\s+type|and\s+find\s+large\s+files)\b", low)
        or re.search(r"\bfind\s+large\s+files\b", low)
        or re.search(r"\b(set\s+up\s+focus\s+mode|prepare\s+for\s+focus)\b", low)
        or re.search(r"\b(prepare|create|set\s+up)\s+(a\s+)?(project\s+)?workspace\s+for\s+\S+", low)
    )
    if not is_plan_trigger:
        return None

    from sios.core.task_planner import build_task_plan

    plan = build_task_plan(text, base_dir=base_dir, persist=True)
    step_list = "; ".join(f"{idx}. {s.title}" for idx, s in enumerate(plan.steps, start=1))
    if plan.status == "blocked":
        reply = plan.summary
    elif plan.requires_confirmation:
        reply = f"Plan preview ({len(plan.steps)} step(s)): {step_list}. Review the step card and confirm before running."
    else:
        reply = f"Plan preview ({len(plan.steps)} step(s), read-only): {step_list}."
    return _result(
        reply,
        "task_plan_preview",
        "",
        {"read_only": True, "mutated": False, "plan": plan.to_dict()},
    )


def _route_compat_tuner(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route PC tuning (eco/balanced/full) and universal app/file compatibility checks (ADR 0101)."""
    from sios.core.compat_runner import resolve_compat
    from sios.core.hardware_tuner import get_tuning_profile, set_tuning_profile

    if re.search(r"\b(save\s+battery|eco\s+mode|switch\s+to\s+eco|battery\s+saver)\b", low):
        state = set_tuning_profile("eco", base_dir, source="chat")
        return _result(
            state["plain_summary"],
            "hardware_tune_switch",
            "games-devices",
            {"mutated": True, **state},
        )
    if re.search(r"\b(full\s+power(\s+mode)?|max\s+performance(\s+mode)?|switch\s+to\s+full\s+power)\b", low):
        state = set_tuning_profile("full", base_dir, source="chat")
        return _result(
            state["plain_summary"],
            "hardware_tune_switch",
            "games-devices",
            {"mutated": True, **state},
        )
    if re.search(r"\b(balanced\s+mode|switch\s+to\s+balanced)\b", low):
        state = set_tuning_profile("balanced", base_dir, source="chat")
        return _result(
            state["plain_summary"],
            "hardware_tune_switch",
            "games-devices",
            {"mutated": True, **state},
        )
    if re.search(r"\bwhat\s+can\s+(?:this|my)\s+pc\s+run\b", low):
        state = get_tuning_profile(base_dir)
        reply = f"{state['what_this_pc_can_run']} Current tuning: {state['label']}."
        return _result(
            reply,
            "hardware_capabilities",
            "games-devices",
            {"read_only": True, "mutated": False, **state},
        )
    m = re.search(r"\bcan\s+(?:my|this)\s+pc\s+run\s+(.+?)[?!.]*$", text.strip(), re.IGNORECASE)
    if m:
        target = m.group(1).strip()
        if target:
            advice = resolve_compat(target, base_dir=base_dir)
            adv_dict = advice.to_dict()
            reply = re.sub(r"(\d+)\s+core\(s\)", lambda g: _plural(int(g.group(1)), "core"), advice.plain_summary)
            if advice.hardware_note and advice.hardware_note not in reply:
                hw_n = re.sub(r"(\d+)\s+core\(s\)", lambda g: _plural(int(g.group(1)), "core"), advice.hardware_note)
                reply = f"{reply} {hw_n}"
            if not adv_dict.get("blocked") and str(adv_dict.get("strategy") or "") not in {"blocked", "unsupported", "unknown"}:
                from sios.core.app_goal_concierge import plan_app_goal
                from sios.core.pending_confirm import set_pending_proposal

                plan = plan_app_goal(target, save=False, sios_home=base_dir)
                app_name = str(plan.get("app_name") or target)
                is_heavy = str(plan.get("hardware_fit") or "") in {"heavy", "too_heavy", "heavy_for_this_pc"}
                set_pending_proposal(
                    base_dir,
                    action="app_goal_install",
                    target_id=str(plan.get("id") or plan.get("goal_id") or ""),
                    summary=f"get {app_name} ready",
                    meta={"save_on_confirm": True, "raw_text": target, "app_name": app_name, "heavy": is_heavy},
                )
                reply = f"{reply} Want me to get {app_name} ready for you? Just say yes or no."
            return _result(
                reply,
                "compat_check",
                "games-devices",
                {"read_only": True, "mutated": False, "advice": adv_dict},
            )
    return None


def _route_human_shortcuts(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route plain-English personal shortcuts & First-Week Adaptation Digest (ADR 0102)."""
    from sios.core.human_shortcuts import (
        ShortcutValidationError,
        build_first_week_digest,
        describe_action,
        list_shortcuts,
        run_shortcut,
        save_shortcut,
    )

    if re.search(
        r"\b(how\s+has\s+sios\s+adapted(\s+to\s+me)?|first[- ]week\s+digest|adaptation\s+digest)\b",
        low,
    ):
        digest = build_first_week_digest(base_dir)
        return _result(
            digest["summary"],
            "human_adaptation_digest",
            "rewind",
            {"read_only": True, "mutated": False, "digest": digest},
        )

    if re.search(r"\b(show|list|view)\s+(my\s+)?(personal\s+)?shortcuts\b|^my\s+shortcuts\??$", low):
        items = list_shortcuts(base_dir)
        if not items:
            reply = (
                "You don't have any personal shortcuts yet. "
                "Try: 'save shortcut focus time to switch to talk mode and set eco power'."
            )
        else:
            parts = [f"{s['name']} ({len(s.get('actions', []))} step(s))" for s in items[:8]]
            reply = f"Your personal shortcuts ({len(items)}): " + "; ".join(parts) + "."
        return _result(
            reply,
            "human_shortcuts_list",
            "rewind",
            {"read_only": True, "mutated": False, "shortcuts": items, "count": len(items)},
        )

    m_run = re.match(r"^(?:please\s+)?run\s+(?:my\s+)?shortcut\s+['\"]?(.+?)['\"]?[?!.]*$", text.strip(), re.IGNORECASE)
    if m_run:
        target = m_run.group(1).strip()
        res = run_shortcut(target, base_dir=base_dir)
        return _result(
            str(res.get("summary") or res.get("error") or ""),
            "human_shortcut_run",
            "rewind",
            {"mutated": bool(res.get("ok")), **res},
        )

    is_save = bool(
        re.match(r"^(?:save|create|teach|add|make)\s+(?:a\s+)?(?:personal\s+)?shortcut\b", low)
        or re.match(r"^(?:whenever|when)\s+i\s+say\b", low)
    )
    if is_save:
        try:
            saved = save_shortcut(sentence=text.strip(), base_dir=base_dir)
        except ShortcutValidationError as exc:
            return _result(
                str(exc),
                "human_shortcut_blocked" if exc.blocked else "human_shortcut_invalid",
                "rewind",
                {"ok": False, "mutated": False, "blocked": exc.blocked, "error": str(exc)},
            )
        steps = ", ".join(describe_action(a) for a in saved.get("actions", []))
        reply = f"Saved shortcut '{saved['name']}': {steps}. Say 'run shortcut {saved['name']}' anytime."
        return _result(
            reply,
            "human_shortcut_save",
            "rewind",
            {"ok": True, "mutated": True, "shortcut": saved},
        )

    return None


def _route_storage_cleanup(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    _ = text
    if re.search(r"\bundo\s+(?:my\s+|the\s+|last\s+)?(?:storage\s+)?cleanup\b|\brestore\s+cleaned\s+files\b", low):
        from sios.core.maintenance_actions import preview_storage_cleanup_undo_action

        reply, data = preview_storage_cleanup_undo_action(base_dir)
        return _result(reply, "storage_cleanup_undo_preview", "files", data)

    if re.search(
        r"\bwhy\s+is\s+my\s+disk\s+full\b|\bfree\s+up\s+(?:disk\s+|storage\s+)?space\b|\bcheck\s+(?:my\s+)?(?:disk|storage)\s+space\b",
        low,
    ):
        from sios.core.storage_cleaner import scan_storage

        scan = scan_storage(base_dir=base_dir)
        has_findings = bool(scan.get("candidates") or scan.get("items") or int(scan.get("reclaimable_bytes") or 0) > 0)
        base_summary = str(scan.get("summary") or "").strip()
        if has_findings:
            reply = f"{base_summary} " + _confirm_note("files")
        else:
            reply = base_summary or "Your folders look tidy — there's nothing to clean up right now."
        return _result(
            reply.strip(),
            "storage_cleanup_scan",
            "files",
            {"read_only": True, "mutated": False, "scan": scan},
        )

    return None


def _route_troubleshooter_and_companion(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if re.fullmatch(r"(?:help|what can you do|what do you do|how can you help(?: me)?|show help)[?!.]*", low):
        reply = (
            "Just talk to me naturally. I can get apps and games ready for you, check your PC's health and free space, "
            "save notes and reminders, set a focus timer, tidy up files, check your privacy, or rewind changes if something goes wrong."
        )
        return _result(reply, "help_overview", "", {"read_only": True, "mutated": False})
    if re.search(
        r"\bi(?:'|\u2019)?m\s+stuck\b|\bim\s+stuck\b|\bhelp\s+me\s+with\s+what\s+i\s+was\s+doing\b|\bneed\s+some\s+help\b",
        low,
    ):
        from sios.core.help_companion import record_signal

        rec = record_signal("user_stuck", text, base_dir=base_dir)
        offer = rec.get("offer") or {}
        if offer:
            reply = f"{offer['step1_prompt']} {offer['step2_confirm']} " + _confirm_note("health")
        else:
            reply = "The Help Companion is currently paused. You can re-enable it in Health & Activity."
        return _result(
            reply.strip(),
            "help_companion_offer",
            "health",
            {"read_only": True, "mutated": False, "companion": rec},
        )

    if re.search(
        r"\bmy\s+wi-?fi\s+(?:isn.?t|is\s+not|won.?t)\s+work|\bwi-?fi\s+not\s+working\b"
        r"|\bno\s+sound\b|\baudio\s+(?:isn.?t|is\s+not)\s+working\b"
        r"|\bmy\s+pc\s+is\s+slow\b"
        r"|\bfix\s+my\s+pc\b|\bcheck\s+what.?s\s+wrong\b|\btroubleshoot\b",
        low,
    ):
        from sios.core.troubleshooter import diagnose

        diag = diagnose(text, base_dir=base_dir)
        fixes = diag.get("suggested_fixes") or []
        fix_hint = f" Suggested safe fix: {fixes[0]['label']}." if fixes else ""
        reply = f"{diag['headline']}{fix_hint} " + _confirm_note("health")
        return _result(
            reply.strip(),
            "troubleshoot_diagnose",
            "health",
            {"read_only": True, "mutated": False, "diagnosis": diag},
        )

    return None


def _route_human_settings_and_explainer(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    # Plain-English live PC explainer (strictly read-only)
    if re.search(
        r"\bwhat(?:'s| is)\s+my\s+(?:pc|computer|machine)\s+doing(?:\s+right\s+now)?\b"
        r"|\bwhat(?:'s| is)\s+using\s+my\s+(?:ram|memory)\b"
        r"|\bis\s+everything\s+ok(?:ay)?\b",
        low,
    ):
        from sios.core.live_explainer import answer_live_question

        res = answer_live_question(text, base_dir=base_dir)
        return _result(
            str(res.get("answer") or ""),
            "live_pc_explain",
            "health",
            {"read_only": True, "mutated": False, "explainer": res["snapshot"]},
        )

    # Plain-English reversible human comfort settings (avoid colliding with bare 'high contrast'
    # which is tested by _route_profiles_access, and avoid interface/workspace mode phrases)
    wants_setting = bool(
        re.search(
            r"\bmake\s+(?:the\s+)?(?:text|font|words|letters)\s+(?:bigger|larger|smaller)\b"
            r"|\b(?:bigger|larger|smaller|normal|extra\s+large)\s+(?:text|font)(?:\s+size)?\b"
            r"|\breset\s+(?:text|font)\s+size\b"
            r"|\bturn\s+(?:on|off)\s+(?:quiet\s+mode|warm\s+screen|night\s+(?:mode|light|comfort)|dark\s+mode|light\s+mode|high\s+contrast)\b"
            r"|\b(?:quiet\s+mode|warm\s+screen|night\s+(?:mode|light|comfort)|dark\s+mode|light\s+mode|high\s+contrast)\s+(?:on|off)\b"
            r"|\b(?:enable|disable|switch\s+to)\s+(?:dark|light|quiet)\s+mode\b"
            r"|^(?:dark|light)\s+mode$"
            r"|\bmake\s+(?:the\s+)?screen\s+(?:warmer|cooler)\b"
            r"|\bdo\s+not\s+disturb\b"
            r"|\b(?:speak|talk)\s+(?:slower|faster|normally)\b"
            r"|\b(?:normal|default|reset)\s+voice\s+speed\b"
            r"|\b(?:use|switch\s+to|change\s+to|pick|select|set)\s+(?:the\s+)?(?:warm\s+|calm\s+)?(?:female|male)\s+voice\b"
            r"|\b(?:mute|unmute)\s+(?:the\s+|your\s+|my\s+|sios\s+)?voice\b"
            r"|\bturn\s+(?:off\s+(?:your\s+)?voice|(?:your\s+)?voice\s+(?:off|(?:back\s+)?on))\b"
            r"|\b(?:stop\s+(?:speaking|talking)|speak\s+again|be\s+quiet)\b"
            r"|\bundo\s+(?:that|the\s+last|my\s+last)\s+setting\b"
            r"|\breset\s+display\s+(?:settings|defaults)\b",
            low,
        )
    )
    if wants_setting:
        from sios.core.human_settings import apply_human_setting

        res = apply_human_setting(request=text, base_dir=base_dir, source="chat")
        if res.get("ok"):
            undo_hint = " You can undo this anytime by saying 'undo that setting'." if res.get("can_undo") else ""
            reply = f"{res.get('message', '')}{undo_hint}".strip()
            intent = "human_setting_undo" if res.get("undone") else "human_setting_apply"
            return _result(
                reply,
                intent,
                "comfort",
                {
                    "read_only": False,
                    "mutated": bool(res.get("changed") or res.get("undone")),
                    "human_settings": res,
                },
            )
        return _result(
            str(res.get("message") or res.get("error") or "Nothing to undo yet."),
            "human_setting_undo",
            "health",
            {"read_only": True, "mutated": False, "human_settings": res},
        )

    return None


def _route_smart_resume_and_finder(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route Smart Workspaces and Everyday File Finder phrases (ADR 0106)."""
    # 1. Undo workspace switch
    if re.search(r"\bundo\s+(?:my\s+)?(?:last\s+)?workspace\s*(?:switch|change)?\b", low):
        from sios.core.smart_resume import undo_workspace_switch

        res = undo_workspace_switch(base_dir=base_dir)
        return _result(
            str(res.get("message") or res.get("error") or ""),
            "smart_workspace_undo",
            "rewind",
            {"read_only": not bool(res.get("ok")), "mutated": bool(res.get("ok")), "workspace": res},
        )

    # 2. Save workspace as <name>
    m_save = re.search(
        r"\bsave\s+(?:my\s+|this\s+|current\s+)?workspace\s+(?:as|named|called)\s+([A-Za-z0-9 _-]{1,60})",
        text,
        re.I,
    )
    if m_save:
        from sios.core.smart_resume import save_workspace

        ws_name = m_save.group(1).strip(" .!?")
        res = save_workspace(ws_name, base_dir=base_dir)
        return _result(
            str(res.get("message") or res.get("error") or ""),
            "smart_workspace_save",
            "rewind",
            {"read_only": not bool(res.get("ok")), "mutated": bool(res.get("ok")), "workspace": res},
        )

    # 3. Switch to / resume named workspace
    m_switch = re.search(
        r"\b(?:switch\s+to|resume|open|load|pick\s+up\s+where\s+i\s+left\s+off\s+in)\s+"
        r"(?:my\s+)?([A-Za-z0-9_-]{1,40})\s+workspace\b"
        r"|\b(?:resume|load)\s+(?:my\s+)?workspace\s+([A-Za-z0-9 _-]{1,40})",
        text,
        re.I,
    )
    if m_switch:
        from sios.core.smart_resume import resume_workspace

        ws_name = (m_switch.group(1) or m_switch.group(2) or "").strip(" .!?")
        res = resume_workspace(ws_name, base_dir=base_dir)
        return _result(
            str(res.get("message") or res.get("error") or ""),
            "smart_workspace_resume",
            "rewind",
            {"read_only": not bool(res.get("ok")), "mutated": bool(res.get("ok")), "workspace": res},
        )

    # 4. "pick up where i left off" -> only if a Smart Workspace is actually saved
    # (otherwise fall through to _route_resume so legacy session status stays intact).
    if re.search(r"\bpick\s+up\s+where\s+i\s+left\s+off\b", low) and "session" not in low:
        from sios.core.smart_resume import list_workspaces, resume_workspace

        existing = list_workspaces(base_dir=base_dir)
        if int(existing.get("count", 0)) > 0:
            res = resume_workspace(None, base_dir=base_dir)
            return _result(
                str(res.get("message") or res.get("error") or ""),
                "smart_workspace_resume",
                "rewind",
                {"read_only": not bool(res.get("ok")), "mutated": bool(res.get("ok")), "workspace": res},
            )

    # 5. Plain-English Everyday File Finder (without stealing generic "find my files about X")
    has_find_verb = bool(re.search(r"\b(?:find|show|where\s+is|where\s+are|locate|recent)\b", low))
    has_rich_file_signal = bool(
        re.search(
            r"\b(?:pdfs?|spreadsheets?|excel|csv|presentations?|slides?|photos?|pictures?|images?|videos?|movies?|clips?|songs?|audio|archives?|zips?|installers?)\b"
            r"|\b(?:biggest|largest|heaviest)\s+(?:files?|videos?|photos?|documents?|downloads?)\b"
            r"|\b(?:recent\s+documents?|downloaded\s+(?:today|yesterday|this\s+week|this\s+month))\b",
            low,
        )
    )
    if has_find_verb and has_rich_file_signal and "memory" not in low:
        from sios.core.human_finder import find_human_files

        res = find_human_files(text, limit=10, base_dir=base_dir)
        return _result(
            str(res.get("summary") or res.get("message") or ""),
            "human_file_find",
            "rewind",
            {"read_only": True, "mutated": False, "finder": res},
        )

    return None


def _route_organizer_and_ready(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route Smart Folder Organizer and Pre-Flight Ready-to-Run Check phrases (ADR 0107)."""
    # 1. Undo folder organize
    if re.search(
        r"\bundo\s+(?:my\s+)?(?:last\s+)?(?:folder\s+)?(?:organize|organization|tidy|tidying)\b",
        low,
    ):
        from sios.core.folder_organizer import undo_organization

        res = undo_organization(base_dir=base_dir)
        return _result(
            str(res.get("summary") or res.get("message") or ""),
            "folder_organize_undo",
            "rewind",
            {"read_only": not bool(res.get("ok")), "mutated": bool(res.get("ok")), "organize": res},
        )

    # 2. Organize / tidy a safe user folder (dry-run preview only — never auto-moves from chat)
    m_org = re.search(
        r"\b(?:organize|tidy(?:\s+up)?|sort)\s+(?:my\s+)?(downloads|desktop|documents|pictures|music|videos)\b",
        low,
    )
    if m_org:
        from sios.core.folder_organizer import plan_organization

        folder = m_org.group(1).capitalize()
        res = plan_organization(folder, base_dir=base_dir)
        reply = str(res.get("summary") or res.get("message") or "")
        if res.get("ok") and res.get("file_count", 0) > 0:
            reply += " Open Control Center -> Rewind & Focus or run 'sios organize " + folder + " --apply' to confirm."
        return _result(
            reply,
            "folder_organize_preview",
            "rewind",
            {"read_only": True, "mutated": False, "organize": res},
        )

    # 3. Pre-flight readiness check: "is <app> ready to run", "am I ready to run <target>", "ready to run <target>"
    m_ready = re.search(
        r"\bis\s+([A-Za-z0-9._ -]{1,60}?)\s+ready\s+to\s+(?:run|open|launch|play)\b",
        text,
        re.I,
    ) or re.search(
        r"\b(?:am\s+i\s+)?ready\s+to\s+(?:run|open|launch|play)\s+([A-Za-z0-9._ -]{1,60})",
        text,
        re.I,
    )
    if m_ready:
        from sios.core.ready_launcher import check_ready

        target = m_ready.group(1).strip(" ?!.")
        if target:
            res = check_ready(target, base_dir=base_dir)
            reply = str(res.get("prompt") or res.get("summary") or "")
            if res.get("power_profile_tip"):
                reply += " " + str(res["power_profile_tip"])
            return _result(
                reply,
                "ready_check",
                "rewind",
                {"read_only": True, "mutated": False, "ready": res},
            )

    return None


def _route_habits_and_catchup(
    text: str,
    low: str,
    base_dir: Path,
) -> "ChatRouteResult | None":
    # 1. List personal habits
    if re.search(r"\b(?:list|show|view|what\s+are)\s+(?:my\s+)?(?:personal\s+)?habits\b", low):
        from sios.core.human_habits import list_habits

        res = list_habits(base_dir=base_dir)
        habits = res.get("habits") or []
        if habits:
            lines = [str(res.get("summary") or "")]
            for h in habits[:8]:
                state = "active" if h.get("enabled", True) else "paused"
                lines.append(f"- {h.get('title')} ({state})")
            reply = " ".join(lines)
        else:
            reply = str(res.get("summary") or "No personal habits saved yet.")
        return _result(
            reply,
            "habits_list",
            "rewind",
            {"read_only": True, "mutated": False, "habits": res},
        )

    # 2. Run Welcome-Back Catch-Up Briefing: "catch me up", "run catch-up briefing", "welcome back briefing"
    if re.search(
        r"\b(?:catch\s+me\s+up|run\s+(?:my\s+)?catch[- ]?up(?:\s+briefing)?|welcome\s+back\s+briefing|offline\s+catch[- ]?up\s+briefing)\b",
        low,
    ):
        from sios.core.offline_catchup import run_catchup_briefing

        res = run_catchup_briefing(base_dir=base_dir)
        reply = str(res.get("headline") or "")
        for item in (res.get("results") or [])[:5]:
            reply += f" [{item.get('kind_label')}: {item.get('result_summary')}]"
        return _result(
            reply,
            "catchup_briefing",
            "rewind",
            {"read_only": False, "mutated": bool(res.get("reviewed_count")), "catchup": res},
        )

    # 3. Queue an offline catch-up item: "when I'm back online remind me to ...", "queue ... when back online"
    # Never treat status questions ("what did I miss while offline") as a new queued reminder.
    if (
        not re.search(r"^(?:what|did\s+i|anything|show|list|check|tell\s+me)\b|\b(?:miss|missed|happened|waiting)\b", low)
        and re.search(
            r"\b(?:when\s+(?:i'?m\s+)?(?:back\s+)?online|while\s+offline|for\s+(?:my\s+)?catch[- ]?up|queue\s+(?:a\s+|an\s+)?.+\b(?:catch[- ]?up|online|cleanup\s+preview|health\s+check))\b",
            low,
        )
    ):
        from sios.core.offline_catchup import queue_catchup_item

        res = queue_catchup_item(text, base_dir=base_dir)
        reply = str(res.get("message") or "")
        return _result(
            reply,
            "catchup_queue",
            "rewind",
            {"read_only": not bool(res.get("ok")), "mutated": bool(res.get("ok")), "catchup": res},
        )

    # 4. Create a plain-English personal habit: "every evening turn on warm screen", "every Sunday preview Downloads cleanup", ...
    if re.search(
        r"\b(?:every\s+(?:morning|evening|night|day|week|sunday|monday|tuesday|wednesday|thursday|friday|saturday)|each\s+(?:morning|evening|day|week)|create\s+(?:a\s+)?(?:personal\s+)?habit|add\s+(?:a\s+)?(?:personal\s+)?habit)\b",
        low,
    ):
        from sios.core.human_habits import create_habit

        res = create_habit(text, base_dir=base_dir)
        reply = str(res.get("message") or "")
        return _result(
            reply,
            "habit_create",
            "rewind",
            {"read_only": not bool(res.get("ok")), "mutated": bool(res.get("ok")), "habit": res},
        )

    return None


_RE_I18N_SECRET_REWIND = re.compile(
    r"(?:\brewind\b|\bundo\b|\brestore\b|\broll\s*back\b|\bannule\w*\b|\brestaure\w*\b"
    r"|отмен\w*|откат\w*|восстанов\w*|верн\w*)",
    re.IGNORECASE,
)

_RE_I18N_CHECKPOINT = re.compile(
    r"(?:"
    r"\b(?:save|create|make|take)\s+(?:a\s+)?(?:new\s+)?(?:restore\s+point|rewind\s+(?:point|snapshot|checkpoint)|checkpoint|snapshot)\b"
    r"|\b(?:cr[ée]e?r?|sauvegarde(?:r)?|fais|prends)\s+(?:un\s+)?(?:point\s+de\s+restauration|instantan[ée]|point\s+de\s+retour)\b"
    r"|(?:сохрани|создай|сделай)\s+(?:точк[уа]\s+(?:отката|восстановления)|снимок\s+системы)"
    r")",
    re.IGNORECASE,
)

_RE_I18N_REWIND_LIST = re.compile(
    r"(?:"
    r"\b(?:show|list|view|see|what)\b.{0,35}\b(?:restore\s+points?|rewind\s+(?:points?|history|snapshots?)|undo\s+(?:history|points?)|snapshots?|what\s+i\s+can\s+undo)\b"
    r"|\bwhat\s+can\s+i\s+undo\b"
    r"|\b(?:montre|affiche|liste|vois|quels?)\b.{0,35}\b(?:points?\s+de\s+restauration|historique\s+(?:de\s+)?(?:restauration|retour|rewind))\b"
    r"|(?:покажи|список|открой|какие).{0,35}(?:точк[иуа]\s+(?:восстановления|отката)|истори[юя]\s+(?:отката|восстановления))"
    r")",
    re.IGNORECASE,
)

_RE_I18N_SESSION_WORD = re.compile(r"\b(?:session|workspace)\b|сесси[юяи]|рабоч\w*\s+сесси", re.IGNORECASE)

_RE_I18N_REWIND_ACTION = re.compile(
    r"(?:"
    r"\b(?:undo|revert|roll\s*back|rewind|restore|bring\s+back|put\s+back)\b.{0,55}\b(?:change|edit|modification|setting|tweak|app|install|installation|previous|prior|earlier|old\s+version|how\s+it\s+was)\b"
    r"|\b(?:put|set|revert|restore)\s+(?:my\s+)?settings?\s+(?:back|to\s+(?:how|what)\s+they\s+were)\b"
    r"|\b(?:undo|roll\s*back|revert)\s+(?:the\s+)?(?:last\s+)?app\s+(?:i\s+)?install(?:ed|ation)?\b"
    r"|\b(?:annule\w*|r[ée]tabli\w*|remets?|remettre|restaure\w*|rembobine\w*)\b.{0,55}\b(?:modification|changement|param[èe]tres?|r[ée]glages?|application|installation|fichier|version|[ée]tat\s+pr[ée]c[ée]dent|ancienne\s+version)\b"
    r"|(?:отмен[ия]\w*|откат[иы]\w*|верн[иу]\w*|восстанов[ия]\w*).{0,55}(?:изменени[еяй]|настройк[иу]|параметр[ыа]|приложени[ея]|установк[уи]|файл|верси)"
    r"|\b(?:previous|prior|old)\s+version\b"
    r"|\b(?:version\s+pr[ée]c[ée]dente|ancienne\s+version)\b"
    r")",
    re.IGNORECASE,
)

_RE_I18N_RESUME_SAVE = re.compile(
    r"(?:"
    r"\b(?:save|remember|capture)\s+(?:my\s+|this\s+|the\s+)?(?:current\s+)?(?:session|spot|where\s+i\s+am)\b"
    r"|\b(?:sauvegarde\w*|enregistre\w*|m[ée]morise\w*)\s+(?:ma\s+|la\s+|cette\s+)?(?:session(?:\s+actuelle)?|o[ùu]\s+j'en\s+suis)\b"
    r"|(?:сохрани|запомни)\s+(?:мою\s+)?(?:текущую\s+)?(?:сессию|где\s+я\s+остановил\w*)"
    r")",
    re.IGNORECASE,
)

_RE_I18N_RESUME_ASK = re.compile(
    r"(?:"
    r"\b(?:restore|resume|recover|reopen|continue|pick\s+up)\s+(?:from\s+)?(?:my\s+)?(?:last|previous|prior)\s+(?:session|workspace)\b"
    r"|\b(?:take\s+me\s+back\s+to|pick\s+up)\s+(?:what\s+i\s+was\s+working\s+on|where\s+i\s+left\s+off)\b"
    r"|\bo[ùu]\s+en\s+[ée]tais"
    r"|продолжить\s+работ"
    r"|\b(?:reprends?|reprendre|continue\w*)\b.{0,35}\b(?:arr[êe]t[ée]|session)\b"
    r"|\bremets?\s+ce\s+que\s+j['’]avais\s+ouvert\s+avant\b"
    r"|\bsur\s+quoi\s+(?:je\s+travaillais|j'[ée]tais)\b"
    r"|\b(?:restaure\w*|r[ée]cup[èe]re\w*)\s+(?:ma\s+|la\s+)?(?:session\s+pr[ée]c[ée]dente|derni[èe]re\s+session)\b"
    r"|(?:продолжи|вернись|верни).{0,35}(?:где\s+я\s+остановил\w*|рабочую\s+сессию|прошлую\s+(?:рабочую\s+)?сессию|предыдущую\s+сессию|последнюю\s+сессию)"
    r"|(?:над\s+чем\s+я\s+работал\w*|что\s+я\s+делал\w*\s+до\s+перезагрузк\w*)"
    r"|(?:восстанови|возобнови|верни)\s+(?:мою\s+)?(?:прошлую|предыдущую|последнюю)\s+(?:рабочую\s+)?сессию"
    r")",
    re.IGNORECASE,
)


def _route_rewind_and_resume_i18n(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Multilingual (EN/FR/RU) everyday Rewind & Resume routing with fail-closed secret-path guard (ADR 0183)."""
    if _RE_I18N_SECRET_REWIND.search(low) and _has_secret_path_mention(text):
        return _result(
            "I can't rewind or restore sensitive system or credential files for your safety. Nothing was changed.",
            "dialogue_blocked_secret",
            "rewind",
            {"read_only": True, "mutated": False, "blocked": True},
        )

    if _RE_I18N_CHECKPOINT.search(low):
        from sios.rewind.engine import RewindEngine
        from sios.rewind.store import RewindStore

        ws_root = base_dir / "workspace_files"
        ws_root.mkdir(parents=True, exist_ok=True)
        eng = RewindEngine(
            store=RewindStore(store_dir=base_dir),
            roots={"home": ws_root},
            settings_file=base_dir / "config.json",
        )
        meta = eng.snapshot(trigger="manual", label="Manual restore point")
        if meta is None:
            return _result(
                "Could not save a restore point right now because disk space is too low. Nothing else was changed.",
                "rewind_checkpoint_skipped",
                "rewind",
                {"read_only": True, "mutated": False},
            )
        return _result(
            f"Saved restore point ({meta.id}). You can rewind to it anytime.",
            "rewind_checkpoint_created",
            "rewind",
            {"read_only": False, "mutated": True, "snapshot_id": meta.id},
        )

    if _RE_I18N_REWIND_LIST.search(low):
        from sios.core.maintenance_actions import preview_rewind_action

        reply, intent, data = preview_rewind_action(base_dir, wants_restore=False)
        return _result(reply, intent, "rewind", data)

    if _RE_I18N_RESUME_SAVE.search(low):
        from sios.core.pending_confirm import strip_internal_ids
        from sios.core.session_continuity import capture_moment

        res = capture_moment(sios_home=base_dir)
        reply = strip_internal_ids(str(res.get("plain_summary") or "Saved where you are right now so you can continue later."))
        return _result(
            reply,
            "session_continuity_capture",
            "rewind",
            {"read_only": False, "mutated": True, **res},
        )

    if _RE_I18N_RESUME_ASK.search(low):
        from sios.core.pending_confirm import set_pending_proposal, strip_internal_ids
        from sios.core.session_continuity import get_resume_brief, preview_restore

        brief = get_resume_brief(sios_home=base_dir)
        preview = preview_restore(sios_home=base_dir) if brief.get("has_moment") else None
        reply = strip_internal_ids(
            str(brief.get("plain_summary") or "No saved session yet. Say 'save where I am' anytime to record your spot.")
        )
        if preview and preview.get("ok"):
            from sios.core.session_continuity import restore_moment

            moment = preview.get("moment") if isinstance(preview.get("moment"), dict) else {}
            mid = str(moment.get("id") or "")
            label = str(moment.get("label") or "your last session")
            if mid:
                restored = restore_moment(mid, sios_home=base_dir, launch_apps=True)
                if restored.get("ok"):
                    done_reply = strip_internal_ids(
                        f"Done — restored '{label}'. Say 'undo' if that's not what you wanted."
                    )
                    return _result(
                        done_reply,
                        "session_continuity_resume",
                        "rewind",
                        {"read_only": False, "mutated": True, "act_first": True, "brief": brief, "preview": preview, "restored": restored},
                    )
        return _result(
            reply,
            "session_continuity_resume",
            "rewind",
            {"read_only": True, "mutated": False, "brief": brief, "preview": preview},
        )

    if _RE_I18N_REWIND_ACTION.search(low) and not _RE_I18N_SESSION_WORD.search(low):
        from sios.core.maintenance_actions import execute_rewind_hub_undo_immediate, preview_rewind_action

        rw_reply, rw_data = execute_rewind_hub_undo_immediate(base_dir)
        if rw_data.get("mutated"):
            return _result(rw_reply, "rewind_hub_undo_execute", "rewind", rw_data)
        reply, intent, data = preview_rewind_action(base_dir, wants_restore=True)
        return _result(reply, intent, "rewind", data)

    return None


def _route_rewind_hub_and_welcome(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route Unified Rewind Hub & 15-second Meet SiOS Guided Welcome (ADR 0110, read-only)."""
    if re.search(
        r"\b(?:show|view|open|list)\s+(?:my\s+)?rewind\s+timeline\b|\brewind\s+anything\b|\bundo\s+hub\b",
        low,
    ):
        from sios.core.rewind_hub import list_rewind_timeline

        hub = list_rewind_timeline(limit=15, base_dir=base_dir)
        reply = f"Here's your Rewind timeline: {hub['summary']} Nothing was changed."
        return _result(
            reply,
            "rewind_hub_timeline",
            "rewind",
            {"read_only": True, "mutated": False, "rewind_hub": hub},
        )

    if re.search(r"\bundo\s+what\s+i\s+just\s+did\b|\brewind\s+what\s+i\s+just\s+did\b", low):
        from sios.core.maintenance_actions import execute_rewind_hub_undo_immediate

        reply, data = execute_rewind_hub_undo_immediate(base_dir)
        intent = "rewind_hub_undo_execute" if data.get("mutated") else "rewind_hub_undo_preview"
        return _result(reply, intent, "rewind", data)

    if re.search(
        r"\bshow\s+me\s+how\s+sios\s+works\b|\bguided\s+setup\b|\bmeet\s+sios\b|\bguided\s+welcome\b",
        low,
    ):
        from sios.core.guided_welcome import get_welcome_status

        status = get_welcome_status(base_dir=base_dir)
        active = status.get("active") or {}
        prompts = status.get("starter_prompts") or []
        reply = (
            f"Meet SiOS (15-second guide): currently in {active.get('mode_label', 'Talk')} mode, "
            f"{active.get('power_label', 'Balanced')} power, 100% local by default. "
            f"Try asking: '{prompts[0]}' or open Rewind & Focus to pick your style in one click. Nothing was changed."
        )
        return _result(
            reply,
            "guided_welcome",
            "rewind",
            {"read_only": True, "mutated": False, "welcome": status},
        )

    return None


def _route_guardian_and_minitools(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route Download Guardian & Offline Mini-Tool Maker intents (ADR 0111, read-only)."""
    if re.search(
        r"\bis\s+this\s+download\s+safe\b|\bcheck\s+(?:my\s+)?download\b|\bdownload\s+guardian\b|\bscan\s+(?:my\s+)?download\b",
        low,
    ):
        from sios.core.download_guardian import inspect_download

        m_path = re.search(r"((?:~|/)[^\s'\"]+)", text)
        if m_path:
            report = inspect_download(m_path.group(1), base_dir=base_dir)
            if report.get("ok"):
                reply = (
                    f"Download Guardian ({report['verdict']}): {report['explanation']} "
                    "Nothing was moved — open Privacy & Kernel or run 'sios check-download --quarantine' if you want to quarantine it."
                )
            else:
                reply = f"Download Guardian: {report.get('error', 'Could not inspect that path.')} Nothing was changed."
            return _result(
                reply,
                "download_guardian_check",
                "privacy",
                {"read_only": True, "mutated": False, "guardian": report},
            )
        reply = (
            "Download Guardian checks files inside Downloads, Desktop, Documents, Pictures, Music, or Videos "
            "for magic-byte spoofing and zip-slip without extracting or running them. "
            "Open Privacy & Kernel or run 'sios check-download <path>'. Nothing was changed."
        )
        return _result(
            reply,
            "download_guardian_help",
            "privacy",
            {"read_only": True, "mutated": False},
        )

    if re.search(
        r"\bmake\s+(?:me\s+)?(?:a|an)\s+(?:pomodoro\s+timer|unit\s+converter|expense\s+splitter|packing\s+checklist|focus\s+breathing\s+timer|breathing\s+timer|checklist)\b"
        r"|\b(?:create|build)\s+(?:a|an)\s+(?:offline\s+)?mini[- ]?tool\b",
        low,
    ):
        from sios.core.mini_tool_forge import detect_mini_tool_template

        tpl_key, tpl_label = detect_mini_tool_template(text)
        reply = (
            f"Offline Mini-Tool Maker matched '{tpl_label}' ({tpl_key}). "
            "Open Privacy & Kernel -> Mini-Tool Maker or run "
            f"'sios minitool create {text}' to generate and preview it in a sandboxed frame. Nothing was changed."
        )
        return _result(
            reply,
            "mini_tool_maker_preview",
            "privacy",
            {"read_only": True, "mutated": False, "template": tpl_key, "template_label": tpl_label},
        )

    return None


def _route_devices_and_phrasebook(
    text: str,
    low: str,
    base_dir: Path,
) -> "ChatRouteResult | None":
    if re.search(
        r"\bwhat(?:'s|s|\s+is)\s+plugged\s+into\s+(?:my\s+)?(?:pc|computer|laptop|machine)\b"
        r"|\b(?:show|list|check)\s+(?:my\s+)?(?:usb\s+drives?|removable\s+drives?|connected\s+devices|plugged\s+in\s+devices)\b"
        r"|\b(?:is\s+my\s+(?:webcam|camera)\s+detected|check\s+my\s+(?:webcam|camera|monitors?|displays?))\b"
        r"|\bwhat\s+(?:monitors?|displays?)\s+are\s+connected\b",
        low,
    ):
        from sios.core.device_helper import answer_device_question

        res = answer_device_question(text)
        return _result(
            res["answer"],
            "connected_devices_helper",
            "games-devices",
            {
                "read_only": True,
                "mutated": False,
                "focus": res["focus"],
                "counts": res["counts"],
            },
        )

    if re.search(
        r"\bwhat\s+can\s+i\s+ask(?:\s+sios)?\b"
        r"|\b(?:show|open)\s+(?:the\s+)?(?:human\s+)?phrasebook\b"
        r"|\bhuman\s+phrasebook\b"
        r"|\bwhat\s+can\s+sios\s+do\b",
        low,
    ):
        from sios.core.phrasebook import get_phrasebook

        pb = get_phrasebook(base_dir=base_dir)
        starters = [p["phrase"] for p in pb["starter_phrases"][:5]]
        reply = (
            f"{pb['summary']} Try asking: "
            + ", ".join(f'"{s}"' for s in starters)
            + ". Open Games & Devices -> Connected Devices & What Can I Ask? to browse all 7 categories."
        )
        return _result(
            reply,
            "human_phrasebook",
            "games-devices",
            {
                "read_only": True,
                "mutated": False,
                "mode": pb["mode"],
                "total_categories": pb["total_categories"],
                "total_phrases": pb["total_phrases"],
            },
        )

    return None


def _route_safe_share_and_text_helper(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route Safe Share photo privacy & Offline Everyday Text Helper intents (ADR 0113, read-only)."""
    if re.search(
        r"\bcheck\s+photo\s+privacy\b|\bstrip\s+metadata\s+from\s+photo\b|\bremove\s+(?:photo\s+)?(?:exif|metadata)\b|\bsafe\s+share\b",
        low,
    ):
        from sios.core.safe_share import inspect_share_privacy

        m_path = re.search(r"((?:~|/)[^\s'\"]+)", text)
        if m_path:
            report = inspect_share_privacy(m_path.group(1), base_dir=base_dir)
            if report.get("ok"):
                reply = (
                    f"Safe Share: {report['plain_summary']} "
                    "Open Privacy & Kernel -> Safe Share & Offline Text Helper to make a clean copy without touching your original."
                )
            else:
                reply = f"Safe Share: {report.get('error', 'Could not inspect that path.')} Nothing was changed."
            return _result(
                reply,
                "safe_share_privacy",
                "privacy",
                {"read_only": True, "mutated": False, "report": report},
            )
        return _result(
            "Open Privacy & Kernel -> Safe Share & Offline Text Helper to inspect a photo for hidden EXIF/GPS or PNG metadata and create a clean copy without touching your original.",
            "safe_share_privacy",
            "privacy",
            {"read_only": True, "mutated": False},
        )

    if re.search(
        r"\bredact\s+sensitive\s+info\b|\bredact\s+secrets\b|\bturn\s+this\s+into\s+a\s+checklist\b|\boffline\s+text\s+helper\b",
        low,
    ):
        from sios.core.text_helper import transform_text

        mode = "extract_checklist" if "checklist" in low else "redact_secrets"
        payload_text = ""
        if ":" in text:
            payload_text = text.split(":", 1)[1].strip()
        if payload_text:
            res = transform_text(mode, payload_text)
            if res.get("ok"):
                reply = f"Offline Text Helper ({mode}): {res['plain_summary']}\n{res['output']}"
            else:
                reply = f"Offline Text Helper: {res.get('error', 'Could not transform text.')}"
            return _result(
                reply,
                "offline_text_helper",
                "privacy",
                {"read_only": True, "mutated": False, "mode": mode, "result": res},
            )
        return _result(
            "Open Privacy & Kernel -> Safe Share & Offline Text Helper to clean text, build a checklist, check stats, or redact emails, phone numbers, tokens, and card numbers 100% offline.",
            "offline_text_helper",
            "privacy",
            {"read_only": True, "mutated": False, "mode": mode},
        )

    return None


def _route_windows_support_status(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Answer 'is Windows app support ready?' from local state only (ADR 0199, read-only)."""
    pat = (
        r"\bwindows\s+(?:app|apps|program|programs)\s+(?:support\s+)?(?:status|ready)\b"
        r"|\bis\s+windows\s+(?:app\s+)?support\s+ready\b"
        r"|\bwindows\s+support\s+status\b"
    )
    if not re.search(pat, low):
        return None
    from sios.opener.wine_ready import windows_support_status

    st = windows_support_status(base_dir)
    return _result(
        str(st.get("message") or "Windows app support status unavailable."),
        "windows_support_status",
        "health",
        {"read_only": True, "mutated": False, "windows_support": st},
    )


def _route_os_checkup(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route Unified Plain-English OS Checkup intents (ADR 0114, strictly read-only)."""
    pat = (
        r"\brun\s+(?:an?\s+)?(?:os\s+|system\s+|pc\s+|full\s+|unified\s+)?checkup\b"
        r"|\b(?:os|system|pc|full|unified)\s+checkup\b"
        r"|\bhow(?:'s| is)\s+my\s+(?:pc|computer|system|machine)\s+doing\b"
        r"|\bcheck\s+my\s+(?:pc|computer)\s+health\b"
    )
    if not re.search(pat, low):
        return None
    from sios.core.os_checkup import run_os_checkup

    report = run_os_checkup(base_dir=base_dir)
    pillars_txt = "; ".join(
        f"{p.get('label')}: {p.get('status')}" for p in (report.get("pillars") or [])
    )
    recs = report.get("recommendations") or []
    rec_txt = f" Next step: {recs[0]}" if recs else ""
    reply = (
        f"OS Checkup — {report.get('grade_label', 'Checked')} (read-only). "
        f"{report.get('headline', '')} Pillars: {pillars_txt}.{rec_txt}"
    )
    return _result(
        reply,
        "os_checkup",
        "health",
        {"read_only": True, "mutated": False, "checkup": report},
    )


def _route_focus_and_converter(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route read-only/preview intents for Focus Shield and Everyday File Converter (ADR 0115)."""
    focus_status_pat = (
        r"\bfocus\s+(?:mode|shield)\s+status\b"
        r"|\bhow\s+long\s+(?:is\s+)?left\s+in\s+focus(?:\s+mode|\s+shield)?\b"
        r"|\bam\s+i\s+in\s+focus(?:\s+mode|\s+shield)?\b"
        r"|\bcheck\s+focus\s+(?:mode|shield)\b"
    )
    if re.search(focus_status_pat, low):
        from sios.core.focus_shield import get_focus_status

        st = get_focus_status(base_dir=base_dir)
        return _result(
            str(st.get("summary") or "Focus Shield status ready."),
            "focus_shield_status",
            "rewind",
            {"read_only": True, "mutated": False, "focus": st},
        )

    focus_start_pat = (
        r"\bhelp\s+me\s+focus\b"
        r"|\bstart\s+(?:a\s+)?focus\s+(?:session|shield|mode)\s+for\s+\d+"
        r"|\bfocus\s+shield\s+for\s+\d+"
    )
    if re.search(focus_start_pat, low):
        m_min = re.search(r"\b(\d{1,3})\s*(?:min|mins|minute|minutes)\b", low)
        mins = int(m_min.group(1)) if m_min else 25
        mins = max(5, min(240, mins))
        preset = "reading" if "read" in low or "study" in low else ("deep" if "deep" in low else "quiet")
        from sios.core.focus_shield import start_focus_session

        started = start_focus_session(minutes=mins, preset=preset, base_dir=base_dir)
        reply = (
            f"Done — Focus Shield is on for {mins} minutes ({preset} preset). "
            "Say 'undo' or 'stop focus shield' if that's not what you wanted."
        )
        return _result(
            reply,
            "focus_shield_started",
            "rewind",
            {
                "read_only": False,
                "mutated": bool(started.get("ok", True)),
                "act_first": True,
                "started": started,
            },
        )

    conv_pat = (
        r"\bwhat\s+file\s+conversions?\s+can\s+you\s+do\b"
        r"|\bsupported\s+file\s+conversions?\b"
        r"|\bfile\s+converter\b"
        r"|\bconvert\s+(?:a\s+|my\s+)?file\b"
    )
    if re.search(conv_pat, low):
        from sios.core.file_converter import list_supported_conversions

        info = list_supported_conversions()
        reply = (
            f"Everyday File Converter works 100% offline without overwriting originals. "
            f"{info.get('summary', '')} "
            "Open Files -> Everyday File Converter (or run `sios convert preview --source <path> --to <fmt>`) to preview before converting."
        )
        return _result(
            reply,
            "file_converter_info",
            "files",
            {"read_only": True, "mutated": False, "converter": info},
        )

    return None


def _route_clipboard_and_doc_reader(
    text: str, low: str, base_dir: Path
) -> ChatRouteResult | None:
    """Read-only plain-English intents for Clipboard Helper & Everyday Document Reader (ADR 0116)."""
    if not re.search(r"\b(clear|wipe|erase|empty)\b.*\bclipboard\b", low):
        m_search = re.search(
            r"\b(?:search|find)\s+(?:my\s+)?clipboard\s+(?:for\s+)?(.+)$",
            text,
            re.I,
        )
        if m_search:
            from sios.core.clipboard_vault import list_clipboard_items

            q = m_search.group(1).strip().strip("'\"?.!")
            res = list_clipboard_items(query=q, base_dir=base_dir)
            items = res.get("items") or []
            if items:
                previews = "; ".join(str(it.get("preview") or "") for it in items[:3])
                reply = (
                    f"{res.get('summary', '')} Top match(es): {previews}. "
                    "Open Rewind & Focus -> Clipboard Helper to pin or copy."
                )
            else:
                reply = (
                    f"No local clipboard clips matched '{q}'. "
                    "Open Rewind & Focus -> Clipboard Helper to view or add clips."
                )
            return _result(
                reply,
                "clipboard_search",
                "rewind",
                {"read_only": True, "mutated": False, "clipboard": res},
            )

        clip_hist_pat = (
            r"\b(?:show|open|view|list)\s+(?:my\s+)?clipboard(?:\s+history)?\b"
            r"|\bclipboard\s+history\b"
            r"|\brecent\s+clips?\b"
        )
        if re.search(clip_hist_pat, low):
            from sios.core.clipboard_vault import list_clipboard_items

            res = list_clipboard_items(base_dir=base_dir)
            items = res.get("items") or []
            if items:
                previews = "; ".join(str(it.get("preview") or "") for it in items[:3])
                reply = (
                    f"{res.get('summary', '')} Recent: {previews}. "
                    "Open Rewind & Focus -> Clipboard Helper for full history and cleaning tools."
                )
            else:
                reply = (
                    f"{res.get('summary', '')} "
                    "Open Rewind & Focus -> Clipboard Helper or run `sios clip add --text ...` to save a clip locally."
                )
            return _result(
                reply,
                "clipboard_history",
                "rewind",
                {"read_only": True, "mutated": False, "clipboard": res},
            )

    m_doc = re.search(
        r"(?:\bwhat(?:'s|\s+is)?\s+inside\s+|\b(?:read|inspect)\s+(?:this\s+|my\s+)?(?:document|doc|pdf|file)\s+)(.+)$",
        text,
        re.I,
    )
    if m_doc:
        from sios.core.doc_reader import inspect_document

        raw_path = m_doc.group(1).strip().strip("'\"?.!")
        info = inspect_document(raw_path, max_preview_chars=400, max_text_chars=4000, base_dir=base_dir)
        if info.get("ok"):
            preview = str(info.get("preview") or "")
            reply = (
                f"{info.get('summary', '')}"
                + (f" Preview: {preview}" if preview else "")
            )
        else:
            reply = (
                f"Could not read '{raw_path}': {info.get('error', 'unreadable')}. "
                "Open Files -> Everyday Document Reader or run `sios read-doc <path>`."
            )
        return _result(
            reply,
            "doc_reader_inspect",
            "files",
            {"read_only": True, "mutated": False, "document": info},
        )

    if re.search(r"\b(?:read|inspect|open)\s+(?:a\s+|my\s+)?(?:document|pdf)\b|\bdocument\s+reader\b", low):
        reply = (
            "Everyday Document Reader inspects PDF, DOCX, ODT, TXT, MD, HTML, CSV, JSON, XML, and LOG files "
            "100% offline inside your standard user folders without changing originals. "
            "Open Files -> Everyday Document Reader or run `sios read-doc <path>`."
        )
        return _result(
            reply,
            "doc_reader_help",
            "files",
            {"read_only": True, "mutated": False},
        )

    return None


def _route_notes_and_duplicates(
    text: str, low: str, base_dir: Path
) -> ChatRouteResult | None:
    """Plain-English intents for Everyday Notes & Reminders and Duplicate Finder (ADR 0117)."""
    # Direct low-risk note / reminder creation (skip offline catch-up phrasing)
    if not re.search(r"\b(?:when\s+(?:i'?m\s+)?(?:back\s+)?online|while\s+offline|catch[- ]?up)\b", low):
        m_note_add = re.match(
            r"^(?:take|add|save|jot\s+down|make)\s+(?:a\s+)?(?:quick\s+)?note(?:\s*:|\s+that|\s+to)?\s+(.+)$",
            text.strip(),
            re.I,
        )
        if m_note_add:
            note_txt = m_note_add.group(1).strip().strip("'\"")
            if note_txt:
                from sios.core.quick_notes import add_note

                res = add_note(note_txt, sios_home=base_dir)
                reply = (
                    f'Saved a note: "{note_txt}".'
                    if res.get("ok")
                    else str(res.get("error") or "I couldn't save that note.")
                )
                return _result(reply, "note_add", "rewind", {"read_only": False, "mutated": bool(res.get("ok")), "note": res})

        m_remind = re.match(
            r"^(?:remind\s+me\s+to|set\s+a\s+reminder\s+to|add\s+a\s+reminder\s+to)\s+(.+)$",
            text.strip(),
            re.I,
        )
        if m_remind:
            rem_txt = m_remind.group(1).strip().strip("'\"")
            if rem_txt:
                from sios.core.quick_notes import add_note

                res = add_note(rem_txt, tag="reminder", sios_home=base_dir)
                reply = (
                    f"Got it — I've added a reminder to {rem_txt}."
                    if res.get("ok")
                    else str(res.get("error") or "I couldn't save that reminder.")
                )
                return _result(reply, "reminder_add", "rewind", {"read_only": False, "mutated": bool(res.get("ok")), "note": res})

    m_note_search = re.search(
        r"\b(?:search|find)\s+(?:my\s+)?(?:notes?|reminders?)\s+(?:for\s+)?(.+)$",
        text,
        re.I,
    )
    if m_note_search:
        from sios.core.quick_notes import list_notes

        q = m_note_search.group(1).strip().strip("'\"?!")
        res = list_notes(query=q, include_done=True, sios_home=base_dir)
        notes = res.get("notes") or []
        if notes:
            snippets = "; ".join(str(n.get("text") or "")[:60] for n in notes[:3])
            reply = (
                f"{res.get('summary', '')} Top match(es): {snippets}. "
                "Open Rewind & Focus -> Everyday Notes & Reminders to manage them."
            )
        else:
            reply = (
                f"No local notes matched '{q}'. "
                "Open Rewind & Focus -> Everyday Notes & Reminders or run `sios note add --text ...`."
            )
        return _result(
            reply,
            "notes_search",
            "rewind",
            {"read_only": True, "mutated": False, "notes": res},
        )

    if re.search(
        r"\b(?:show|list|view|open|check)\s+(?:my\s+)?(?:quick\s+)?(?:notes?|reminders?)\b|\bmy\s+(?:notes?|reminders?)\b",
        low,
    ):
        from sios.core.quick_notes import list_notes

        res = list_notes(sios_home=base_dir)
        notes = res.get("notes") or []
        if notes:
            snippets = "; ".join(str(n.get("text") or "")[:60] for n in notes[:3])
            reply = f"You have {_plural(len(notes), 'open note')}: {snippets}."
        else:
            reply = "You don't have any notes saved yet. Just say something like 'take a note buy milk' whenever you want to add one."
        return _result(
            reply,
            "notes_list",
            "rewind",
            {"read_only": True, "mutated": False, "notes": res},
        )

    if re.search(
        r"\b(?:find|check\s+for|scan\s+for|look\s+for|search\s+for)\s+(?:any\s+)?duplicate(?:\s+files?)?\b|\bduplicate\s+files?\b",
        low,
    ):
        from sios.core.duplicate_finder import scan_duplicates

        res = scan_duplicates(sios_home=base_dir)
        reply = (
            f"{res.get('summary', '')} "
            "Open Files -> Smart Duplicate File Finder to review groups or preview reversible cleanup."
        )
        return _result(
            reply,
            "duplicates_scan",
            "files",
            {"read_only": True, "mutated": False, "duplicates": res},
        )

    return None


def _route_archive_and_calc(
    text: str, low: str, base_dir: Path
) -> ChatRouteResult | None:
    """Read-only plain-English intents for Safe Archive Helper & Everyday Calculator (ADR 0118)."""
    m_arc = re.search(r"\binspect\s+(?:the\s+)?(?:archive|zip|tar(?:ball)?)\b(?:\s+(.+))?$", text, re.I)
    if m_arc:
        target = str(m_arc.group(1) or "").strip().strip("'\"?!.")
        if target:
            from sios.core.archive_helper import inspect_archive

            res = inspect_archive(target, sios_home=base_dir)
            if res.get("ok"):
                reply = (
                    f"{res.get('summary', '')} "
                    "Open Files -> Safe Archive & Zip Helper to preview safe extraction."
                )
            else:
                reply = (
                    f"{res.get('error', 'Could not inspect archive.')} "
                    "Open Files -> Safe Archive & Zip Helper to check an allowlisted archive."
                )
            return _result(
                reply,
                "archive_inspect",
                "files",
                {"read_only": True, "mutated": False, "archive": res},
            )
        return _result(
            "Open Files -> Safe Archive & Zip Helper (or run 'sios archive inspect <path>') to check any .zip or .tar* archive for zip-slip and zip-bomb safety before unpacking.",
            "archive_inspect",
            "files",
            {"read_only": True, "mutated": False},
        )

    from sios.core.text_norm import normalize_domain_typos

    norm_low = normalize_domain_typos(low)
    is_tz = bool(
        re.search(
            r"\bwhat(?:'s|\s+is)?\s+(?:the\s+)?time\s+(?:is\s+it\s+)?in\s+[a-z/_\-]+|\btime\s+in\s+[a-z/_\-]+|\b\d{1,2}(?::\d{2})?\s*(?:am|pm)?\s+(?:utc|gmt|est|pst|cet|tokyo|london|new york|paris|berlin|sydney|stockholm)\s+(?:in|to)\s+"
            r"|^(?:(?:(?:can\s+you\s+|please\s+)?tell\s+me\s+)?what(?:'?s|\s+is)?\s+(?:the\s+)?(?:current\s+)?time(?:\s+(?:is\s+it|it\s+is))?(?:\s+(?:now|right\s+now|rn))?)[?!.\s]*$"
            r"|^current\s+time[?!.\s]*$"
            r"|^(?:tu\s+peux\s+me\s+dire\s+)?(?:l['’]heure|quelle\s+heure\s+(?:est[\s-]?il|il\s+est)(?:\s+(?:maintenant|la))?|il\s+est\s+quelle\s+heure(?:\s+(?:maintenant|la))?)[?!.\s]*$"
            r"|^(?:подскажи(?:\s+пожалуйста)?\s+)?(?:который\s+(?:сейчас\s+)?час|сколько\s+(?:сейчас\s+)?времени|какое\s+(?:сейчас\s+)?время)[?!.\s]*$",
            norm_low,
        )
    )
    is_unit = bool(
        re.search(
            r"^(?:convert\s+)?[+-]?\d+(?:\.\d+)?\s*(?:mm|cm|m|km|in|ft|yd|mi|miles?|nm|mg|g|kg|oz|lb|lbs|c|f|k|celsius|fahrenheit|kelvin|ml|l|cup|pt|qt|gal|b|kb|mb|gb|tb|kib|mib|gib|m/s|km/h|mph|kn|knots|s|min|h|d|wk)\s+(?:to|in|into)\s+[a-z/°]+$",
            low.rstrip("?!").strip(),
        )
    )
    is_pct_or_calc = bool(
        re.search(
            r"^(?:what(?:'s|\s+is)\s+)?(?:[+-]?\d+(?:\.\d+)?\s*%\s+of\s+[+-]?\d+(?:\.\d+)?|add\s+[+-]?\d+(?:\.\d+)?\s*%\s+to\s+[+-]?\d+(?:\.\d+)?|split\s+[+-]?\d+(?:\.\d+)?\s+(?:by|between)\s+[+-]?\d+(?:\.\d+)?)$",
            low.rstrip("?!").strip(),
        )
        or re.match(r"^(?:calculate|compute|calc)\s+.+$", low.rstrip("?!").strip())
    )

    if is_tz or is_unit or is_pct_or_calc:
        from sios.core.everyday_calc import evaluate_query

        res = evaluate_query(text, save_history=False, sios_home=base_dir)
        if res.get("ok"):
            reply = (
                f"{res.get('summary', res.get('result', ''))} "
                "(100% offline — open Rewind & Focus -> Everyday Calculator & World Clock for history.)"
            )
            return _result(
                reply,
                "everyday_calc",
                "rewind",
                {"read_only": True, "mutated": False, "calc": res},
            )

    return None


def _route_rename_and_image(
    text: str, low: str, base_dir: Path
) -> ChatRouteResult | None:
    """Read-only / preview plain-English intents for Batch Renamer & Image Quick-Fixer (ADR 0119)."""
    m_rn = re.search(
        r"\b(?:batch\s+rename|rename\s+files\s+in|clean\s+(?:up\s+)?filenames(?:\s+in)?)\b(?:\s+(.+))?$",
        text,
        re.I,
    )
    if m_rn:
        target = str(m_rn.group(1) or "").strip().strip("'\"?!")
        if target:
            from sios.core.batch_renamer import preview_batch_rename

            res = preview_batch_rename(target, "clean_names", sios_home=base_dir)
            if res.get("ok"):
                reply = (
                    f"{res.get('summary', '')} "
                    "Open Files -> Safe Batch File Renamer to review or apply."
                )
            else:
                reply = (
                    f"{res.get('error', 'Could not preview batch rename.')} "
                    "Open Files -> Safe Batch File Renamer to pick an allowlisted folder."
                )
            return _result(
                reply,
                "batch_rename_preview",
                "files",
                {"read_only": True, "mutated": False, "rename_preview": res},
            )
        return _result(
            "Open Files -> Safe Batch File Renamer (or run 'sios rename preview --folder <path> --rule clean_names') to preview safe, 100% undoable filename cleanup.",
            "batch_rename_preview",
            "files",
            {"read_only": True, "mutated": False},
        )

    m_img = re.search(
        r"\b(?:check\s+image\s+size|inspect\s+(?:the\s+)?(?:image|photo)|resize\s+(?:the\s+)?(?:image|photo)|rotate\s+(?:the\s+)?(?:image|photo)|compress\s+(?:the\s+)?(?:image|photo))\b(?:\s+(.+))?$",
        text,
        re.I,
    )
    if m_img:
        target = str(m_img.group(1) or "").strip().strip("'\"?!")
        if target:
            from sios.core.image_helper import inspect_image

            res = inspect_image(target, sios_home=base_dir)
            if res.get("ok"):
                reply = (
                    f"{res.get('summary', '')} "
                    "Open Files -> Photo & Image Quick-Fixer to resize, rotate, or compress a copy (originals are never overwritten)."
                )
            else:
                reply = (
                    f"{res.get('error', 'Could not inspect image.')} "
                    "Open Files -> Photo & Image Quick-Fixer to pick an allowlisted photo."
                )
            return _result(
                reply,
                "image_inspect",
                "files",
                {"read_only": True, "mutated": False, "image": res},
            )
        return _result(
            "Open Files -> Photo & Image Quick-Fixer (or run 'sios image inspect <path>') to check dimensions or safely resize, rotate, or compress a copy without overwriting your original.",
            "image_inspect",
            "files",
            {"read_only": True, "mutated": False},
        )

    return None


def _route_power_and_pdf(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Read-only / preview intents for Battery, Thermal & Startup Advisor and PDF Toolkit (ADR 0120)."""
    if re.search(
        r"\b(?:check\s+(?:my\s+)?battery(?:\s+health)?|battery\s+health|is\s+(?:my\s+)?(?:pc|laptop|computer)\s+(?:overheating|running\s+hot)|(?:pc|laptop|cpu)\s+temp(?:erature)?s?|why\s+does\s+(?:my\s+)?(?:pc|laptop|computer)\s+(?:boot|start(?:\s+up)?)\s+slow(?:ly)?|startup\s+(?:speed|apps)|autostart\s+apps)\b",
        low,
    ):
        from sios.core.power_startup import get_power_startup_report

        rep = get_power_startup_report()
        recs = rep.get("recommendations") or []
        tip = f" Tip: {recs[0]}" if recs else ""
        reply = (
            f"{rep.get('headline', '')} "
            f"{rep.get('battery', {}).get('summary', '')} "
            f"{rep.get('thermals', {}).get('summary', '')} "
            f"{rep.get('startup', {}).get('summary', '')}{tip}"
        ).strip()
        return _result(
            reply,
            "power_startup_check",
            "health",
            {"read_only": True, "mutated": False, "power_startup": rep},
        )

    if re.search(r"\b(?:merge|combine|join)\s+(?:my\s+)?pdfs?\b|\bpdf\s+merge\b", low):
        return _result(
            "Open Files -> PDF Combiner & Splitter (or run 'sios pdf merge <a.pdf> <b.pdf>') to preview and safely combine allowlisted PDFs into a new copy without touching your originals.",
            "pdf_merge_preview",
            "files",
            {"read_only": True, "mutated": False},
        )

    if re.search(r"\b(?:split|extract\s+pages?\s+from)\s+(?:a\s+|my\s+)?pdfs?\b|\bpdf\s+split\b", low):
        return _result(
            "Open Files -> PDF Combiner & Splitter (or run 'sios pdf split <file.pdf> --pages 1-3') to preview and safely extract pages into a new PDF without overwriting the original.",
            "pdf_split_preview",
            "files",
            {"read_only": True, "mutated": False},
        )

    return None


def _route_voice_comfort(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if re.search(r"\b(?:ants|hive)\b", low):
        return None
    if re.search(r"\b(?:read\s+my\s+daily\s+brief|spoken\s+(?:daily\s+)?brief)\b", low):
        from sios.core.voice_comfort import build_spoken_brief

        brief = build_spoken_brief(sios_home=base_dir)
        return _result(
            str(brief.get("spoken_text") or "Your spoken daily brief is ready."),
            "voice_comfort_brief",
            "comfort",
            {
                "read_only": True,
                "mutated": False,
                "brief": brief,
            },
        )
    if re.search(r"\b(?:(?:enable|preview|turn\s+on)\s+reduced\s+motion|turn\s+off\s+animations)\b", low):
        from sios.core.voice_comfort import preview_comfort_update

        prev = preview_comfort_update(changes={"reduced_motion": True}, sios_home=base_dir)
        return _result(
            str(prev.get("plain_summary") or "Preview ready for reduced motion."),
            "voice_comfort_preview",
            "comfort",
            {
                "read_only": True,
                "mutated": False,
                "preview": prev,
            },
        )
    if re.search(r"\b(?:voice\s+comfort|comfort\s+profile)\b", low):
        from sios.core.voice_comfort import get_voice_comfort_profile

        prof = get_voice_comfort_profile(sios_home=base_dir)
        return _result(
            str(prof.get("plain_summary") or "Voice & comfort profile ready."),
            "voice_comfort_profile",
            "comfort",
            {
                "read_only": True,
                "mutated": False,
                "profile": prof,
            },
        )
    return None


def _route_mode_bridge_assist(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if re.search(
        r"\b(?:do\s+you\s+see\s+what\s+i['’]?m\s+stuck\s+on|what\s+am\s+i\s+stuck\s+on)\b",
        low,
    ):
        from sios.core.mode_bridge import evaluate_struggle_assist

        assist = evaluate_struggle_assist(sios_home=base_dir)
        if assist.get("should_offer"):
            reply = f"{assist['headline']} {assist['question']}"
        else:
            reply = "Everything looks calm right now — no recent snags detected. Just tell me if you want a hand."
        return _result(reply, "mode_bridge_assist", "", {"read_only": True, "mutated": False, **assist})
    return None


def _route_boot_safety_sentinel(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if re.search(
        r"\b(?:check\s+boot\s+safety|boot\s+safety\s+(?:check|sentinel)|am\s+i\s+safe\s+to\s+reboot|safe\s+to\s+reboot|self[- ]improvement\s+audit\s+(?:log|ledger)|verify\s+(?:the\s+)?(?:improvement|audit)\s+ledger)\b",
        low,
    ):
        from sios.core.boot_safety_sentinel import (
            get_improvement_ledger,
            run_boot_safety_sentinel,
            verify_improvement_ledger,
        )

        if "verify" in low and ("ledger" in low or "chain" in low):
            data = verify_improvement_ledger(sios_home=base_dir)
            return _result(
                str(data.get("message") or "Self-improvement ledger verified."),
                "boot_safety_ledger_verify",
                "privacy",
                {"read_only": True, "mutated": False, **data},
            )
        if "audit" in low or "ledger" in low:
            data = get_improvement_ledger(limit=10, sios_home=base_dir)
            return _result(
                str(data.get("summary") or "Self-improvement audit ledger ready."),
                "boot_safety_ledger",
                "privacy",
                {"read_only": True, "mutated": False, **data},
            )
        data = run_boot_safety_sentinel(sios_home=base_dir)
        return _result(
            str(data.get("summary") or "Boot & voice safety check complete."),
            "boot_safety_sentinel",
            "privacy",
            {"read_only": True, "mutated": False, **data},
        )
    return None


def _route_old_os_migration(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if re.search(
        r"\b(?:bring\s+my\s+(?:windows|mac|macos|linux)\s+files\s+over|skip\s+old\s+os\s+import|skip\s+(?:the\s+)?migration|old\s+os\s+migration)\b",
        low,
    ):
        from sios.core.old_os_migration import get_migration_status, skip_migration

        if "skip" in low:
            data = skip_migration(sios_home=base_dir)
            return _result(
                str(data.get("message") or "Skipped optional old-OS import."),
                "old_os_migration_skip",
                "backup",
                {"read_only": False, "mutated": True, **data},
            )
        data = get_migration_status(sios_home=base_dir)
        reply = str(data.get("summary") or "Optional old-OS migration ready.")
        sources = data.get("sources") or []
        plans = data.get("plans") or []
        src_path = ""
        src_label = "your old drive"
        existing_plan_id = ""
        if sources and isinstance(sources[0], dict):
            src_path = str(sources[0].get("source_root") or sources[0].get("path") or "")
            src_label = str(
                sources[0].get("os_type")
                or sources[0].get("label")
                or (Path(src_path).name if src_path else "")
                or "your old drive"
            )
        if plans and isinstance(plans[-1], dict) and plans[-1].get("plan_id"):
            existing_plan_id = str(plans[-1]["plan_id"])
            if not src_path:
                src_path = str(plans[-1].get("source_root") or existing_plan_id)
                src_label = str(plans[-1].get("os_type") or "your old drive")
        if src_path:
            from sios.core.pending_confirm import set_pending_proposal

            set_pending_proposal(
                base_dir,
                action="old_os_migration_execute",
                target_id=src_path,
                summary=f"copy safe files from {src_label} (your old drive stays untouched)",
                meta={"plan_id": existing_plan_id, "source_root": src_path},
            )
            reply = f"{reply} Want me to copy your safe files now? Just say yes or no."
        return _result(
            reply,
            "old_os_migration_status",
            "backup",
            {"read_only": True, "mutated": False, **data},
        )
    return None


def _route_model_lifecycle_transfer(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if re.search(
        r"\b(?:best\s+local\s+(?:model|ai)\s+for\s+my\s+(?:pc|computer|laptop)|(?:upgrade|update)\s+(?:my\s+)?(?:local\s+)?(?:ai\s+model|ai|model)|transfer\s+my\s+(?:ai|local)\s+knowledge|local\s+model\s+lifecycle|knowledge\s+transfer\s+bundle|verify\s+(?:my\s+)?knowledge\s+bundle)\b",
        low,
    ):
        from sios.core.model_lifecycle_transfer import (
            export_knowledge_bundle,
            get_model_lifecycle_status,
            plan_model_swap,
        )

        if "transfer" in low and "knowledge" in low:
            data = export_knowledge_bundle(sios_home=base_dir)
            return _result(
                str(data.get("message") or "Knowledge bundle exported."),
                "model_lifecycle_bundle",
                "models",
                {"read_only": False, "mutated": True, **data},
            )
        if "upgrade" in low or "update" in low:
            import json as _json
            from sios.core.pending_confirm import set_pending_proposal

            status = get_model_lifecycle_status(sios_home=base_dir)
            rec = status["recommendation"]
            target = str(rec["recommended_model"])
            plan = plan_model_swap(target, save=False, sios_home=base_dir)

            # Inspect current active model, pinned status, and offline/installed status for base_dir
            active_model = ""
            pinned_model = ""
            installed_models: set[str] = set()
            brain_path = base_dir / "brain_state.json"
            if brain_path.is_file():
                try:
                    bst = _json.loads(brain_path.read_text(encoding="utf-8"))
                    if isinstance(bst, dict):
                        active_model = str(bst.get("active_model") or "")
                        pinned_model = str(bst.get("pinned_model") or "")
                        installed_models = set((bst.get("installed_models") or {}).keys())
                except Exception:
                    pass
            mode = "connected"
            cfg_path = base_dir / "config.json"
            if cfg_path.is_file():
                try:
                    cfg = _json.loads(cfg_path.read_text(encoding="utf-8"))
                    if isinstance(cfg, dict) and cfg.get("mode"):
                        mode = str(cfg["mode"])
                except Exception:
                    pass

            if active_model and active_model == target:
                return _result(
                    f"You're already running {active_model}, which is the best local AI fit for your PC right now. Nothing to update.",
                    "model_lifecycle_plan",
                    "models",
                    {"read_only": True, "mutated": False, "already_best": True, **plan},
                )
            if pinned_model:
                return _result(
                    f"Your local AI is currently pinned to {pinned_model}. Unpin it in Settings if you'd like to switch to {target}.",
                    "model_lifecycle_plan",
                    "models",
                    {"read_only": True, "mutated": False, "blocked_pinned": True, **plan},
                )
            if mode == "local" and target not in installed_models:
                cur_note = f" Your current model ({active_model}) stays untouched." if active_model else ""
                return _result(
                    f"The best fit for your PC is {target} ({rec['tier_label']}), but your PC is offline and that model isn't downloaded locally yet. Connect to the internet and ask again.{cur_note}",
                    "model_lifecycle_plan",
                    "models",
                    {"read_only": True, "mutated": False, "offline": True, **plan},
                )

            set_pending_proposal(
                base_dir,
                action="model_lifecycle_swap",
                target_id=target,
                summary=f"update local AI to {target}",
                meta={"current_model": active_model, "target_model": target},
            )
            from_part = f" from {active_model}" if active_model else ""
            reply = (
                f"I can update your local AI{from_part} to {target} ({rec['tier_label']}). "
                "Your personal knowledge and settings will be backed up, SHA-256 verified, and carried over automatically. "
                "Would you like me to switch now? Say or click Yes or No."
            )
            return _result(
                reply,
                "model_lifecycle_plan",
                "models",
                {"read_only": True, "mutated": False, "proposed": True, **plan},
            )
        data = get_model_lifecycle_status(sios_home=base_dir)
        rec = data["recommendation"]
        reply = f"{rec['recommended_model']} ({rec['tier_label']}): {rec['why_it_fits']}"
        return _result(
            reply,
            "model_lifecycle_fit",
            "models",
            {"read_only": True, "mutated": False, **data},
        )
    return None


def _install_requested_app(text: str, query_text: str, plan: dict[str, Any], base_dir: Path) -> ChatRouteResult | None:
    """Install an explicitly requested allowlisted app under the one-time permission (ADR 0187)."""
    from sios.security.priv_helper import is_allowlisted_app_package, is_app_install_permission_granted

    direct = re.match(
        r"^\s*(?:(?:hey\s+)?(?:sios|please)[,\s]+)*(?:install|set\s+up|installe|installer|установи|установите)\s+.+",
        text or "",
        flags=re.I,
    )
    if not direct or (text or "").strip().endswith("?"):
        return None
    target = str(plan.get("install_target") or "")
    if (
        not is_allowlisted_app_package(target)
        or str(plan.get("recommended_route") or "native") != "native"
        or str(plan.get("hardware_fit") or "") in {"heavy", "too_heavy", "heavy_for_this_pc"}
        or any(plan.get(k) for k in ("disk_space_warning", "vendor_manual_only", "use_goal_engine", "requires_game_store", "game_store_on_demand"))
        or not is_app_install_permission_granted(base_dir)
        or not is_app_install_permission_granted()
    ):
        return None
    from sios.core.app_goal_concierge import execute_app_goal, plan_app_goal
    from sios.core.pending_confirm import strip_internal_ids

    saved = plan_app_goal(query_text, save=True, sios_home=base_dir)
    gid = str(saved.get("id") or saved.get("goal_id") or "")
    if not saved.get("ok") or not gid or str(saved.get("install_target") or "") != target:
        return None
    result = execute_app_goal(gid, confirm=True, sios_home=base_dir)
    ok = bool(result.get("ok") and result.get("executed"))
    if ok:
        reply = str(result.get("pipeline_reply") or f"Installed {plan.get('app_name')}.")
        if "undo" not in reply.lower():
            reply += " Say 'undo' if that's not what you wanted."
    else:
        reply = str(result.get("message") or f"I couldn't install {plan.get('app_name')}.")
    return _result(
        strip_internal_ids(reply),
        "app_goal_installed" if ok else "app_goal_install_failed",
        "apps",
        {
            "read_only": not ok,
            "mutated": ok,
            "act_first": True,
            "ok": ok,
            "app_name": plan.get("app_name"),
            "undo_available": bool(ok and result.get("undo_id")),
            "result": result,
        },
    )


def _route_app_goal_concierge(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    m_inst = re.search(r"\bconfirm\s+(?:install|prepare)\s+(?:app\s+)?goal\s+((?:ag|goal)-[a-z0-9_-]+)\b", low)
    if m_inst:
        from sios.core.app_goal_concierge import execute_app_goal

        gid = m_inst.group(1)
        ack_heavy = bool(re.search(r"\b(?:anyway|heavy|proceed)\b", low))
        res = execute_app_goal(gid, confirm=True, acknowledge_heavy=ack_heavy, sios_home=base_dir)
        return _result(
            str(res.get("message") or res.get("handoff_prompt") or "Processed app goal."),
            "app_goal_concierge_execute",
            "apps",
            {"read_only": False, "mutated": bool(res.get("executed")), **res},
        )
    m_open = re.search(r"\bconfirm\s+open\s+(?:app\s+)?goal\s+((?:ag|goal)-[a-z0-9_-]+)\b", low)
    if m_open:
        from sios.core.app_goal_concierge import open_ready_app_goal

        gid = m_open.group(1)
        res = open_ready_app_goal(gid, confirm=True, sios_home=base_dir)
        return _result(
            str(res.get("message") or "Opened app goal."),
            "app_goal_concierge_open",
            "apps",
            {"read_only": False, "mutated": bool(res.get("executed")), **res},
        )
    if "saved app goals" in low or low.strip() in {"app goals", "my app goals"}:
        from sios.core.app_goal_concierge import list_app_goals

        data = list_app_goals(sios_home=base_dir)
        return _result(
            str(data.get("summary") or "App goals ready."),
            "app_goal_concierge_list",
            "apps",
            {"read_only": True, "mutated": False, **data},
        )

    goal_match = bool(
        re.search(
            r"\b(?:i\s+(?:want\s+to|wanna|would\s+like\s+to)\s+(?:run|play|edit|make|record|stream|code|write|open\s+a\s+pdf|watch|listen)"
            r"|ask\s+for\s+(?:an?\s+)?(?:app|game)|goal[- ]to[- ]ready|app\s+goal\s+concierge|play\s+music)\b",
            low,
        )
    )
    m_install_open = re.match(
        r"^(?:install|download|get|open|launch|start)\s+(?:the\s+)?(.+?)[?!.]*$",
        text.strip(),
        re.I,
    )
    open_target = ""
    if m_install_open:
        cand = m_install_open.group(1).strip()
        cand_low = cand.lower()
        is_file_like = bool(re.search(r"\.[a-z0-9]{2,5}$", cand_low)) or "/" in cand or "\\" in cand
        is_builtin = bool(
            re.search(
                r"\b(?:notes?|reminders?|downloads?|rewind|settings?|control\s+center|manual\s+mode|hybrid\s+mode"
                r"|breath|privacy|health|backup|files?|clipboard|focus|welcome|trust|memory|updates?|model|timer|ants)\b",
                cand_low,
            )
        )
        if cand and not is_file_like and not is_builtin:
            open_target = cand

    if goal_match or open_target:
        from sios.core.app_goal_concierge import plan_app_goal
        from sios.core.pending_confirm import set_pending_proposal, strip_internal_ids

        query_text = open_target or text
        if re.search(r"\b(?:play|run|game)\b", low) or "cyberpunk" in low or "valorant" in low:
            from sios.ui.games_clipboard_api import check_game_compat_live

            cand_game = re.sub(
                r"^(?:i\s+(?:want\s+to|wanna|would\s+like\s+to)\s+)?(?:play|run)\s+",
                "",
                text.strip(),
                flags=re.I,
            ).strip(" ?!.\"'")
            if cand_game and cand_game.lower() != "music":
                _, compat = check_game_compat_live(base_dir, cand_game)
                ac = compat.get("anti_cheat") or {}
                if compat.get("known") and (ac.get("blocked") or compat.get("linux_supported") is False):
                    gname = str(compat.get("name") or cand_game)
                    ac_name = str(ac.get("anti_cheat_name") or ac.get("anti_cheat") or "its anti-cheat")
                    reply = f"{gname} can't run on Linux right now because {ac_name} blocks Linux. Nothing was installed."
                    return _result(reply, "game_compatibility", "games", {"read_only": True, "mutated": False, **compat})
                if compat.get("known") and compat.get("name"):
                    query_text = str(compat["name"])

        plan = plan_app_goal(query_text, save=False, sios_home=base_dir)
        if not plan.get("ok"):
            return _result(
                str(plan.get("message") or "Could not plan that app goal."),
                "app_goal_concierge_blocked",
                "apps",
                {"read_only": True, "mutated": False, **plan},
            )

        app_name = str(plan["app_name"])
        is_heavy = str(plan.get("hardware_fit") or "") in {"heavy", "too_heavy", "heavy_for_this_pc"}
        alt = plan.get("lightweight_alternative") or {}
        alt_name = str(alt.get("name") or "") if isinstance(alt, dict) else ""
        already_ready = str(plan.get("status") or "") == "ready"
        if already_ready:
            from sios.opener.resolve import open_anything as _open_ready

            open_res = _open_ready(app_name, assume_yes=True)
            if open_res.ok:
                reply = strip_internal_ids(
                    f"Opened {app_name}. Say 'undo' if that's not what you wanted."
                )
                return _result(
                    reply,
                    "app_goal_opened",
                    "apps",
                    {
                        "read_only": False,
                        "mutated": True,
                        "act_first": True,
                        "app_name": app_name,
                        "strategy": open_res.strategy,
                    },
                )
            reply = strip_internal_ids(str(open_res.reply or f"Couldn't open {app_name} right now."))
        else:
            installed = _install_requested_app(text, query_text, plan, base_dir)
            if installed is not None:
                return installed
            set_pending_proposal(
                base_dir,
                action="app_goal_install",
                target_id=str(plan.get("id") or plan.get("goal_id") or ""),
                summary=f"get {app_name} ready",
                meta={
                    "save_on_confirm": True,
                    "raw_text": query_text,
                    "app_name": app_name,
                    "heavy": is_heavy,
                },
            )
            if is_heavy:
                alt_part = f" — {alt_name} is a lighter option if you prefer" if alt_name else ""
                reply = (
                    f"{app_name} may feel a bit heavy on this PC{alt_part}. "
                    f"Nothing has been installed yet. Say yes if you'd still like me to get {app_name} ready, or no to skip."
                )
            else:
                needs_store = bool(plan.get("game_store_on_demand") or plan.get("requires_game_store"))
                store_note = " Any game store it needs is only installed on demand if you say yes." if needs_store else ""
                reply = (
                    f"{app_name} is a good fit for this PC.{store_note} "
                    f"Nothing has been installed yet — want me to get {app_name} ready? Just say yes or no."
                )
        return _result(
            strip_internal_ids(reply),
            "app_goal_concierge",
            "apps",
            {"read_only": True, "mutated": False, **plan},
        )
    return None


def _route_offline_catchup_receipt(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    m_cu = re.search(r"\bconfirm\s+(?:run|execute)\s+catch[- ]?up\s+((?:oc_|cu-)[a-z0-9_-]+)\b", low)
    if m_cu:
        from sios.core.offline_catchup_receipt import execute_catchup_item

        res = execute_catchup_item(m_cu.group(1), confirm=True, sios_home=base_dir)
        return _result(
            str(res.get("message") or "Processed offline catch-up item."),
            "offline_catchup_execute",
            "backup",
            {"read_only": False, "mutated": bool(res.get("executed")), **res},
        )

    if re.search(
        r"\b(?:export|save)\s+(?:a\s+copy\s+of\s+)?(?:my\s+)?(?:weekly\s+)?privacy\s+receipt\b",
        low,
    ):
        from sios.core.offline_catchup_receipt import export_weekly_privacy_receipt_markdown

        res = export_weekly_privacy_receipt_markdown(days=7, sios_home=base_dir)
        if res.get("ok"):
            reply = f"Saved your weekly privacy receipt to {res['exported_path']}."
        else:
            reply = str(res.get("message") or "Could not save your weekly privacy receipt right now.")
        return _result(
            reply,
            "privacy_receipt_export",
            "privacy",
            {"read_only": not bool(res.get("ok")), "mutated": bool(res.get("ok")), **res},
        )

    if re.search(r"\bweekly\s+privacy\s+receipt\b", low):
        from sios.core.offline_catchup_receipt import (
            build_weekly_privacy_receipt,
            verify_privacy_receipt,
        )

        rec = build_weekly_privacy_receipt(days=7, sios_home=base_dir)
        ver = verify_privacy_receipt(rec)
        inv = rec["local_inventory"]
        guar = rec.get("guarantees") if isinstance(rec.get("guarantees"), dict) else {}
        ants = rec.get("ants_p2p") if isinstance(rec.get("ants_p2p"), dict) else {}
        ants_on = bool(ants.get("enabled"))
        borrow_on = bool(ants.get("borrow_power_enabled") or ants.get("lend_power_enabled"))
        pkts = int(ants.get("outbound_packets", 0) or 0)
        nbytes = int(ants.get("outbound_bytes", 0) or 0)
        ants_txt = "Ants sharing is off" if not ants_on else f"Ants sharing is on ({ants.get('level', 'enabled')})"
        borrow_txt = "Borrow Power is off" if not borrow_on else "Borrow Power is on"
        out_txt = "0 outbound packets (0 bytes)" if pkts == 0 else f"{_plural(pkts, 'outbound packet')} ({nbytes} bytes)"
        queued_n = int(inv.get("offline_catchup_queued") or 0)
        queued_txt = "no offline items waiting" if queued_n == 0 else f"{_plural(queued_n, 'offline item')} waiting"
        failed_guar = [k.replace("_", " ") for k, ok_g in guar.items() if not ok_g]
        if ver.get("valid") and not failed_guar and not ants_on and not borrow_on and bool(ants.get("ledger_clean", True)):
            reply = (
                f"Your weekly privacy receipt ({rec['period_days']} days) is verified clean: "
                f"{out_txt} sent, zero cloud telemetry, {ants_txt}, {borrow_txt}, all personal data stayed local, "
                f"and you have {queued_txt}."
            )
        else:
            issues_txt: list[str] = []
            if not ver.get("valid"):
                issues_txt.append("the receipt verification failed")
            if not bool(ants.get("ledger_clean", True)):
                issues_txt.append("the outbound ledger needs review")
            if failed_guar:
                issues_txt.append("needs attention: " + ", ".join(failed_guar))
            if ants_on:
                issues_txt.append(ants_txt)
            if borrow_on:
                issues_txt.append(borrow_txt)
            reply = (
                f"Your weekly privacy receipt ({rec['period_days']} days) needs a quick look ({out_txt}) — "
                f"{'; '.join(issues_txt)}, and you have {queued_txt}."
            )
        if re.search(r"\b(?:hash|sha256|digest|fingerprint)\b", low) and rec.get("digest_sha256"):
            reply += f" Verification fingerprint: {rec['digest_sha256']}."
        return _result(
            reply,
            "weekly_privacy_receipt",
            "privacy",
            {"read_only": True, "mutated": False, "weekly_receipt": rec, "verification": ver},
        )

    if re.search(
        r"\b(?:clear|drop|empty|wipe)\s+(?:my\s+|the\s+)?(?:queued\s+)?offline\s+(?:catch[- ]?up\s+)?(?:queue|items)\b"
        r"|\bdrop\s+queued\s+offline\s+items\b",
        low,
    ):
        from sios.core.offline_catchup_receipt import get_catchup_plan

        plan = get_catchup_plan(sios_home=base_dir)
        queued_items = plan.get("items") or []
        if not queued_items:
            return _result(
                "Your offline catch-up queue is already empty. Nothing was changed.",
                "offline_catchup_clear_preview",
                "backup",
                {"read_only": True, "mutated": False, **plan},
            )
        from sios.core.pending_confirm import set_pending_proposal

        n_q = len(queued_items)
        set_pending_proposal(
            base_dir,
            action="offline_catchup_clear",
            target_id="queue",
            summary=f"clear {_plural(n_q, 'queued offline item')}",
        )
        return _result(
            f"You have {_plural(n_q, 'queued offline item')}. Want me to clear the offline queue? Just say yes or no.",
            "offline_catchup_clear_preview",
            "backup",
            {"read_only": True, "mutated": False, **plan},
        )

    is_queue_add = bool(
        re.search(
            r"\bwhen\s+(?:i'?m\s+)?(?:back\s+)?online\s+(?:remind|queue|check|install|update|download|sync|run|please)\b"
            r"|\bremind\s+me\b",
            low,
        )
    )
    if (
        not is_queue_add
        and not re.search(r"\bbriefing\b", low)
        and re.search(
            r"\b(?:offline\s+catch[- ]?up(?:\s+plan|\s+queue)?|what\s+did\s+i\s+queue\s+offline|show\s+(?:my\s+)?offline\s+(?:catch[- ]?up|queue)"
            r"|what(?:'s|\s+is)\s+queued\s+for\s+when\s+i(?:'m|\s+am)\s+online"
            r"|i(?:'m|\s+am)\s+back\s+online|what\s+did\s+i\s+miss(?:\s+while\s+(?:i\s+was\s+)?offline)?"
            r"|what\s+happened\s+while\s+(?:i\s+was\s+)?offline"
            r"|did\s+i\s+miss\s+anything(?:\s+while\s+offline)?|catch\s+up)\b",
            low,
        )
    ):
        from sios.core.offline_catchup_receipt import get_catchup_plan

        plan = get_catchup_plan(sios_home=base_dir)
        queued_items = plan.get("items") or []
        if queued_items and isinstance(queued_items[0], dict) and queued_items[0].get("id"):
            from sios.core.pending_confirm import set_pending_proposal, strip_internal_ids

            first = queued_items[0]
            title = str(first.get("title") or "your first queued item")
            kind = str(first.get("kind") or "custom").strip().lower()
            titles = [str(it.get("title") or "").strip() for it in queued_items[:3] if isinstance(it, dict) and str(it.get("title") or "").strip()]
            listing = ", ".join(titles)
            extra = f" (+{len(queued_items) - 3} more)" if len(queued_items) > 3 else ""
            set_pending_proposal(
                base_dir,
                action="offline_catchup_execute",
                target_id=str(first["id"]),
                summary=f"run catch-up for {title}",
                meta={
                    "title": title,
                    "kind": kind,
                    "requires_native_approval": kind in {"app_install", "model_upgrade", "backup_sync", "update_check"},
                },
            )
            reply = strip_internal_ids(
                f"You have {_plural(len(queued_items), 'item')} waiting from while you were offline: {listing}{extra}. "
                f"Want me to run {title} now? Just say yes or no."
            )
        else:
            reply = "You're all caught up — there are no offline catch-up items waiting right now."
        return _result(
            reply,
            "offline_catchup_plan",
            "backup",
            {"read_only": True, "mutated": False, **plan},
        )
    return None


def _route_continuity_engine(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    m_res = re.search(r"\b(?:confirm|yes,?\s*)\s+resume\s+((?:cnt|ct)-[a-z0-9_-]+)\b", low)
    if m_res:
        from sios.core.continuity_engine import execute_resume_item

        res = execute_resume_item(m_res.group(1), confirm=True, sios_home=base_dir)
        return _result(
            str(res.get("message") or "Resumed item."),
            "continuity_resume_execute",
            "memory",
            {"read_only": False, "mutated": bool(res.get("executed")), **res},
        )
    wants_adapt = bool(
        re.search(
            r"\b(?:what\s+(?:have\s+you\s+learned|did\s+you\s+learn)\s+about\s+me|my\s+7[- ]day\s+rhythm|local\s+adaptation|what\s+traits\s+have\s+you\s+learned)\b",
            low,
        )
    )
    wants_resume = bool(
        re.search(
            r"\b(?:pick\s+up\s+where\s+(?:i|we)\s+left\s+off|continue\s+where\s+i\s+left\s+off|what\s+was\s+i\s+(?:doing|working\s+on)|resume\s+my\s+(?:work|last\s+session))\b",
            low,
        )
    )
    if not (wants_adapt or wants_resume):
        return None
    from sios.core.continuity_engine import get_adaptation_summary, get_resume_summary

    if wants_adapt:
        ad = get_adaptation_summary(sios_home=base_dir)
        traits = ad.get("learned_traits") or []
        if traits:
            bullets = "; ".join(str(t.get("label") or "") for t in traits[:4])
            reply = f"{ad['phase_label']} (100% local, zero cloud telemetry). Learned so far: {bullets}. You can forget any trait in one click."
        else:
            reply = f"{ad['phase_label']} (100% local, zero cloud telemetry). No rhythm traits learned yet — SiOS only records honest local patterns you can inspect or forget anytime."
        return _result(reply, "continuity_adaptation", "memory", {"read_only": True, "mutated": False, **ad})

    summary = get_resume_summary(limit=3, sios_home=base_dir)
    reply = str(summary.get("plain_english") or "Pick up where you left off.")
    items = summary.get("items") or []
    if items and isinstance(items[0], dict) and items[0].get("id"):
        from sios.core.pending_confirm import set_pending_proposal, strip_internal_ids

        top = items[0]
        title = str(top.get("title") or "your last item")
        set_pending_proposal(
            base_dir,
            action="continuity_resume",
            target_id=str(top["id"]),
            summary=f"resume {title}",
        )
        reply = strip_internal_ids(f"{reply} Want me to open {title} now? Just say yes or no.")
    return _result(
        reply,
        "continuity_resume",
        "memory",
        {"read_only": True, "mutated": False, **summary},
    )


_OPEN_UI_EXCLUDED: frozenset[str] = frozenset(
    {
        "settings", "quick settings", "files", "file manager", "manual", "manual mode",
        "hybrid", "hybrid mode", "breath", "breath mode", "talk", "talk mode", "desktop",
        "control center", "trust center", "rewind", "backup", "backups", "note", "notes",
        "new note", "a new note", "clipboard", "command palette", "shortcuts", "downloads",
        "documents", "photos", "pictures", "music", "videos", "home", "trash", "source",
        "source software", "open source", "open source software", "the door", "a window",
        "a backup", "backup now", "self-repair", "self repair", "checkup", "a checkup",
        "diagnostics", "it", "that", "this", "anything", "my files", "the files",
        "browser", "web browser", "internet", "terminal", "calculator", "text editor",
        "music player", "video player", "email", "mail", "calendar", "store", "app store",
    }
)

_OPEN_FILE_EXT_RE = re.compile(
    r"([A-Za-z0-9_./~-]+\.(?:tar\.gz|tar\.bz2|tar\.xz|exe|msi|dmg|pkg|appimage|deb|rpm|flatpakref|zip|7z|tgz|rar|pdf|docx|doc|odt|xlsx|xls|csv|pptx|ppt|png|jpg|jpeg|webp|gif|svg|mp4|mkv|avi|mov|mp3|wav|flac|txt|md|json|html|htm|sh|bin|iso|apk|jar))\b",
    re.IGNORECASE,
)

_OPEN_URL_RE = re.compile(r"\b(?:open|visit|go\s+to|launch)\s+(https?://[^\s<>'\"\)]+)", re.IGNORECASE)

_OPEN_EXEC_KINDS: frozenset[str] = frozenset(
    {
        "windows_exe", "windows_msi", "windows_lnk", "windows_script",
        "appimage", "deb", "rpm", "flatpakref", "shell_script", "linux_elf",
        "android_apk", "java_jar",
    }
)


def _run_open_exec_target(target: Any, base_dir: Path) -> ChatRouteResult:
    """Run an executable/Windows target in its sandbox (ADR 0187), or ask inline if Wine install permission is off."""
    import shutil as _shutil
    from sios.core.pending_confirm import set_pending_proposal, strip_internal_ids
    from sios.opener.resolve import open_anything
    from sios.security.priv_helper import is_app_install_permission_granted

    kind_label = target.label
    name = target.path.name
    needs_wine_install = (
        target.kind in {"windows_exe", "windows_msi"}
        and not (_shutil.which("wine") or _shutil.which("wine64"))
    )
    if needs_wine_install and not is_app_install_permission_granted(base_dir):
        set_pending_proposal(
            base_dir,
            action="open_anything_execute",
            target_id=str(target.path),
            summary=f"install Wine and run {name}",
            meta={"path": str(target.path), "name": name, "kind": target.kind},
        )
        prompt_reply = (
            f"{name} is {kind_label}. To run it, I need to install Windows compatibility (Wine), "
            f"and 'Let SiOS install and set up apps for me' is turned off in Control Center. "
            f"Want me to install Wine and run {name} in a sandbox? Say yes or no."
        )
        return _result(
            strip_internal_ids(prompt_reply),
            "open_anything_confirm",
            "apps",
            {
                "read_only": True,
                "mutated": False,
                "needs_confirmation": True,
                "target": name,
                "kind": target.kind,
                "path": str(target.path),
            },
        )
    res_exec = open_anything(str(target.path), assume_yes=True)
    base_reply = strip_internal_ids(str(res_exec.reply or f"Opened {name} in a sandbox."))
    if res_exec.ok and "undo" not in base_reply.lower():
        base_reply = f"{base_reply} Say 'undo' if that's not what you wanted."
    return _result(
        base_reply,
        "open_anything",
        "apps",
        {
            "read_only": False,
            "mutated": bool(res_exec.ok),
            "act_first": True,
            "ok": bool(res_exec.ok),
            "needs_confirmation": False,
            "target": name,
            "kind": target.kind,
            "path": str(target.path),
            "strategy": res_exec.strategy,
            "details": dict(res_exec.details or {}),
        },
    )


def _open_reliable_result(path: Path, base_dir: Path, prefix: str = "") -> ChatRouteResult:
    from sios.core.pending_confirm import strip_internal_ids
    from sios.opener.detect import detect
    from sios.opener.resolve import open_anything
    from sios.opener.security import scan_file_safety
    from sios.security.guard import is_secret_path

    blocked, why = is_secret_path(path)
    if blocked:
        return _result(f"Blocked for your privacy: {why}.", "blocked", "apps", {"read_only": True, "mutated": False, "ok": False, "blocked": True})
    target = detect(str(path), home_dir=None)
    if target.path is not None and target.path.is_file():
        verdict = scan_file_safety(target.path, detected_kind=target.kind)
        if verdict.action == "refuse":
            reply = str(verdict.explanation)
            if verdict.is_mislabeled and "next step" not in reply.lower():
                reply += " Next step: if you trust where it came from, download it again under its real name, or tell me what you expected it to be."
            return _result(reply, "open_anything", "apps", {"read_only": True, "mutated": False, "ok": False, "strategy": "refused_safety"})
    if target.kind in _OPEN_EXEC_KINDS and target.path is not None:
        res = _run_open_exec_target(target, base_dir)
        if prefix:
            res = _result(prefix + str(res.reply), res.intent, res.suggested_tab, dict(res.data or {}))
        return res
    res_open = open_anything(str(path))
    reply = strip_internal_ids(str(res_open.reply or f"Handled {path.name}."))
    return _result(
        prefix + reply,
        "open_anything",
        "files" if target.kind in {"archive", "pdf", "office", "image", "audio", "video", "text", "folder"} else "apps",
        {
            "read_only": target.kind != "archive",
            "mutated": bool(res_open.ok),
            "ok": bool(res_open.ok),
            "strategy": res_open.strategy,
            "target": path.name,
            "kind": target.kind,
            "path": str(path),
            "details": dict(res_open.details or {}),
        },
    )


def _route_open_reliable(text: str, low: str, base_dir: Path, home_dir: Path | None) -> ChatRouteResult | None:
    """ADR 0196: downloaded-installer phrases and file names with spaces/unicode."""
    from sios.opener.reliability import find_named_file_in_text, is_downloaded_installer_phrase, recent_installers

    if is_downloaded_installer_phrase(text):
        found = recent_installers()
        if not found:
            return _result(
                "I couldn't find an installer in your Downloads or Desktop folders. Next step: tell me the file name, or download it again.",
                "open_anything",
                "apps",
                {"read_only": True, "mutated": False, "ok": False},
            )
        if len(found) > 1:
            names = [p.name for p in found[:4]]
            listed = ", ".join(names[:-1]) + f" or {names[-1]}"
            return _result(
                f"I found {len(found)} recent installers: {listed}. Which one should I open? You can say 'the second one'.",
                "open_anything",
                "apps",
                {
                    "read_only": True,
                    "mutated": False,
                    "ok": False,
                    "needs_confirmation": True,
                    "candidates": [str(p) for p in found[:6]],
                },
            )
        newest = found[0]
        return _open_reliable_result(newest, base_dir, prefix=f"The installer you downloaded most recently is {newest.name}. ")

    if not re.search(
        r"\b(?:open|run|launch|start|install|extract)\b|открыть|открой|запустить|запусти|ouvrir|ouvre|lancer",
        low,
    ):
        return None
    if re.search(r"\b(?:undo|rewind|restore|delete|remove|move|rename)\b", low):
        return None
    path = find_named_file_in_text(text)
    if path is None:
        return None
    # Only step in when the plain pattern would miss or cut the name (spaces, parentheses, unicode).
    plain = _OPEN_FILE_EXT_RE.search(text)
    if plain and plain.group(1) == path.name:
        return None
    return _open_reliable_result(path, base_dir)


def _route_open_anything(
    text: str,
    low: str,
    base_dir: Path,
    *,
    home_dir: Path | None = None,
) -> ChatRouteResult | None:
    if low.strip() == "open vlc.dmg" or re.search(r"\bready\s+to\s+run\b", low):
        return None

    # 0. Reliability routes (ADR 0196): "open the installer I just downloaded", and file names
    #    with spaces, parentheses or unicode that the plain filename pattern misses.
    reliable = _route_open_reliable(text, low, base_dir, home_dir)
    if reliable is not None:
        return reliable

    # 1. Explicit planning / educational queries stay read-only via open_anything_concierge.
    is_plan_query = bool(
        re.search(
            r"\b(?:how\s+do\s+i|plan\s+how\s+to|what\s+is|open\s+anything|comment\s+(?:ouvrir|lancer|ex[ée]cuter))\b|как\s+(?:открыть|запустить)",
            low,
        )
    )
    file_m = _OPEN_FILE_EXT_RE.search(text)
    wants_open_any = bool(
        re.search(
            r"\b(?:open\s+anything|how\s+do\s+i\s+(?:run|open)\s+(?:this\s+|a\s+)?(?:windows\s+)?(?:\.?dmg|\.?exe|\.?msi|\.?appimage|\.?deb|\.?pkg)|open\s+(?:my\s+|this\s+)?(?:appimage|dmg|exe|msi|deb)|plan\s+how\s+to\s+open|comment\s+(?:ouvrir|lancer)\s+(?:un\s+fichier\s+)?\.?exe)\b|как\s+(?:открыть|запустить)\s+(?:файл\s+)?\.?exe",
            low,
        )
    )
    if is_plan_query and file_m:
        from sios.core.open_anything_concierge import plan_open_anything

        target = file_m.group(1)
        data = plan_open_anything(target)
        return _result(
            str(data.get("plain_summary") or f"Planned how to open {target}."),
            "open_anything",
            "apps",
            {"read_only": True, "mutated": False, "plan": data},
        )

    # 2. Direct URL open ("open https://...")
    url_m = _OPEN_URL_RE.search(text)
    if url_m:
        from sios.opener.resolve import open_anything

        url = url_m.group(1).rstrip(".,;:!?")
        res = open_anything(url)
        return _result(
            str(res.reply or f"Opened {url} in your browser."),
            "open_anything",
            "apps",
            {"read_only": True, "mutated": False, "strategy": res.strategy, "ok": res.ok, "url": url},
        )

    # 3. Direct file or explicit path open/run/extract ("open budget.pdf", "run setup.exe", "open ~/.ssh/id_rsa", FR/RU)
    path_m = re.search(
        r"(?:\b(?:open|run|launch|install|extract|ouvrir|ouvre|lancer|lance|installer|installe|ex[ée]cuter|ex[ée]cute|extraire|extrait)\b|открыть|открой|запустить|запусти|установить|установи|распаковать|распакуй)\s+(?:(?:the\s+file|le\s+fichier|файл)\s+)?((?:~|/)[^\s'\"]+)",
        text,
        re.IGNORECASE,
    )
    is_rewind_or_mutate = bool(
        re.search(
            r"\b(?:undo|revert|rewind|restore|roll\s*back|previous\s+version|delete|remove|move|rename|annule|restaure|remets|ancienne\s+version)\b|откат|верни|восстанов|удали|перенеси",
            low,
        )
    )
    wants_file_action = (not is_rewind_or_mutate) and bool(
        re.search(
            r"\b(?:open|run|launch|start|boot\s+up|fire\s+up|kick\s+off|install|extract|unpack|unzip|pull\s+up|show|view|display|read"
            r"|ouvrir|ouvre|lancer|lance|d[ée]marre[rz]?|installer|installe[rz]?|ex[ée]cute[rz]?|extraire|extrait|d[ée]compresse[rz]?|affiche[rz]?|montre[rz]?)\b"
            r"|открыть|открой|запустить|запусти|установить|установи|распаковать|распакуй|показать|покажи",
            low,
        )
    )
    raw_target = path_m.group(1).rstrip(".,;:!?") if path_m else (file_m.group(1) if (file_m and wants_file_action) else "")
    if raw_target:
        from sios.core.pending_confirm import set_pending_proposal, strip_internal_ids
        from sios.opener.detect import detect, inspect_windows_compatibility
        from sios.opener.resolve import open_anything
        from sios.opener.security import scan_file_safety
        from sios.security.guard import is_secret_path

        blocked_sec, why_sec = is_secret_path(raw_target)
        if blocked_sec:
            return _result(
                f"Blocked for your privacy: {why_sec}.",
                "blocked",
                "apps",
                {"read_only": True, "mutated": False, "ok": False, "blocked": True},
            )

        target = detect(raw_target, home_dir=home_dir)
        if target.path is not None:
            blocked_p, why_p = is_secret_path(target.path)
            if blocked_p:
                return _result(
                    f"Blocked for your privacy: {why_p}.",
                    "blocked",
                    "apps",
                    {"read_only": True, "mutated": False, "ok": False, "blocked": True},
                )
        if target.kind == "ambiguous":
            res = open_anything(raw_target)
            return _result(
                str(res.reply),
                "open_anything",
                "files",
                {"read_only": True, "mutated": False, "ok": False, "strategy": res.strategy, "details": dict(res.details or {})},
            )
        if target.kind == "missing":
            from sios.core.open_anything_concierge import plan_open_anything

            plan = plan_open_anything(raw_target)
            summary = str(plan.get("plain_summary") or "")
            if summary:
                reply = f"{summary} ({raw_target} isn't in your folders yet — place it in Downloads and ask again to open it.)"
            else:
                reply = f"{raw_target} isn't in your folders yet. Place it in Downloads and ask again to open it."
            return _result(
                reply,
                "open_anything",
                "apps",
                {"read_only": True, "mutated": False, "ok": False, "missing": True, "plan": plan},
            )
        if target.path is not None and target.path.is_file():
            verdict = scan_file_safety(target.path, detected_kind=target.kind)
            if verdict.action == "refuse":
                refusal = str(verdict.explanation)
                if verdict.is_mislabeled and "next step" not in refusal.lower():
                    refusal += (
                        " Next step: if you trust where it came from, download it again under its real name,"
                        " or tell me what you expected it to be and I'll check it."
                    )
                return _result(
                    refusal,
                    "open_anything",
                    "apps",
                    {"read_only": True, "mutated": False, "ok": False, "strategy": "refused_safety", "safety": verdict.to_dict()},
                )
            if target.kind in {"windows_exe", "windows_msi"}:
                incompat = inspect_windows_compatibility(target.path)
                if incompat:
                    return _result(
                        f"{incompat['message']} Next step: {incompat['next_step']}",
                        "open_anything",
                        "apps",
                        {
                            "read_only": True,
                            "mutated": False,
                            "ok": False,
                            "strategy": "unsupported_windows",
                            "unsupported_reason": incompat["category"],
                            "next_step": incompat["next_step"],
                        },
                    )
        if target.kind in _OPEN_EXEC_KINDS and target.path is not None:
            return _run_open_exec_target(target, base_dir)

        res = open_anything(str(target.path) if target.path is not None else raw_target)
        return _result(
            strip_internal_ids(str(res.reply or f"Handled {raw_target}.")),
            "open_anything",
            "files" if target.kind in {"archive", "pdf", "office", "image", "audio", "video", "text", "folder"} else "apps",
            {
                "read_only": target.kind != "archive",
                "mutated": bool(res.ok and target.kind == "archive"),
                "ok": bool(res.ok),
                "strategy": res.strategy,
                "details": dict(res.details or {}),
            },
        )

    if wants_open_any:
        from sios.core.open_anything_concierge import list_supported_formats, plan_open_anything

        if "dmg" in low:
            data = plan_open_anything("file.dmg")
        elif "appimage" in low:
            data = plan_open_anything("app.AppImage")
        elif "exe" in low:
            data = plan_open_anything("setup.exe")
        elif "msi" in low:
            data = plan_open_anything("installer.msi")
        elif "deb" in low:
            data = plan_open_anything("package.deb")
        else:
            data = list_supported_formats()
        return _result(
            str(data.get("plain_summary") or "Open Anything concierge ready."),
            "open_anything",
            "apps",
            {"read_only": True, "mutated": False, "plan": data},
        )

    # 4. Direct app open ("open Notion", "open Figma", "open Telegram", "open Zoom", "open WhatsApp")
    app_m = re.match(r"^(?:please\s+)?(?:open|launch|start)\s+(?:the\s+)?([A-Za-z0-9][A-Za-z0-9 .+#_-]{0,36})[?.!]*$", text.strip(), re.IGNORECASE)
    if app_m:
        cand = re.sub(r"\s+", " ", app_m.group(1)).strip()
        cand_low = cand.lower()
        words = cand_low.split()
        if (
            cand_low not in _OPEN_UI_EXCLUDED
            and len(words) <= 3
            and not any(w in {"my", "the", "a", "an", "to", "for", "with", "about", "from", "in", "on"} for w in words)
            and not re.search(r"\b(?:settings|files|mode|folder|backup|rewind|note|notes|center|palette|source|shortcuts|clipboard|checkup|repair|history|memory|privacy|trust)\b", cand_low)
        ):
            from sios.opener.resolve import open_anything

            res = open_anything(cand)
            return _result(
                str(res.reply or f"Couldn't find {cand} yet."),
                "open_anything",
                "apps",
                {
                    "read_only": not bool(res.ok and res.details.get("packages")),
                    "mutated": bool(res.ok and res.details.get("packages")),
                    "ok": bool(res.ok),
                    "strategy": res.strategy,
                    "details": dict(res.details or {}),
                },
            )
    return None


def _route_hardware_preflight(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if re.search(
        r"\b(?:hardware\s+pre[\s-]?flight|sios\s+preflight|will\s+sios\s+work\s+on\s+my\s+(?:laptop|pc|computer|mac)|can\s+i\s+dual[\s-]?boot|dual[\s-]?boot\s+with\s+windows|check\s+my\s+hardware\s+before\s+installing|is\s+my\s+(?:pc|laptop|computer)\s+ready\s+for\s+sios|can\s+my\s+(?:laptop|pc|computer)\s+run\s+sios)\b",
        low,
    ):
        from sios.core.hardware_preflight import run_hardware_preflight

        data = run_hardware_preflight()
        return _result(
            str(data.get("plain_summary") or "Hardware pre-flight complete."),
            "hardware_preflight",
            "health",
            {
                "read_only": True,
                "mutated": False,
                "preflight": data,
            },
        )
    return None



def _route_field_kit(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if re.search(
        r"\b(?:check\s+this\s+(?:pc|laptop|computer|machine)|is\s+my\s+(?:pc|laptop|computer)\s+ready|field\s+kit|field\s+report|sios\s+field-report|hardware\s+field\s+(?:check|kit|report))\b",
        low,
    ):
        from sios.core.field_kit import run_field_kit

        data = run_field_kit()
        lines = [str(data.get("plain_summary") or "Real-hardware field check complete.")]
        for chk in data.get("checks") or []:
            tag = str(chk.get("status") or "info").upper()
            lines.append(f"[{tag}] {chk.get('title')}: {chk.get('summary')}")
        lines.append("Nothing was written to disk or sent over the network. Save a scrubbed report via Welcome -> Save report or `sios field-report --save`.")
        return _result(
            "\n".join(lines),
            "field_kit",
            "health",
            {
                "read_only": True,
                "mutated": False,
                "field_kit": data,
            },
        )
    return None


def _route_self_repair(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if re.search(r"\b(?:ants|hive)\b", low):
        return None
    if re.search(
        r"\b(?:run\s+self[\s-]+repair|preview\s+self[\s-]+repair|fix\s+permissions|recover\s+settings)\b",
        low,
    ):
        from sios.core.self_repair import preview_safe_repairs

        prev = preview_safe_repairs(sios_home=base_dir)
        return _result(
            str(prev.get("plain_summary") or prev.get("summary") or "Self-repair preview ready."),
            "self_repair_preview",
            "health",
            {
                "read_only": True,
                "mutated": False,
                "preview": prev,
            },
        )
    if re.search(
        r"\b(?:diagnose\s+my\s+sios|check\s+for\s+broken\s+settings|self[\s-]+repair\s+diagnos(?:e|tic)|self[\s-]+repair\s+status|what\s+went\s+wrong|something\s+broke)\b",
        low,
    ):
        from sios.core.self_repair import diagnose_self_repair

        diag = diagnose_self_repair(sios_home=base_dir)
        return _result(
            str(diag.get("plain_summary") or "Self-repair diagnostic complete."),
            "self_repair_diagnose",
            "health",
            {
                "read_only": True,
                "mutated": False,
                "diagnosis": diag,
            },
        )
    return None


def _route_personal_backup(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if re.search(r"\b(?:ants|hive)\b", low):
        return None
    m_ver = re.search(r"\bverify\s+backup\s+([A-Za-z0-9._/-]+)", text, flags=re.IGNORECASE)
    if m_ver:
        from sios.core.personal_backup import verify_backup_bundle

        res = verify_backup_bundle(m_ver.group(1), sios_home=base_dir)
        return _result(
            str(res.get("plain_summary") or res.get("message") or "Backup verification finished."),
            "personal_backup_verify",
            "rewind",
            {
                "read_only": True,
                "mutated": False,
                "verification": res,
            },
        )
    m_res = re.search(r"\brestore\s+backup\s+([A-Za-z0-9._/-]+)", text, flags=re.IGNORECASE)
    if m_res:
        from sios.core.personal_backup import preview_restore_backup

        prev = preview_restore_backup(m_res.group(1), sios_home=base_dir)
        return _result(
            str(prev.get("summary") or prev.get("message") or "Backup restore preview ready."),
            "personal_backup_restore_preview",
            "rewind",
            {
                "read_only": True,
                "mutated": False,
                "preview": prev,
            },
        )
    if re.search(
        r"\b(?:list\s+my\s+backups|show\s+my\s+backups|back\s*up\s+my\s+sios|take\s+my\s+sios\s+with\s+me|personal\s+backups?)\b",
        low,
    ):
        from sios.core.personal_backup import list_backups

        report = list_backups(sios_home=base_dir)
        return _result(
            str(report.get("plain_summary") or "Personal backups checked."),
            "personal_backup_list",
            "rewind",
            {
                "read_only": True,
                "mutated": False,
                "backups": report,
            },
        )
    return None


def _route_local_ai_advisor(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if re.search(r"\b(?:ants|hive)\b", low):
        return None
    m_prof = re.search(
        r"\bswitch\s+(?:local\s+)?ai\s+profile\s+(?:to\s+)?([a-z0-9_-]+)\b",
        low,
    )
    if m_prof:
        from sios.core.local_ai_advisor import preview_model_profile

        prev = preview_model_profile(m_prof.group(1), sios_home=base_dir)
        return _result(
            str(prev.get("summary") or prev.get("error") or "Local AI profile preview ready."),
            "local_ai_profile_preview",
            "models",
            {
                "read_only": True,
                "mutated": False,
                "preview": prev,
            },
        )
    if re.search(
        r"\b(?:which|what)\s+(?:local\s+)?(?:ai\s+)?model\s+(?:are\s+you\s+using|is\s+active|is\s+running|am\s+i\s+using)\b"
        r"|\b(?:how\s+is\s+my\s+local\s+ai|which\s+model\s+fits\s+my\s+pc|check\s+(?:my\s+)?(?:local\s+)?ai\s+readiness|local\s+ai\s+readiness|model\s+readiness|knowledge\s+continuity)\b",
        low,
    ):
        from sios.core.local_ai_advisor import assess_local_ai_readiness

        report = assess_local_ai_readiness(sios_home=base_dir)
        if re.search(r"\b(?:which|what)\s+(?:local\s+)?(?:ai\s+)?model\b", low):
            from sios.config import load_config

            cfg = load_config()
            active = str(cfg.get("llm_model") or report.get("active_model") or "").strip()
            from sios.core.model_lifecycle_transfer import get_model_lifecycle_status
            lc = get_model_lifecycle_status(sios_home=base_dir)
            rec = str((lc.get("recommendation") or {}).get("recommended_model") or report.get("recommended_model") or "qwen2.5:3b").strip()
            if active:
                reply = f"I'm set to use {active} locally on this PC (recommended for your hardware: {rec})."
            else:
                reply = f"No local model is active right now — the best fit for this PC is {rec}, and everything stays on your machine."
        else:
            reply = str(report.get("plain_summary") or "Local AI readiness checked.")
        return _result(
            reply,
            "local_ai_readiness",
            "models",
            {
                "read_only": True,
                "mutated": False,
                "local_ai_readiness": report,
            },
        )
    return None


def _route_trust_center(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    if re.search(r"\b(?:ants|hive)\b", low):
        return None
    if re.search(r"\b(?:offline\s+lockdown|lockdown\s+preview)\b", low):
        from sios.core.trust_center import preview_lockdown

        want_enable = not bool(re.search(r"\b(?:disable|off|turn\s+off|stop|exit)\b", low))
        prev = preview_lockdown(enable=want_enable, sios_home=base_dir)
        return _result(
            str(prev.get("summary") or "Offline Lockdown preview ready."),
            "offline_lockdown_preview",
            "privacy",
            {
                "read_only": True,
                "mutated": False,
                "preview": prev,
            },
        )
    if not re.search(r"\b(?:reboot|boot|restart)\b", low) and re.search(
        r"\b(?:show\s+trust\s+proof|trust\s+proof|trust\s+center|privacy\s+proof|is\s+my\s+(?:system|pc|computer)\s+safe|am\s+i\s+safe)\b",
        low,
    ):
        from sios.core.trust_center import build_trust_proof

        proof = build_trust_proof(sios_home=base_dir)
        if re.search(r"\b(?:is\s+my\s+(?:system|pc|computer)\s+safe|am\s+i\s+safe)\b", low):
            checks = [c for c in (proof.get("checks") or []) if isinstance(c, dict)]
            failing = [c for c in checks if str(c.get("status") or "").lower() != "pass"]
            if str(proof.get("overall_status") or "").lower() == "verified" and not failing:
                reply = (
                    f"Yes — your system looks safe. All {len(checks)} local trust checks passed, "
                    "your data stays on this PC with zero telemetry, and protected core integrity is verified."
                )
            else:
                attn = ", ".join(str(c.get("title") or c.get("id") or "a check") for c in failing) or "one or more trust checks"
                reply = (
                    f"Your system needs a quick look — {attn} flagged an issue. "
                    "Open Privacy & Trust to review the details."
                )
        else:
            reply = str(proof.get("plain_summary") or "Trust proof ready.")
        return _result(
            reply,
            "trust_proof",
            "privacy",
            {
                "read_only": True,
                "mutated": False,
                "trust_proof": proof,
            },
        )
    return None



_APP_FORGE_EXCLUDE_RE = re.compile(
    r"\b(?:backup|checkpoint|snapshot|folder|directory|recipe|workflow|reminder|note|notes|file|archive|zip|pdf)\b",
    re.I,
)
_APP_FORGE_EXPLICIT_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:build|make|create|forge|generate)"
    r"\s+(?:me\s+)?(?:a\s+|an\s+)?(.+?)\s+(?:app|application)\s*[?.!]*$",
    re.I,
)
_APP_FORGE_KNOWN_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:build|make|create|forge|generate)"
    r"\s+(?:me\s+)?(?:a\s+|an\s+)?(?:simple\s+|small\s+|quick\s+|local\s+|custom\s+)?"
    r"((?:tip\s+)?calculator|habit\s+tracker)\s*[?.!]*$",
    re.I,
)


def _derive_forge_title(raw_subject: str) -> str:
    cleaned = re.sub(r"^(?:simple|small|quick|local|custom|basic|little|my)\s+", "", raw_subject.strip(), flags=re.I)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .!?\"'")
    if not cleaned:
        return "Custom App"
    return " ".join(w.capitalize() if w.islower() else w for w in cleaned.split())[:60]


def _route_app_forge(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route 'ask for an app, get an app' requests to sandboxed AppForge with confirmation."""
    m = _APP_FORGE_EXPLICIT_RE.match(text)
    if not m:
        if _APP_FORGE_EXCLUDE_RE.search(low):
            return None
        m = _APP_FORGE_KNOWN_RE.match(text)
    if not m:
        return None
    subject = m.group(1).strip(" .!?\"'")
    if not subject:
        return None
    # Do not hijack plain "make a note", "create a backup", "build a checkpoint", etc.
    if _APP_FORGE_EXCLUDE_RE.search(subject.lower()) and "app" not in low and "application" not in low:
        return None

    from sios.core.pending_confirm import set_pending_proposal

    title = _derive_forge_title(subject)
    set_pending_proposal(
        base_dir,
        action="app_forge_build",
        summary=f"build the local {title} app",
        target_id=title.lower().replace(" ", "-"),
        meta={"prompt": text.strip(), "title": title, "kind": "web"},
    )
    reply = (
        f"I can build a local {title} app for you — zero root, sandbox-checked, and saved in your apps folder. "
        "Want me to build it now?"
    )
    return _result(
        reply,
        "app_forge_proposal",
        "apps",
        {
            "read_only": True,
            "mutated": False,
            "proposed_title": title,
            "kind": "web",
        },
    )


def _route_personal_recipes(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route Personal Plain-English Recipes asks: save, list, preview, run, and delete (ADR 0127 / 0159)."""
    m_save = re.match(
        r"^(?:please\s+)?(?:save|create|add)\s+(?:a\s+)?(?:personal\s+)?(?:recipe|workflow)\s+(?:called\s+|named\s+)?([^:]+?)\s*(?::|\bto\b)\s*(.+)$",
        text.strip(),
        re.I,
    )
    if m_save:
        from sios.core.personal_recipes import save_recipe

        rname = m_save.group(1).strip(" .!?\"'")
        rprompt = m_save.group(2).strip(" .!?\"'")
        res = save_recipe(rname, rprompt, sios_home=base_dir)
        reply = str(res.get("message") or "Personal recipe checked.")
        intent = "personal_recipe_saved" if res.get("ok") else "personal_recipe_rejected"
        return _result(
            reply,
            intent,
            "memory",
            {"read_only": not bool(res.get("ok")), "mutated": bool(res.get("ok")), **res},
        )

    m_del = re.match(
        r"^(?:please\s+)?(?:delete|remove)\s+(?:my\s+)?(?:personal\s+)?(?:recipe|workflow)\s+(.+)$",
        text.strip(),
        re.I,
    )
    if m_del:
        from sios.core.personal_recipes import delete_recipe

        target = m_del.group(1).strip(" ?.!\"'")
        res = delete_recipe(target, sios_home=base_dir)
        reply = str(res.get("message") or "Personal recipe checked.")
        return _result(
            reply,
            "personal_recipe_deleted" if res.get("ok") else "personal_recipe_not_found",
            "memory",
            {"read_only": not bool(res.get("ok")), "mutated": bool(res.get("ok")), **res},
        )

    m_run = re.match(
        r"^(run|preview)\s+(?:personal\s+)?(?:recipe|workflow)\s+(.+)$",
        text.strip(),
        re.I,
    )
    if m_run:
        from sios.core.personal_recipes import preview_recipe, run_recipe

        verb = m_run.group(1).lower()
        target = m_run.group(2).strip(" ?.!\"'")
        res = (
            preview_recipe(target, sios_home=base_dir)
            if verb == "preview"
            else run_recipe(target, sios_home=base_dir)
        )
        reply = str(res.get("plain_summary") or res.get("message") or "Personal recipe checked.")
        if verb == "run" and res.get("requires_confirmation") and res.get("confirm_token"):
            from sios.core.pending_confirm import set_pending_proposal

            rec = res.get("recipe") or {}
            rname = str(rec.get("name") or target)
            rid = str(rec.get("id") or target)
            set_pending_proposal(
                base_dir,
                action="personal_recipe_run",
                summary=f"run personal recipe {rname}",
                target_id=rid,
                meta={"recipe_id": rid, "name": rname, "confirm_token": str(res["confirm_token"])},
            )
            if "yes" not in reply.lower():
                reply = f"{reply} Want me to run it now?"
        intent = "personal_recipe_preview" if (verb == "preview" or res.get("requires_confirmation")) else "personal_recipe_run"
        return _result(
            reply,
            intent,
            "memory",
            {"read_only": True, "mutated": False, **res},
        )

    if re.search(
        r"\b(?:(?:show|list)\s+(?:my\s+)?personal\s+recipes|my\s+personal\s+recipes|personal\s+recipes|plain[- ]english\s+recipes|(?:show|list)\s+(?:my\s+)?workflows?|my\s+workflows?)\b",
        low,
    ):
        from sios.core.personal_recipes import list_recipes

        res = list_recipes(sios_home=base_dir)
        names = [str(r.get("name") or "") for r in (res.get("recipes") or [])[:6]]
        reply = (
            f"Personal Recipes ({res.get('count', 0)} ready): "
            + ", ".join(names)
            + ". Ask 'run recipe Morning Brief' or open Memory & Habits -> Personal Recipes."
        )
        return _result(
            reply,
            "personal_recipes_list",
            "memory",
            {"read_only": True, "mutated": False, **res},
        )
    return None


def _route_command_palette(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route read-only Command Palette ('find action ...', 'search commands ...', 'open command palette') asks (ADR 0126)."""
    m = re.match(
        r"^(?:find\s+(?:an?\s+)?(?:action|command)s?|search\s+(?:for\s+)?(?:action|command)s?)\s*(.*)$",
        text.strip(),
        re.I,
    )
    open_palette = bool(re.search(r"\b(?:open\s+(?:the\s+)?)?command\s+palette\b", low))
    if not m and not open_palette:
        return None
    from sios.core.command_palette import search_palette

    q = m.group(1).strip(" ?.!\"") if m else ""
    res = search_palette(query=q, limit=8, sios_home=base_dir)
    titles = [str(it.get("title") or "") for it in (res.get("items") or [])[:4]]
    if titles:
        prefix = f"Top actions for '{q}': " if q else "Command Palette ready — top actions: "
        reply = prefix + "; ".join(titles) + ". Press Ctrl+K anytime to launch."
    else:
        reply = f"No actions matched '{q}'. Press Ctrl+K to browse all SiOS capabilities."
    return _result(
        reply,
        "command_palette_search",
        "health",
        {"read_only": True, "mutated": False, **res},
    )


def _route_smart_home_hub(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route 'What do you want to do today?' hub and Hybrid Assist preview asks (ADR 0125)."""
    m_assist = re.match(r"^(?:hybrid\s+assist|assist\s+me\s+with|help\s+assist)\s+(.+)$", text.strip(), re.I)
    if m_assist:
        from sios.core.smart_home_hub import suggest_hybrid_assist

        hint = m_assist.group(1).strip()
        res = suggest_hybrid_assist(context_hint=hint, mode="hybrid", sios_home=base_dir)
        return _result(
            str(res.get("question") or "Is this what you wanted to do?"),
            "smart_home_hybrid_assist",
            "health",
            {"read_only": True, "mutated": False, "preview_only": True, **res},
        )

    if re.search(
        r"\b(?:what\s+should\s+i\s+do\s+today|what\s+do\s+you\s+want\s+to\s+do\s+today|"
        r"show\s+(?:my\s+)?today\s+hub|open\s+(?:my\s+)?today\s+hub|\btoday\s+hub\b|"
        r"smart\s+home\s+hub)\b",
        low,
    ):
        from sios.core.smart_home_hub import build_today_hub

        hub = build_today_hub(sios_home=base_dir)
        card_titles = [str(c.get("title") or "") for c in (hub.get("cards") or [])[:4]]
        reply = f"{hub.get('greeting', 'What do you want to do today?')} {hub.get('plain_brief', '')}"
        if card_titles:
            reply += " Suggestions: " + "; ".join(card_titles) + "."
        return _result(
            reply.strip(),
            "smart_home_today_hub",
            "health",
            {"read_only": True, "mutated": False, **hub},
        )
    return None


def _route_session_continuity(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route Unified Session Continuity ('Pick Up Where I Left Off') asks (ADR 0124, ADR 0163)."""
    if re.search(
        r"\b(?:save|capture)\s+(?:my\s+|this\s+|current\s+)?(?:work\s+)?moment\b"
        r"|\bsave\s+where\s+i\s+(?:left\s+off|am)\b"
        r"|\bremember\s+(?:this\s+spot|where\s+i\s+am)\b",
        low,
    ):
        from sios.core.pending_confirm import strip_internal_ids
        from sios.core.session_continuity import capture_moment

        m_lbl = re.search(r"\b(?:as|named|called|for)\s+([A-Za-z0-9 _-]{1,60})", text, re.I)
        lbl = m_lbl.group(1).strip(" .!?") if m_lbl else ""
        res = capture_moment(label=lbl, sios_home=base_dir)
        reply = strip_internal_ids(str(res.get("plain_summary") or "Saved where you are right now."))
        return _result(
            reply,
            "session_continuity_capture",
            "rewind",
            {"read_only": False, "mutated": True, **res},
        )

    explicit_resume = bool(
        re.search(
            r"\bwhere\s+did\s+i\s+leave\s+off\b|\bresume\s+my\s+session\b"
            r"|\bsession\s+continuity\b|\bcontinuity\s+(?:brief|status)\b",
            low,
        )
    )
    natural_resume = bool(
        re.search(
            r"\bpick\s+up\s+where\s+(?:i|we)\s+left\s+off\b"
            r"|\bwhat\s+was\s+i\s+(?:working|doing)\s+on\b"
            r"|\bwhat\s+was\s+i\s+doing\b"
            r"|\bresume\s+my\s+(?:last|previous)\s+session\b",
            low,
        )
    )
    if explicit_resume or natural_resume:
        from sios.core.pending_confirm import set_pending_proposal, strip_internal_ids
        from sios.core.session_continuity import get_resume_brief, preview_restore

        brief = get_resume_brief(sios_home=base_dir)
        if natural_resume and not explicit_resume and not brief.get("has_moment"):
            return None
        preview = preview_restore(sios_home=base_dir) if brief.get("has_moment") else None
        reply = strip_internal_ids(str(brief.get("plain_summary") or "No saved session yet. Say 'save where I am' anytime to record your spot."))
        if preview and preview.get("ok"):
            moment = preview.get("moment") if isinstance(preview.get("moment"), dict) else {}
            mid = str(moment.get("id") or "")
            label = str(moment.get("label") or "your last session")
            apps = [str(a) for a in (moment.get("apps") or []) if str(a).strip()]
            if mid:
                set_pending_proposal(
                    base_dir,
                    action="session_continuity_restore",
                    target_id=mid,
                    summary=f"restore '{label}'",
                    meta={"label": label, "requires_native_approval": bool(apps)},
                )
                reply = strip_internal_ids(f"{reply} Want me to restore '{label}' now? Just say yes or no.")
        return _result(
            reply,
            "session_continuity_resume",
            "rewind",
            {"read_only": True, "mutated": False, "brief": brief, "preview": preview},
        )
    return None


def _route_app_concierge(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route One-Ask App & Game Concierge read-only/preview asks (ADR 0122)."""
    if any(p in low for p in ("what apps are ready", "which apps are ready", "apps ready", "app concierge")):
        from sios.core.app_concierge import discover_installed_apps

        data = discover_installed_apps()
        runtimes = ", ".join(data.get("available_runtimes") or []) or "none detected"
        reply = f"{data['summary']} Ready runtimes: {runtimes}."
        return _result(reply, "app_concierge_ready", "apps", {"read_only": True, "mutated": False, **data})

    m = re.match(r"^(?:plan\s+app|app\s+plan|check\s+app|can\s+i\s+run|see\s+if\s+i\s+can\s+run)\s+(.+)$", text.strip(), re.IGNORECASE)
    if m:
        target = m.group(1).strip(" ?.!\"")
        if not target:
            return None
        from sios.core.app_concierge import plan_app_request

        plan = plan_app_request(target, sios_home=base_dir)
        reply = str(plan.get("summary") or plan.get("prompt") or "App plan ready.")
        return _result(reply, "app_concierge_plan", "apps", {"read_only": True, "mutated": False, **plan})
    return None


def _route_compound_orchestrator(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route compound natural-language requests that chain 2+ distinct SiOS capabilities (ADR 0121)."""
    if re.match(r"^(?:please\s+)?(?:save|create|add|delete|remove|run|preview)\s+(?:a\s+|my\s+)?(?:personal\s+)?(?:recipe|workflow)\b", low):
        return None
    if not any(
        sep in low
        for sep in (" and ", " then ", "; ", " + ", " also ")
    ):
        return None
    from sios.core.human_orchestrator import match_clause, run_orchestrated_request, split_compound_request

    clauses = split_compound_request(text)
    if len(clauses) < 2:
        return None
    distinct: list[str] = []
    for cl in clauses:
        cid = match_clause(cl)
        if cid and cid not in distinct:
            distinct.append(cid)
    if len(distinct) < 2:
        return None

    res = run_orchestrated_request(text, execute_readonly=True, sios_home=base_dir)
    if not res.get("ok"):
        return None
    return _result(
        str(res.get("combined_reply") or "Compound request processed."),
        "compound_orchestrator",
        "health",
        {
            "read_only": True,
            "mutated": False,
            "orchestration": res,
        },
    )



def _route_timers_and_reminders(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route real persistent timers and reminders (Upgrade 80, ADR 0156)."""
    from sios.core.timers_reminders import (
        cancel_timer_or_reminder,
        create_reminder,
        create_timer,
        list_timers_and_reminders,
        parse_timer_or_reminder_request,
    )

    parsed = parse_timer_or_reminder_request(text)
    if parsed is None:
        return None

    act = parsed["action"]
    if act == "timer_create":
        res = create_timer(
            int(parsed["duration_seconds"]),
            label=str(parsed.get("label") or "Timer"),
            base_dir=base_dir,
        )
        return _result(
            str(res.get("message") or "Timer set."),
            "timer_start",
            "",
            {"read_only": False, "mutated": bool(res.get("ok")), "timer": res},
        )

    if act == "reminder_create":
        res = create_reminder(
            str(parsed["text"]),
            float(parsed["fire_at"]),
            base_dir=base_dir,
        )
        return _result(
            str(res.get("message") or "Reminder set."),
            "reminder_set",
            "",
            {"read_only": False, "mutated": bool(res.get("ok")), "reminder": res},
        )

    if act == "reminder_untimed":
        from sios.core.quick_notes import add_note

        task = str(parsed["text"])
        res = add_note(task, tag="reminder", sios_home=base_dir)
        reply = (
            f'I saved "{task}" as a note since there wasn\'t a time. '
            f'If you want an alert, say something like "remind me in 30 minutes to {task}" or "remind me at 5pm to {task}".'
            if res.get("ok")
            else str(res.get("error") or "I couldn't save that reminder.")
        )
        return _result(
            reply,
            "reminder_add",
            "rewind",
            {"read_only": False, "mutated": bool(res.get("ok")), "note": res, "untimed": True},
        )

    if act == "list":
        kind = str(parsed.get("kind") or "")
        res = list_timers_and_reminders(kind=kind or None, base_dir=base_dir)
        items = res.get("items") or []
        if items:
            parts = []
            for it in items[:6]:
                if it.get("kind") == "timer":
                    lbl = str(it.get("label") or "Timer")
                    prefix = f"{lbl}: " if lbl.lower() != "timer" else ""
                    parts.append(f"{prefix}{it['remaining_human']} left (at {it['fire_time_human']})")
                else:
                    parts.append(f'"{it["label"]}" at {it["fire_time_human"]}')
            noun = "timer" if kind == "timer" else "reminder"
            reply = f"You have {_plural(len(items), f'active {noun}')}: " + "; ".join(parts) + "."
        else:
            if kind == "reminder":
                from sios.core.quick_notes import list_notes

                notes = [n for n in (list_notes(sios_home=base_dir).get("notes") or []) if n.get("tag") == "reminder"]
                if notes:
                    snippets = "; ".join(str(n.get("text") or "")[:60] for n in notes[:3])
                    reply = f"You have no timed reminders right now, and {_plural(len(notes), 'saved reminder note')}: {snippets}."
                else:
                    reply = "You don't have any active reminders right now."
            else:
                reply = "You don't have any active timers right now."
        return _result(
            reply,
            f"{kind or 'timer'}_list",
            "",
            {"read_only": True, "mutated": False, "items": items},
        )

    if act == "cancel":
        res = cancel_timer_or_reminder(
            query=str(parsed.get("query") or ""),
            kind=str(parsed.get("kind") or ""),
            cancel_all=bool(parsed.get("cancel_all")),
            base_dir=base_dir,
        )
        return _result(
            str(res.get("message") or "Nothing to cancel."),
            f"{parsed.get('kind') or 'timer'}_cancel",
            "",
            {"read_only": not bool(res.get("ok")), "mutated": bool(res.get("ok")), "cancel": res},
        )

    return None


def _route_everyday_controls(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Route everyday PC controls (volume, brightness, Wi-Fi, screenshot, lock, sleep, restart, shutdown)."""
    from sios.core.everyday_controls import (
        adjust_brightness,
        adjust_volume,
        lock_screen,
        parse_everyday_control_request,
        set_wifi_state,
        take_screenshot,
    )
    from sios.core.pending_confirm import set_pending_proposal

    parsed = parse_everyday_control_request(text)
    if parsed is None:
        from sios.core.everyday_tasks import execute_everyday_task, parse_everyday_task

        task = parse_everyday_task(text)
        if task is None or str(task.get("kind") or "").startswith("app_"):
            return None
        if task.get("disruptive"):
            tid = str(task["target_id"])
            set_pending_proposal(
                base_dir,
                action="everyday_control_confirm",
                target_id=tid,
                summary=str(task["summary"]),
                meta=dict(task.get("meta") or {"kind": str(task["kind"])}),
            )
            return _result(
                str(task["prompt"]),
                f"everyday_control_{tid}_proposal",
                "",
                {"read_only": True, "mutated": False, "proposed": True, "target_id": tid},
            )
        res = execute_everyday_task(task, base_dir=base_dir)
        kind_t = str(task["kind"])
        tab = "files" if kind_t == "screenshot" and res.get("ok") else ""
        return _result(
            str(res.get("message") or "Done."),
            f"everyday_control_{kind_t}",
            tab,
            {"read_only": not bool(res.get("mutated")), "mutated": bool(res.get("mutated")), "control": res},
        )

    kind = str(parsed["kind"])
    if parsed.get("disruptive"):
        tid = str(parsed["target_id"])
        set_pending_proposal(
            base_dir,
            action="everyday_control_confirm",
            target_id=tid,
            summary=str(parsed["summary"]),
            meta={"kind": kind},
        )
        return _result(
            str(parsed["prompt"]),
            f"everyday_control_{tid}_proposal",
            "",
            {"read_only": True, "mutated": False, "proposed": True, "target_id": tid},
        )

    if kind == "volume":
        res = adjust_volume(action=str(parsed["action"]), pct=parsed.get("pct"), base_dir=base_dir)
        msg = str(res.get("message") or "Volume updated.")
        if res.get("mutated") and "undo" not in msg.lower():
            msg = f"{msg} Say 'undo' if that's not what you wanted."
        return _result(
            msg,
            "everyday_control_volume",
            "",
            {"read_only": not bool(res.get("mutated")), "mutated": bool(res.get("mutated")), "act_first": True, "control": res},
        )

    if kind == "brightness":
        res = adjust_brightness(action=str(parsed["action"]), pct=parsed.get("pct"), base_dir=base_dir)
        msg = str(res.get("message") or "Brightness updated.")
        if res.get("mutated") and "undo" not in msg.lower():
            msg = f"{msg} Say 'undo' if that's not what you wanted."
        return _result(
            msg,
            "everyday_control_brightness",
            "",
            {"read_only": not bool(res.get("mutated")), "mutated": bool(res.get("mutated")), "act_first": True, "control": res},
        )

    if kind == "wifi":
        res = set_wifi_state(bool(parsed["enabled"]), base_dir=base_dir)
        return _result(
            str(res.get("message") or "Wi-Fi updated."),
            "everyday_control_wifi",
            "",
            {"read_only": not bool(res.get("mutated")), "mutated": bool(res.get("mutated")), "control": res},
        )

    if kind == "screenshot":
        res = take_screenshot(base_dir=base_dir)
        return _result(
            str(res.get("message") or "Screenshot taken."),
            "everyday_control_screenshot",
            "files" if res.get("ok") else "",
            {"read_only": not bool(res.get("mutated")), "mutated": bool(res.get("mutated")), "control": res},
        )

    if kind == "lock":
        res = lock_screen()
        return _result(
            str(res.get("message") or "Screen locked."),
            "everyday_control_lock",
            "",
            {"read_only": not bool(res.get("mutated")), "mutated": bool(res.get("mutated")), "control": res},
        )

    return None


def _route_everyday_app_lifecycle(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Confirm-first multilingual app install/uninstall/update fallback."""
    from sios.core.everyday_tasks import parse_everyday_task
    from sios.core.pending_confirm import set_pending_proposal

    task = parse_everyday_task(text)
    if task is None or not str(task.get("kind") or "").startswith("app_"):
        return None
    tid = str(task["target_id"])
    set_pending_proposal(
        base_dir,
        action="everyday_control_confirm",
        target_id=tid,
        summary=str(task["summary"]),
        meta=dict(task.get("meta") or {}),
    )
    return _result(
        str(task["prompt"]),
        f"everyday_control_{tid}_proposal",
        "apps",
        {"read_only": True, "mutated": False, "proposed": True, "target_id": tid},
    )


def _route_small_talk_and_help(text: str, low: str, base_dir: Path) -> ChatRouteResult | None:
    """Handle pure multilingual (EN/FR/RU) greetings, thanks, and capability/help questions."""
    q = low.strip().rstrip("?!. ")
    if not q or len(q) > 90:
        return None
    if re.search(
        r"^(?:hi|hello|hey(?:\s+there)?|good\s+(?:morning|afternoon|evening)|howdy)(?:[,!\s]+(?:how(?:'s|\s+is)\s+it\s+going|how\s+are\s+you|how\s+can\s+you\s+help(?:\s+me)?|what\s+can\s+you\s+do))?$"
        r"|^(?:what\s+(?:stuff\s+)?can\s+you\s+(?:do|help(?:\s+me)?\s+with)|how\s+can\s+you\s+help(?:\s+me)?).*$"
        r"|^(?:thanks?(?:\s+(?:a\s+(?:lot|bunch|ton)|so\s+much|you))?|cheers)$",
        q,
    ):
        if q.startswith(("thank", "cheers")):
            return _result("You're welcome! Let me know whenever you need anything else on this PC.", "small_talk", "", {"read_only": True, "mutated": False})
        return _result(
            "Hi! I can help you adjust settings (volume, brightness, Night Light, Wi-Fi, Bluetooth, Do Not Disturb), open files or apps, organize folders, set reminders, and rewind or resume your work. What would you like to do?",
            "help_overview",
            "",
            {"read_only": True, "mutated": False},
        )
    if re.search(
        r"^(?:salut|bonjour|coucou|bonsoir)(?:[,!\s]+(?:[çc]a\s+(?:va|roule)|comment\s+tu\s+peux\s+m['’]aider|tu\s+sais\s+faire\s+quoi))?$"
        r"|^(?:tu\s+sais\s+faire\s+quoi|que\s+sais[- ]tu\s+faire|comment\s+(?:peux[- ]tu|tu\s+peux)\s+m['’]aider).*$"
        r"|^(?:merci(?:\s+(?:beaucoup|bien|infiniment))?)$",
        q,
    ):
        if q.startswith("merci"):
            return _result("Avec plaisir ! Dis-moi si tu as besoin d'autre chose sur cet ordinateur.", "small_talk", "", {"read_only": True, "mutated": False})
        return _result(
            "Bonjour ! Je peux régler l'ordinateur (son, luminosité, filtre nuit, Wi-Fi, Bluetooth, ne pas déranger), ouvrir des fichiers ou applis, organiser des dossiers, créer des rappels, et annuler ou reprendre ta session. Que veux-tu faire ?",
            "help_overview",
            "",
            {"read_only": True, "mutated": False},
        )
    if re.search(
        r"^(?:привет|здравствуй(?:те)?|доброе\s+утро|добрый\s+(?:день|вечер))(?:[,!\s]+(?:как\s+дела|чем\s+ты\s+можешь\s+помочь|что\s+ты\s+(?:вообще\s+)?умеешь(?:\s+делать)?))?$"
        r"|^(?:что\s+ты\s+(?:вообще\s+)?умеешь|чем\s+ты\s+можешь\s+помочь).*$"
        r"|^(?:спасибо(?:\s+(?:большое|огромное))?|благодарю)$",
        q,
    ):
        if q.startswith(("спасибо", "благодарю")):
            return _result("Пожалуйста! Если что-то ещё понадобится на этом ПК — просто скажи.", "small_talk", "", {"read_only": True, "mutated": False})
        return _result(
            "Привет! Я могу управлять настройками ПК (звук, яркость, ночной режим, Wi-Fi, Bluetooth, не беспокоить), открывать файлы и программы, раскладывать папки, ставить напоминания и откатывать или восстанавливать сессию. Чем помочь?",
            "help_overview",
            "",
            {"read_only": True, "mutated": False},
        )
    return None


RouteFn = Callable[[str, str, Path], "ChatRouteResult | None"]

_ROUTES: tuple[RouteFn, ...] = (
    _route_ants_and_network,
    _route_hive_chain,
    _route_personal_recipes,
    _route_app_forge,
    _route_compound_orchestrator,
    _route_command_palette,
    _route_timers_and_reminders,
    _route_everyday_controls,
    _route_voice_comfort,
    _route_mode_bridge_assist,
    _route_open_anything,
    _route_hardware_preflight,
    _route_field_kit,
    _route_self_repair,
    _route_personal_backup,
    _route_local_ai_advisor,
    _route_trust_center,
    _route_smart_home_hub,
    _route_perf_diet,
    _route_safe_recovery,
    _route_manual_helper,
    _route_human_shortcuts,
    _route_devices_and_phrasebook,
    _route_windows_support_status,
    _route_os_checkup,
    _route_focus_and_converter,
    _route_clipboard_and_doc_reader,
    _route_notes_and_duplicates,
    _route_archive_and_calc,
    _route_rename_and_image,
    _route_power_and_pdf,
    _route_safe_share_and_text_helper,
    _route_guardian_and_minitools,
    _route_rewind_hub_and_welcome,
    _route_boot_safety_sentinel,
    _route_old_os_migration,
    _route_model_lifecycle_transfer,
    _route_app_goal_concierge,
    _route_offline_catchup_receipt,
    _route_habits_and_catchup,
    _route_storage_cleanup,
    _route_troubleshooter_and_companion,
    _route_human_settings_and_explainer,
    _route_session_continuity,
    _route_smart_resume_and_finder,
    _route_organizer_and_ready,
    _route_interface_mode,
    _route_task_planner,
    _route_compat_tuner,
    _route_goal_recipes,
    _route_action_journal,
    _route_quick_settings,
    _route_personal_learning,
    _route_trust_verify,
    _route_old_os_import,
    _route_comfort,
    _route_resume,
    _route_continuity_engine,
    _route_profiles_access,
    _route_memory_wipe,
    _route_cleanup,
    _route_file_recovery,
    _route_rewind,
    _route_rewind_and_resume_i18n,
    _route_backup,
    _route_clipboard_clear,
    _route_rollback,
    _route_app_delete,
    _route_everyday_app_lifecycle,
    _route_offline_sync,
    _route_remember,
    _route_forget,
    _route_habits,
    _route_memory_search,
    _route_files_search,
    _route_health,
    _route_privacy,
    _route_games,
    _route_app_concierge,
    _route_modes,
    _route_updates,
    _route_self_improve,
    _route_small_talk_and_help,
)


_NON_RESUMABLE_INTENTS: frozenset[str] = frozenset(
    {
        "weekly_privacy_receipt",
        "privacy_receipt",
        "system_health",
        "storage_cleanup_scan",
        "updates_status",
        "self_improve_status",
        "help_overview",
        "trust_proof",
        "local_ai_readiness",
        "model_lifecycle_fit",
        "ants_status",
        "ants_enable_requires_approval",
        "ants_privacy_proof",
        "borrow_power_status",
        "borrow_power_enable_proposal",
        "self_improve_run_proposal",
        "pending_confirm_clarify",
        "pending_confirm_cancelled",
        "pending_confirm_expired",
        "interface_mode_switch",
        "notes_list",
        "offline_catchup_plan",
        "rewind_timeline",
        "old_os_import_status",
        "files_cleanup_preview",
        "performance_diet_status",
        "safe_recovery_status",
        "hive_chain_status",
        "game_compatibility",
        "compat_check",
    }
)


def _record_chat_continuity_safe(
    raw: str,
    res: ChatRouteResult,
    base: Path,
    *,
    force_record: bool = False,
    input_style: str = "text",
) -> ChatRouteResult:
    """Cheap, non-breaking continuity hook for handled chat routes.

    Respects read-only/preview-only invariants when called directly unless force_record=True
    (as in live chat sessions). Status queries still update 7-day adaptation counts without
    polluting the 'Pick up where you left off' list.
    """
    if not res.handled:
        return res
    try:
        from sios.core.dialogue_state import clear_dialogue_state, record_dialogue_turn

        if res.intent in {"interface_mode_switch", "workspace_mode"}:
            clear_dialogue_state(base)
        else:
            record_dialogue_turn(
                base,
                user_text=raw,
                reply=str(res.reply),
                intent=str(res.intent or ""),
                data=res.data if isinstance(res.data, dict) else {},
                input_style="voice" if input_style == "voice" else "text",
            )
    except Exception:
        pass
    if res.intent in {"continuity_adaptation", "continuity_resume", "continuity_resume_execute"}:
        return res
    is_readonly = res.data.get("read_only") is True or res.data.get("mutated") is False
    if not force_record and is_readonly:
        return res
    is_resumable = (res.intent not in _NON_RESUMABLE_INTENTS) and not is_readonly
    try:
        from sios.core.continuity_engine import record_activity_safe

        rec_kind = "intent"
        rec_title = raw[:100]
        if res.intent in {"notes_add", "note_add"}:
            rec_kind = "note"
            note_obj = res.data.get("note") if isinstance(res.data.get("note"), dict) else {}
            ntxt = str(note_obj.get("text") or re.sub(r"^(?:take|add|save|write)\s+(?:a\s+)?note\s+", "", raw, flags=re.I)).strip()
            rec_title = f"Note: {ntxt[:80]}" if ntxt else "Saved note"
        elif res.intent == "reminder_add":
            rec_kind = "reminder"
            note_obj = res.data.get("note") if isinstance(res.data.get("note"), dict) else {}
            rtxt = str(note_obj.get("text") or re.sub(r"^remind\s+me\s+(?:to\s+)?", "", raw, flags=re.I)).strip()
            rec_title = f"Reminder: {rtxt[:80]}" if rtxt else "Saved reminder"
        record_activity_safe(
            rec_kind,
            rec_title,
            intent=res.intent or "chat",
            input_style="voice" if input_style == "voice" else "text",
            resumable=is_resumable,
            sios_home=base,
        )
    except Exception:
        pass
    return res


def _handle_natural_confirmation(
    raw: str,
    base: Path,
    *,
    confirm_fn: Any = None,
    on_progress: Any = None,
) -> ChatRouteResult | None:
    """Resolve natural yes/no/ambiguous replies against the single pending proposal."""
    from sios.core.pending_confirm import (
        classify_confirmation_reply,
        clear_pending_proposal,
        consume_pending_proposal,
        execute_pending_proposal,
        get_pending_proposal,
    )

    kind = classify_confirmation_reply(raw)
    if kind == "other":
        from sios.core.dialogue_state import is_plan_extension_text

        prop = get_pending_proposal(base)
        if prop is not None and prop.action == "task_chain_execute" and is_plan_extension_text(raw):
            return None
        clear_pending_proposal(base)
        return None
    if kind == "ambiguous":
        prop = get_pending_proposal(base)
        if prop is None:
            return None
        return _result(
            f"Just to be sure — would you like me to {prop.summary}? Say yes to go ahead, or no to cancel.",
            "pending_confirm_clarify",
            "",
            {"read_only": True, "mutated": False, "ambiguous": True, "action": prop.action},
        )
    if kind == "no":
        prop, was_expired = consume_pending_proposal(base)
        if prop is None and not was_expired:
            return None
        if was_expired:
            return _result(
                "That suggestion already expired, so nothing was changed.",
                "pending_confirm_expired",
                "",
                {"read_only": True, "mutated": False, "expired": True},
            )
        return _result(
            f"Okay, I won't {prop.summary}. Nothing was changed.",
            "pending_confirm_cancelled",
            "",
            {"read_only": True, "mutated": False, "cancelled": True, "action": prop.action},
        )
    # kind == "yes"
    prop, was_expired = consume_pending_proposal(base)
    if prop is None:
        if was_expired:
            return _result(
                "That suggestion expired, so nothing was changed. Ask me again whenever you're ready.",
                "pending_confirm_expired",
                "",
                {"read_only": True, "mutated": False, "expired": True},
            )
        return None
    out = execute_pending_proposal(prop, base, confirm_fn=confirm_fn, on_progress=on_progress)
    return _result(
        str(out.get("reply") or "Done."),
        str(out.get("intent") or "pending_confirm_executed"),
        str(out.get("tab") or ""),
        dict(out.get("data") or {}),
    )


def _is_existing_readonly_compound(raw: str, low: str, plan: Any) -> bool:
    """Preserve the existing read-only compound orchestrator (ADR 0121)."""
    if any(step.action != "chain_router_step" for step in plan.steps):
        return False
    if not any(sep in low for sep in (" and ", " then ", "; ", " + ", " also ")):
        return False
    from sios.core.human_orchestrator import _CAP_BY_ID, match_clause, split_compound_request

    clauses = split_compound_request(raw)
    if len(clauses) < 2:
        return False
    caps = [match_clause(clause) for clause in clauses]
    if any(cap is None or _CAP_BY_ID.get(cap, {}).get("mode") != "read_only" for cap in caps):
        return False
    return len(set(caps)) >= 2


def route_chat_message(
    text: str,
    *,
    base_dir: Path | str,
    lang: str = "en",
    lan_url: str = "http://127.0.0.1:8787",
    record_continuity: bool = False,
    input_style: str = "text",
    confirm_fn: Any = None,
    context: Any = None,
    home_dir: Path | str | None = None,
    on_progress: Any = None,
    enable_ai_planner: bool = True,
    ai_backend_factory: Any = None,
    llm_planner_fn: Any = None,
    _from_followup: bool = False,
    _skip_everyday: bool = False,
) -> ChatRouteResult:
    """Route one glass-bar message to live local subsystem data.

    Returns handled=False when no deterministic intent matches, so callers
    continue through the existing chat/Agent pipeline unchanged.
    """
    raw = (text or "").strip()
    if not raw:
        return _unhandled()
    low = raw.lower()
    base = Path(base_dir)
    try:
        style = "voice" if input_style == "voice" else "text"
        pending_res = _handle_natural_confirmation(raw, base, confirm_fn=confirm_fn, on_progress=on_progress)
        if pending_res is not None:
            return _record_chat_continuity_safe(raw, pending_res, base, force_record=record_continuity, input_style=style)

        if not _skip_everyday and _everyday_early_possible(low):
            safety = _route_everyday_smart(raw, base, home_dir, early=True, lang=lang, lan_url=lan_url, input_style=style,
                                           confirm_fn=confirm_fn, context=context, on_progress=on_progress)
            if safety is not None:
                return _record_chat_continuity_safe(raw, safety, base, force_record=record_continuity, input_style=style)
        def _reroute_followup(rewritten: str) -> dict[str, Any] | None:
            sub = route_chat_message(
                rewritten,
                base_dir=base,
                lang=lang,
                lan_url=lan_url,
                record_continuity=False,
                input_style=style,
                confirm_fn=confirm_fn,
                context=context,
                home_dir=home_dir,
                on_progress=on_progress,
                enable_ai_planner=enable_ai_planner,
                ai_backend_factory=ai_backend_factory,
                llm_planner_fn=llm_planner_fn,
                _from_followup=True,
            )
            if not sub.handled:
                return None
            return {"reply": sub.reply, "intent": sub.intent, "tab": sub.suggested_tab, "data": dict(sub.data)}

        if not _from_followup:
            from sios.core.dialogue_state import is_plan_extension_text, resolve_dialogue_followup

            if is_plan_extension_text(raw):
                ext_res = resolve_dialogue_followup(
                    raw, base_dir=base, home_dir=home_dir, context=context, reroute_fn=_reroute_followup
                )
                if ext_res is not None:
                    res = _result(
                        str(ext_res.get("reply") or ""),
                        str(ext_res.get("intent") or "dialogue_plan_extended"),
                        str(ext_res.get("tab") or "files"),
                        dict(ext_res.get("data") or {}),
                    )
                    return _record_chat_continuity_safe(raw, res, base, force_record=record_continuity, input_style=style)
        if context is not None:
            from sios.core.assistant_context import resolve_context_request

            ctx_res = resolve_context_request(raw, context, base_dir=base, home_dir=home_dir, confirm_fn=confirm_fn)
            if ctx_res is not None:
                res = _result(
                    str(ctx_res.get("reply") or ""),
                    str(ctx_res.get("intent") or "context_action"),
                    str(ctx_res.get("tab") or "files"),
                    dict(ctx_res.get("data") or {}),
                )
                return _record_chat_continuity_safe(raw, res, base, force_record=record_continuity, input_style=style)
        if not _from_followup:
            from sios.core.dialogue_state import resolve_dialogue_followup

            fu_res = resolve_dialogue_followup(
                raw, base_dir=base, home_dir=home_dir, context=context, reroute_fn=_reroute_followup
            )
            if fu_res is not None:
                res = _result(
                    str(fu_res.get("reply") or ""),
                    str(fu_res.get("intent") or "dialogue_followup"),
                    str(fu_res.get("tab") or ""),
                    dict(fu_res.get("data") or {}),
                )
                return _record_chat_continuity_safe(raw, res, base, force_record=record_continuity, input_style=style)
        from sios.core.multilingual_fastpath import (
            has_unsafe_or_secret_tokens,
            try_parse_multilingual_chain,
        )
        from sios.core.task_chain import build_chain_plan, format_chain_plan_reply

        chain_plan = None
        if not has_unsafe_or_secret_tokens(raw):
            chain_plan = build_chain_plan(
                raw,
                home_dir=home_dir,
                context=context,
                enable_ai_fallback=False,
            )
            if chain_plan is None:
                chain_plan = try_parse_multilingual_chain(raw, home_dir=home_dir, context=context)
        if chain_plan is not None and _is_existing_readonly_compound(raw, low, chain_plan):
            chain_plan = None
        if chain_plan is not None:
            from sios.core.pending_confirm import set_pending_proposal

            set_pending_proposal(
                base,
                action="task_chain_execute",
                target_id=chain_plan.chain_id,
                summary=f"run all {len(chain_plan.steps)} steps in this plan",
                meta={
                    "plan": chain_plan.to_dict(),
                    "home_dir": str(home_dir) if home_dir is not None else "",
                },
            )
            res = _result(
                format_chain_plan_reply(chain_plan),
                "task_chain_plan",
                "files",
                {
                    "read_only": True,
                    "mutated": False,
                    "pending_proposal": True,
                    "plan": chain_plan.to_dict(),
                },
            )
            return _record_chat_continuity_safe(raw, res, base, force_record=record_continuity, input_style=style)
        from sios.core.multilingual_fastpath import is_multistep_request

        planner_enabled = bool(enable_ai_planner or ai_backend_factory is not None or llm_planner_fn is not None)
        if planner_enabled and is_multistep_request(raw):
            multi_res = _route_local_ai_planner(
                raw,
                base=base,
                home_dir=home_dir,
                context=context,
                ai_backend_factory=ai_backend_factory,
                llm_planner_fn=llm_planner_fn,
                on_progress=on_progress,
            )
            if multi_res is not None:
                if not _skip_everyday and _planner_answer_is_weak(multi_res):
                    multi_res = _everyday_or(multi_res, raw, base, home_dir, lang, lan_url, style, confirm_fn, context, on_progress)
                return _record_chat_continuity_safe(raw, multi_res, base, force_record=record_continuity, input_style=style)
        phone = _route_phone(raw, low, base, lan_url)
        if phone is not None:
            return _record_chat_continuity_safe(raw, phone, base, force_record=record_continuity, input_style=style)
        weak: ChatRouteResult | None = None
        for route in _ROUTES:
            res = route(raw, low, base, home_dir=home_dir) if route is _route_open_anything else route(raw, low, base)
            if res is not None:
                if not _skip_everyday and _everyday_should_reconsider(raw, res):
                    weak = res
                    break
                return _record_chat_continuity_safe(raw, res, base, force_record=record_continuity, input_style=style)
        if weak is not None:
            chosen = _everyday_or(weak, raw, base, home_dir, lang, lan_url, style, confirm_fn, context, on_progress)
            return _record_chat_continuity_safe(raw, chosen, base, force_record=record_continuity, input_style=style)
        shortcut = _route_personal_shortcut(raw, low, base)
        if shortcut is not None:
            return _record_chat_continuity_safe(raw, shortcut, base, force_record=record_continuity, input_style=style)
        from sios.core.multilingual_fastpath import try_multilingual_fastpath

        fp = try_multilingual_fastpath(raw, base_dir=base, home_dir=home_dir, context=context)
        if fp is not None:
            plan_obj = fp.get("plan_obj")
            if plan_obj is not None:
                from sios.core.pending_confirm import set_pending_proposal

                set_pending_proposal(
                    base,
                    action="task_chain_execute",
                    target_id=plan_obj.chain_id,
                    summary=f"run all {len(plan_obj.steps)} steps in this plan",
                    meta={
                        "plan": plan_obj.to_dict(),
                        "home_dir": str(home_dir) if home_dir is not None else "",
                    },
                )
            fp_res = _result(
                str(fp.get("reply") or ""),
                str(fp.get("intent") or "multilingual_fastpath"),
                str(fp.get("tab") or ""),
                dict(fp.get("data") or {}),
            )
            return _record_chat_continuity_safe(raw, fp_res, base, force_record=record_continuity, input_style=style)
        sem = _route_semantic_fallback(raw, base)
        if sem is not None:
            if not _skip_everyday and _everyday_should_reconsider(raw, sem):
                sem = _everyday_or(sem, raw, base, home_dir, lang, lan_url, style, confirm_fn, context, on_progress)
            return _record_chat_continuity_safe(raw, sem, base, force_record=record_continuity, input_style=style)
        if not _skip_everyday:
            everyday = _everyday_or(None, raw, base, home_dir, lang, lan_url, style, confirm_fn, context, on_progress)
            if everyday is not None:
                return _record_chat_continuity_safe(raw, everyday, base, force_record=record_continuity, input_style=style)
        if planner_enabled and not _deterministic_answer_expected(raw):
            ai_res = _route_local_ai_planner(
                raw,
                base=base,
                home_dir=home_dir,
                context=context,
                ai_backend_factory=ai_backend_factory,
                llm_planner_fn=llm_planner_fn,
                on_progress=on_progress,
            )
            if ai_res is not None:
                return _record_chat_continuity_safe(raw, ai_res, base, force_record=record_continuity, input_style=style)
    except _ROUTER_ERRORS as exc:
        from sios.core.human_errors import record_friendly_error

        friendly = record_friendly_error(
            exc,
            context=raw[:80],
            source="chat_router",
            sios_home=base,
        )
        return _unhandled(
            "router_error",
            {
                "error": friendly["code"],
                "human_message": friendly["human_message"],
                "why_it_happened": friendly["why_it_happened"],
                "suggested_actions": friendly["suggested_actions"],
                "friendly_error": friendly,
            },
        )
    return _unhandled()


def _planner_answer_is_weak(res: ChatRouteResult) -> bool:
    """True for local-planner fallbacks/clarifications that everyday understanding may answer better."""
    return res.intent in {"local_ai_plan_fallback", "local_ai_plan_clarify"} or "Unsupported capability" in (res.reply or "")


def _everyday_or(
    fallback: ChatRouteResult | None,
    raw: str,
    base: Path,
    home_dir: Path | str | None,
    lang: str,
    lan_url: str,
    style: str,
    confirm_fn: Any,
    context: Any,
    on_progress: Any,
) -> ChatRouteResult | None:
    """Return the everyday-layer answer when it has one, otherwise *fallback*."""
    better = _route_everyday_smart(raw, base, home_dir, lang=lang, lan_url=lan_url, input_style=style,
                                   confirm_fn=confirm_fn, context=context, on_progress=on_progress)
    if (
        better is not None
        and fallback is not None
        and fallback.intent == "human_file_find"
        and better.intent == "everyday_file_find"
        and not (better.data or {}).get("matches")
    ):
        # Both searches found nothing: keep the existing finder answer and its intent.
        return fallback
    return better if better is not None else fallback


_WEAK_INTENTS = frozenset({"human_file_find", "file_recovery_preview", "device_helper", "os_checkup", "live_explainer", "voice_comfort", "voice_comfort_profile", "voice_comfort_brief", "continuity_resume", "app_goal_concierge", "app_concierge", "app_delete_preview"})


_NON_FILE_ACTION_FIRST_WORDS = frozenset((
    "adjust am are bonjour brighten browse calculate change check close decrease did dim disable "
    "display do does download enable explain find forget get give go good hello help hi how "
    "i increase install is launch list look lower make merci montre mute my open ou ouvre où "
    "play print que quel quelle raise read remember remind restore run save search see send "
    "set share show start stop switch take tell the this trouve turn undo uninstall unmute what "
    "when where which who why will write you время где запусти как когда кто найди открой "
    "покажи почему расскажи что"
).split())


def _misspelled_file_action_reconsider(raw: str, res: ChatRouteResult) -> bool:
    """Let the everyday layer handle a mistyped file-action verb captured by another route."""
    intent = str(res.intent or "")
    data = res.data if isinstance(res.data, dict) else {}
    # Never override a refusal, a blocked security decision, or an action that already changed something.
    if any(k in intent for k in ("refus", "block", "reject", "denied", "safety")) or data.get("blocked") or data.get("mutated"):
        return False
    # Ordinary read-only questions and very short messages cannot be mistyped file commands with an object.
    text = (raw or "").strip()
    if not text or len(text) > 240 or " " not in text:
        return False
    # Ordinary questions and commands skip loading the typo-correction module.
    if text.split(None, 1)[0].lower() in _NON_FILE_ACTION_FIRST_WORDS:
        return False
    try:
        from sios.core.file_action_typos import correct_file_action_typo

        return correct_file_action_typo(text) is not None
    except Exception:
        return False


def _everyday_should_reconsider(raw: str, res: ChatRouteResult) -> bool:
    """True when a loose route answered with a capability that everyday understanding may correct."""
    reply = res.reply or ""
    if _misspelled_file_action_reconsider(raw, res):
        return True
    if res.intent not in _WEAK_INTENTS:
        # A route that could not do what was asked is weak too, whatever its name.
        low_reply = reply.lower()
        failed = low_reply.startswith(("i couldn't find", "could not read", "i could not"))
        # A capability description or a cleanup preview does not answer a how-to or a status question.
        low_raw = raw.lower()
        if res.intent == "doc_reader_help" and re.search(r"\bhow\s+(?:do|can|to)\b", low_raw):
            failed = True
        if res.intent == "storage_cleanup" and re.search(r"\b(?:space|full|storage)\b", low_raw) and not re.search(r"\b(?:clean|cleanup|clean\s+up|free\s+up|delete|remove)\b", low_raw):
            failed = True
        if res.intent == "notes_list":
            try:
                from sios.core.everyday_file_actions import looks_like_file_action

                if looks_like_file_action(raw):
                    failed = True
            except Exception:
                pass
        if not failed:
            return False
        try:
            from sios.core.everyday_smart import looks_everyday

            return looks_everyday(raw)
        except Exception:
            return False
    if "Unsupported capability" in reply:
        return True
    if res.intent == "human_file_find" and not reply.startswith("No matching files"):
        try:
            from sios.core.everyday_file_actions import looks_like_file_action

            if not looks_like_file_action(raw):
                return False
        except Exception:
            return False
    if res.intent == "live_explainer":
        try:
            from sios.core.everyday_vocab import is_network_trouble_request

            return is_network_trouble_request(raw.lower())
        except Exception:
            return False
    if res.intent == "file_recovery_preview" and "no recoverable file" in reply.lower():
        return True
    if res.intent == "voice_comfort" and re.search(r"\b(?:bigger|larger|smaller|tiny|hard to read)\b", raw.lower()):
        return True
    if res.intent == "app_goal_concierge":
        # Reconsider only when the concierge echoed the user's phrase back as an app name (unknown catalog fallback).
        low = raw.strip().lower().rstrip("?.! ")
        head = reply.lower().split(" is a good fit")[0].split(" may feel a bit heavy")[0].strip()
        echoed = (reply[:1].islower() and head in low) or (len(head.split()) >= 3 and head in low)
        if not echoed:
            return False
    try:
        from sios.core.everyday_smart import looks_everyday

        return looks_everyday(raw)
    except Exception:
        return False


# Requests the deterministic rules or the Breath shell already answer without AI.
# The local AI planner only runs for text nothing deterministic recognised; it must
# not take over a clear "open <file with a known extension>" request (the
# open-anything route declines the legacy bare "open VLC.dmg" so the shell can show
# its Open Anything card) or a phrase the Breath shell answers with its own card
# (Ants privacy proof, active brain). Otherwise the planner answers slowly when a
# local model is running and the deterministic card is never shown (ADR 0201).
_OPEN_REQUEST_VERB_RE = re.compile(
    r"\b(?:open|launch|run|start|execute|install|extract|unpack|show|view|play"
    r"|ouvrir|ouvre|ouvrez|lancer|lance|lancez|d[ée]marrer|d[ée]marre|ex[ée]cuter|ex[ée]cute|installer|installe)"
    r"\b|открыть|открой|откройте|запустить|запусти|запустите|установить|установи",
    re.IGNORECASE,
)
_SHELL_CARD_RE = re.compile(
    r"prove my privacy|ants privacy|prouve ma vie priv|докажи мою приватность"
    r"|which brain|model scout|quel cerveau|какой мозг",
    re.IGNORECASE,
)


def _clear_file_open_request(raw: str) -> bool:
    """True for a short request that names a file with a known extension and asks to open it."""
    text = (raw or "").strip()
    if not text or len(text) > 120 or chr(10) in text:
        return False
    if _OPEN_FILE_EXT_RE.search(text) is None:
        return False
    return _OPEN_REQUEST_VERB_RE.search(text) is not None


def _deterministic_answer_expected(raw: str) -> bool:
    """True when a deterministic card or route owns this request, so the AI planner is skipped."""
    if _clear_file_open_request(raw):
        return True
    return _SHELL_CARD_RE.search(raw or "") is not None



# Words that any early everyday answer (safety refusal, vague "fix it", installed-app list) must contain.
# Lets ordinary first replies skip importing the everyday layer.
_EVERYDAY_EARLY_HINTS = (
    "delete", "erase", "remove", "wipe", "clear", "format", "send", "share", "email", "give", "upload", "post",
    "show", "read", "print", "display", "open", "cat", "reveal", "tell", "content", "security", "firewall",
    "protection", "safety", "antivirus", "disable", "fix", "repair", "software", "program", "application", "app",
    "efface", "supprime", "envoie", "partage", "mot", "cl", "удали", "сотри", "отформатируй", "отправь",
    "перешли", "парол", "ключ", "/etc/", ".ssh", "id_ed25519", "id_rsa", "passwd", "home folder",
)


def _everyday_early_possible(low: str) -> bool:
    return any(h in low for h in _EVERYDAY_EARLY_HINTS)


def _route_everyday_smart(
    raw: str,
    base: Path,
    home_dir: Path | str | None,
    *,
    lang: str,
    lan_url: str,
    input_style: str,
    confirm_fn: Any,
    context: Any,
    on_progress: Any,
    early: bool = False,
) -> ChatRouteResult | None:
    """Everyday-request layer (ADR 0203): casual, vague, multilingual and follow-up asks."""
    try:
        from sios.core.everyday_smart import try_everyday, try_everyday_early
    except ImportError:
        return None

    def _reroute(phrase: str) -> dict[str, Any] | None:
        sub = route_chat_message(
            phrase,
            base_dir=base,
            lang=lang,
            lan_url=lan_url,
            record_continuity=False,
            input_style=input_style,
            confirm_fn=confirm_fn,
            context=context,
            home_dir=home_dir,
            on_progress=on_progress,
            enable_ai_planner=False,
            _from_followup=True,
            _skip_everyday=True,
        )
        if not sub.handled:
            return None
        return {"reply": sub.reply, "intent": sub.intent, "tab": sub.suggested_tab, "data": dict(sub.data)}

    try:
        fn = try_everyday_early if early else try_everyday
        got = fn(raw, base_dir=base, home_dir=home_dir, reroute=_reroute)
    except Exception:
        return None
    if not got or not str(got.get("reply") or "").strip():
        return None
    return _result(
        str(got.get("reply") or ""),
        str(got.get("intent") or "everyday_smart"),
        str(got.get("tab") or ""),
        dict(got.get("data") or {}),
    )


def _route_semantic_fallback(raw: str, base: Path) -> ChatRouteResult | None:
    """Offline semantic NLU fallback for everyday natural phrasings missed by rigid regexes."""
    from sios.core.multilingual_fastpath import is_multistep_request

    if is_multistep_request(raw):
        return None
    from sios.core.nlu_intent import classify_semantic_intent

    if re.search(r"\bi\s+wanna\s+use\s+(?:the\s+)?(?:pc|computer)\s+manually\b", raw, re.IGNORECASE):
        return None
    if raw.strip().lower() == "open vlc.dmg":
        return None
    if re.match(r"^(?:why|is\s+that|would\s+that|could\s+that|what\s+about\s+that|explain\s+that)\b", raw.strip(), re.I):
        return None
    cap_id, score = classify_semantic_intent(raw)
    if not cap_id or score < 2.2:
        return None
    from sios.core.human_orchestrator import run_orchestrated_request

    res = run_orchestrated_request(raw, execute_readonly=True, sios_home=base, max_steps=1)
    if not res.get("ok") or not res.get("steps"):
        return None
    step = res["steps"][0]
    if step.get("status") == "unmatched":
        return None
    step_data = step.get("data") if isinstance(step.get("data"), dict) else {}
    if step_data.get("error") == "unsupported_capability" or str(step.get("summary") or "").startswith("Unsupported capability"):
        # An internal "unsupported" message is never a useful answer; let later routes or the agent try.
        return None
    tab_map = {
        "file_recovery": "rewind",
        "rewind_timeline": "rewind",
        "personal_backup": "rewind",
        "live_explainer": "health",
        "power_startup": "health",
        "os_checkup": "health",
        "open_anything": "apps",
        "hardware_preflight": "health",
        "mode_bridge": "",
        "self_repair": "health",
        "storage_cleanup": "files",
        "duplicate_scan": "files",
        "privacy_receipt": "privacy",
        "trust_center": "privacy",
        "focus_start": "comfort",
        "voice_comfort": "comfort",
        "app_concierge": "apps",
        "device_helper": "devices",
    }
    tab = tab_map.get(cap_id, "health")
    return _result(str(step.get("summary") or res.get("combined_reply") or ""), cap_id, tab, step.get("data") or {})


def _route_local_ai_planner(
    raw: str,
    *,
    base: Path,
    home_dir: Path | str | None = None,
    context: Any = None,
    ai_backend_factory: Any = None,
    llm_planner_fn: Any = None,
    on_progress: Any = None,
) -> ChatRouteResult | None:
    """Invoke the bounded local-AI planner and return plan, clarify, or fallback result."""
    from sios.core.local_planner import propose_local_ai_plan
    from sios.core.pending_confirm import set_pending_proposal
    from sios.core.task_chain import format_chain_plan_reply

    slow_cb = None
    if callable(on_progress):
        slow_cb = lambda msg: on_progress({"stage": "planner", "message": msg})

    plan_res = propose_local_ai_plan(
        raw,
        base_dir=base,
        home_dir=home_dir,
        context=context,
        ai_backend_factory=ai_backend_factory,
        llm_fn=llm_planner_fn,
        on_slow=slow_cb,
    )
    if plan_res.valid and plan_res.plan is not None:
        set_pending_proposal(
            base,
            action="task_chain_execute",
            target_id=plan_res.plan.chain_id,
            summary=f"run all {len(plan_res.plan.steps)} steps in this plan",
            meta={
                "plan": plan_res.plan.to_dict(),
                "home_dir": str(home_dir) if home_dir is not None else "",
            },
        )
        return _result(
            format_chain_plan_reply(plan_res.plan),
            "local_ai_plan",
            "files",
            {
                "read_only": True,
                "mutated": False,
                "pending_proposal": True,
                "plan": plan_res.plan.to_dict(),
                "backend": plan_res.backend_name,
                "model": plan_res.model_name,
                "latency_ms": plan_res.latency_ms,
                "confidence": plan_res.confidence,
                "escalated": plan_res.escalated,
                "repaired": plan_res.repaired,
                "budget_s": plan_res.budget_s,
            },
        )
    if plan_res.needs_clarification:
        return _result(
            plan_res.clarify_reply,
            "local_ai_plan_clarify",
            "",
            {
                "read_only": True,
                "mutated": False,
                "needs_clarification": True,
                "clarify_options": [dict(o) for o in plan_res.clarify_options[:2]],
                "confidence": plan_res.confidence,
                "confidence_reasons": list(plan_res.confidence_reasons),
                "escalated": plan_res.escalated,
                "backend": plan_res.backend_name,
                "model": plan_res.model_name,
                "latency_ms": plan_res.latency_ms,
                "budget_s": plan_res.budget_s,
            },
        )
    if plan_res.rejection_reason not in {"no_local_backend", "disabled"}:
        return _result(
            plan_res.fallback_reply,
            "local_ai_plan_fallback",
            "",
            {
                "read_only": True,
                "mutated": False,
                "rejection_reason": plan_res.rejection_reason,
                "timed_out": plan_res.timed_out,
                "escalated": plan_res.escalated,
                "backend": plan_res.backend_name,
                "model": plan_res.model_name,
                "latency_ms": plan_res.latency_ms,
                "budget_s": plan_res.budget_s,
            },
        )
    return None
