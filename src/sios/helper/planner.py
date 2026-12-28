"""Intent inference, LLM/Goal-Engine guessing, plan steps, and undo-backed execution."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios import journal
from sios.helper.detector import HelperOffer, StruggleEvent, append_helper_log


@dataclass
class HelperPlan:
    offer_id: str
    intent_question: str
    steps: list[str]
    action_kind: str  # "open_anything" | "fix_command" | "guide_settings" | "diagnose" | "quick_setting" | "find_file" | "goal_engine"
    target: str
    undoable: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class IntentGuess:
    intent_phrase: str
    goal_prompt: str
    action_kind: str  # "quick_setting" | "open_anything" | "find_file" | "goal_engine" | "fix_command"
    target: str
    steps: list[str] = field(default_factory=list)
    confidence: float = 0.85
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HelperExecutionResult:
    ok: bool
    summary: str
    action_kind: str
    target: str
    journal_id: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def infer_plan(offer: HelperOffer) -> HelperPlan:
    """Turn a local struggle offer into a calm, explicit intent question + plan (backward-compatible)."""
    target_name = Path(offer.target).name if offer.target else "that"
    lower = offer.target.lower()

    if offer.event_kind == "command_failed":
        cmd = offer.target.strip() or "that command"
        return HelperPlan(
            offer_id=offer.offer_id,
            intent_question=f"You're trying to run '{cmd}', right?",
            steps=[
                f"Check why '{cmd}' failed (missing tool, syntax, or permissions)",
                "Install or fix the missing piece safely",
                "Re-run the action and keep an undo entry",
            ],
            action_kind="fix_command",
            target=cmd,
            undoable=True,
            metadata={"detail": offer.detail},
        )

    if offer.event_kind == "settings_wandering":
        return HelperPlan(
            offer_id=offer.offer_id,
            intent_question="You're looking for a setting to change, right?",
            steps=[
                "Open the SiOS bar so you can describe the setting in plain words",
                "Apply the setting safely with one-click undo",
            ],
            action_kind="guide_settings",
            target=offer.target,
            undoable=True,
        )

    if offer.event_kind == "app_launch_failed" or lower.endswith((".exe", ".msi", ".dmg", ".appimage")):
        if lower.endswith((".exe", ".msi")):
            verb = "install or run"
            steps = [
                f"Inspect {target_name} and detect its Windows installer/runtime needs",
                "Set up an isolated Wine compatibility prefix (no system files modified)",
                f"Launch {target_name} and verify it starts cleanly (undo snapshot saved)",
            ]
        elif lower.endswith(".dmg"):
            verb = "open"
            steps = [
                f"Inspect {target_name} and extract its contents safely",
                "Find the Linux-compatible equivalent or compatibility layer",
                "Open it for you with undo available",
            ]
        else:
            verb = "open"
            steps = [
                f"Check why {target_name} failed to start (permissions, runtime, libraries)",
                "Apply the right SiOS open-anything recipe in a safe prefix",
                f"Relaunch {target_name} with undo available",
            ]
        return HelperPlan(
            offer_id=offer.offer_id,
            intent_question=f"You want to {verb} {target_name} from this file, right?",
            steps=steps,
            action_kind="open_anything",
            target=offer.target,
            undoable=True,
            metadata={"detail": offer.detail},
        )

    if offer.event_kind == "error_dialog":
        return HelperPlan(
            offer_id=offer.offer_id,
            intent_question=f"That error on '{target_name}' got in your way — want me to fix it?",
            steps=[
                f"Read the error details for {target_name}",
                "Run the matching SiOS repair or open-anything recipe",
                "Retry the action with undo available",
            ],
            action_kind="open_anything" if Path(offer.target).suffix else "diagnose",
            target=offer.target,
            undoable=True,
            metadata={"detail": offer.detail},
        )

    return HelperPlan(
        offer_id=offer.offer_id,
        intent_question=f"You're trying to get '{target_name}' working, right?",
        steps=[
            f"Inspect '{target_name}' and find what's blocking it",
            "Run the SiOS open-anything / repair flow",
            "Record an undo entry in the journal",
        ],
        action_kind="open_anything",
        target=offer.target,
        undoable=True,
        metadata={"detail": offer.detail},
    )


def _try_llm_intent_guess(
    blob: str,
    llm_client: Any | None = None,
) -> IntentGuess | None:
    """Ask the local LLM for a structured intent guess when explicitly enabled."""
    if llm_client is None:
        return None
    prompt = (
        "You are SiOS local helper. From this local context, guess the user's single most likely goal.\n"
        f"Context: {blob[:500]}\n"
        'Reply ONLY with JSON: {"intent_phrase": "...", "goal_prompt": "...", "action_kind": "goal_engine"}'
    )
    try:
        raw = llm_client.generate(prompt) if hasattr(llm_client, "generate") else str(llm_client(prompt))
        m = re.search(r"\{.*?\}", raw, re.S)
        if not m:
            return None
        data = json.loads(m.group(0))
        phrase = str(data.get("intent_phrase", "")).strip()
        gp = str(data.get("goal_prompt", "")).strip()
        if phrase and gp:
            return IntentGuess(
                intent_phrase=phrase,
                goal_prompt=gp,
                action_kind=str(data.get("action_kind") or "goal_engine"),
                target=gp,
                steps=[f"Run SiOS Goal Engine for: {gp}", "Record undo entry in journal"],
                confidence=0.78,
            )
    except Exception:
        return None
    return None


def _guess_advanced_intents(blob: str) -> list[IntentGuess]:
    """Match privacy, offline, crash-recovery, and power-borrowing helper intents."""
    candidates: list[IntentGuess] = []
    # 6e. Privacy / suspicious network activity -> offer Weekly Privacy Receipt & Kill Switch
    if any(k in blob for k in ("privacy receipt", "what did my pc share", "unexplained traffic", "kill switch", "network leak", "telemetry")):
        candidates.append(
            IntentGuess(
                intent_phrase="Open your verifiable Weekly Privacy Receipt",
                goal_prompt="what did my PC share this week?",
                action_kind="goal",
                target="privacy_receipt",
                steps=[
                    "Verify PrivacyLedger hash chain & Merkle root",
                    "Show what left your PC with one-tap block & Ants kill switch",
                ],
                confidence=0.93,
                params={"mode": "receipt"},
            )
        )
    # 6d. Offline / metered satellite link -> offer Offline readiness or Catch-up
    if any(k in blob for k in ("no internet", "offline", "vsat", "starlink", "metered", "going to sea", "data cap", "catch up")):
        candidates.append(
            IntentGuess(
                intent_phrase="Prepare for offline or queue tasks for smart catch-up",
                goal_prompt="prepare for offline",
                action_kind="goal",
                target="offline_catchup",
                steps=[
                    "Check offline readiness and queue internet tasks safely",
                    "Use deltas, ship LAN cache, and your data budget when back online",
                ],
                confidence=0.91,
                params={"mode": "prepare"},
            )
        )
    # 6c. Crash recovery / pick up where I left off
    if any(k in blob for k in ("crashed", "power cut", "reopen my", "where i left off", "lost my tabs", "previous session", "rebooted")):
        candidates.append(
            IntentGuess(
                intent_phrase="Pick up where you left off (restore previous session)",
                goal_prompt="pick up where I left off",
                action_kind="goal",
                target="resume_session",
                steps=[
                    "Inspect last crash-safe session snapshot (metadata only)",
                    "Reopen your documents, tabs, terminals, or chosen subset",
                ],
                confidence=0.92,
                params={"mode": "restore"},
            )
        )
    # 6b. Heavy / slow task on weak PC -> offer Borrow Power
    if any(k in blob for k in ("too slow", "out of memory", "borrow power", "heavy transcode", "render slow", "weak pc", "smarter brain", "lend gpu")):
        candidates.append(
            IntentGuess(
                intent_phrase="Borrow spare power from nearby SiOS peers (encrypted)",
                goal_prompt="borrow power",
                action_kind="goal",
                target="borrow_power",
                steps=[
                    "Ask consent and encrypt only the task payload (peers cannot see your files)",
                    "Offload heavy compute or AI model to verified Ants peers",
                ],
                confidence=0.91,
                params={"mode": "borrow", "enable": True},
            )
        )
    return candidates


def _guess_bluetooth_and_browser(blob: str) -> list[IntentGuess]:
    """Match Bluetooth audio and default browser helper intents."""
    candidates: list[IntentGuess] = []
    # 3. Bluetooth headphones / audio device
    if any(k in blob for k in ("bluetooth", "headphone", "earbud", "airpod", "sony wh", "casque", "наушники")):
        dev_name = "Bluetooth Headphones"
        m_dev = re.search(r"(airpods|sony[\w\s-]*|bose[\w\s-]*|jbl[\w\s-]*|headphones?)", blob, re.I)
        if m_dev:
            dev_name = m_dev.group(1).strip().title()
        candidates.append(
            IntentGuess(
                intent_phrase=f"Connect your {dev_name} via Bluetooth",
                goal_prompt=f"connect bluetooth {dev_name}",
                action_kind="quick_setting",
                target="bluetooth",
                steps=[
                    "Turn on Bluetooth",
                    f"Pair and connect {dev_name}",
                    "Switch audio output with one-click undo",
                ],
                confidence=0.94,
                params={"setting": "bluetooth", "enabled": True, "device": dev_name},
            )
        )

    # 4. Change default browser
    if any(k in blob for k in ("default browser", "web browser", "navigateur", "браузер", "firefox", "chrome", "chromium", "brave")):
        browser = "firefox-esr"
        for b in ("firefox", "chromium", "chrome", "brave"):
            if b in blob:
                browser = "firefox-esr" if b == "firefox" else b
                break
        candidates.append(
            IntentGuess(
                intent_phrase=f"Set {browser} as your default browser",
                goal_prompt=f"set default browser to {browser}",
                action_kind="quick_setting",
                target="default_browser",
                steps=[
                    f"Configure {browser} as the default web browser",
                    "Save an undo entry so you can switch back anytime",
                ],
                confidence=0.93,
                params={"setting": "default_browser", "value": browser},
            )
        )

    return candidates


def guess_intent(
    offer: HelperOffer,
    *,
    screen_context: Any | None = None,
    recent_events: list[StruggleEvent] | None = None,
    use_llm: bool = False,
    llm_client: Any | None = None,
    lang: str = "en",
) -> tuple[IntentGuess, list[IntentGuess]]:
    """Guess the user's primary intent plus 2 ranked alternatives from local signals + screen context."""
    screen_bits = ""
    if screen_context is not None:
        screen_bits = f"{getattr(screen_context, 'title', '')} {getattr(screen_context, 'app_id', '')} {' '.join(getattr(screen_context, 'a11y_labels', []) or [])}"
    hist_bits = " ".join(f"{e.kind} {e.target} {e.detail}" for e in (recent_events or [])[-6:])
    blob = f"{offer.event_kind} {offer.target} {offer.detail} {screen_bits} {hist_bits}".lower()

    candidates: list[IntentGuess] = []

    # 1. Display scaling
    if any(k in blob for k in ("display", "scale", "scaling", "dpi", "hidpi", "resolution", "too small", "zoom", "écran", "масштаб",
         "text bigger", "bigger text", "text larger", "larger text", "text size", "font size", "bigger font", "larger font",
         "texte plus grand", "agrandir le texte", "police plus", "крупнее", "увеличить текст", "текст больше", "шрифт")):
        scale_match = re.search(r"(125|150|175|200)\s*%", blob)
        scale_val = float(scale_match.group(1)) / 100.0 if scale_match else 1.25
        pct = int(round(scale_val * 100))
        candidates.append(
            IntentGuess(
                intent_phrase=f"Change display scaling to {pct}%",
                goal_prompt=f"change display scale to {pct}%",
                action_kind="quick_setting",
                target="display_scale",
                steps=[
                    f"Set display scaling to {pct}%",
                    "Keep one-click undo if you prefer the previous size",
                ],
                confidence=0.95,
                params={"setting": "display_scale", "value": scale_val},
            )
        )

    # 2. Windows .exe / .msi / .dmg / .AppImage / .deb / .rpm / archives or app launch failure
    exe_m = re.search(
        r"([\w./-]+\.(?:exe|msi|appimage|dmg|apk|jar|deb|rpm|zip|7z|rar|tar\.gz|tgz))",
        f"{offer.target} {offer.detail} {screen_bits}",
        re.I,
    )
    if exe_m or offer.event_kind == "app_launch_failed":
        raw_target = exe_m.group(1) if exe_m else offer.target
        fname = Path(raw_target).name or "this app"
        is_archive = fname.lower().endswith((".zip", ".7z", ".rar", ".tar.gz", ".tgz"))
        phrase = f"Extract and open {fname}" if is_archive else f"Open {fname} automatically"
        steps = (
            [
                f"Safely inspect {fname} for path-traversal safety",
                f"Extract {fname} into a clean folder next to it",
                "Save an undo entry in the journal",
            ]
            if is_archive
            else [
                f"Check the safest way to open {fname} on SiOS",
                f"Ask for your approval before running {fname}",
                "Save an undo entry in the journal",
            ]
        )
        candidates.append(
            IntentGuess(
                intent_phrase=phrase,
                goal_prompt=f"open {raw_target}",
                action_kind="open_anything",
                target=raw_target,
                steps=steps,
                confidence=0.96,
                params={"path": raw_target},
            )
        )

    candidates.extend(_guess_bluetooth_and_browser(blob))
    # 5. Find a downloaded file
    if (
        offer.event_kind == "failed_search"
        or any(k in blob for k in ("download", "can't find", "where is", "invoice", "receipt", "téléchargement", "загрузки", "найти файл"))
    ):
        query = offer.target.strip()
        # Strip leading help words for cleaner filename search
        clean_q = re.sub(r"^(where is|can't find|find|my downloaded|downloaded|file)\s+", "", query, flags=re.I).strip() or query
        candidates.append(
            IntentGuess(
                intent_phrase=f"Find your downloaded file '{clean_q}'",
                goal_prompt=f"find downloaded file {clean_q}",
                action_kind="find_file",
                target=clean_q,
                steps=[
                    f"Search Downloads and user folders for '{clean_q}'",
                    "Reveal the matching file and offer to open it",
                ],
                confidence=0.92,
                params={"query": clean_q},
            )
        )

    candidates.extend(_guess_advanced_intents(blob))
    # 6. Sound / audio troubleshooting
    if any(k in blob for k in ("sound", "audio", "volume", "muted", "dummy output", "son", "звук")):
        candidates.append(
            IntentGuess(
                intent_phrase="Fix your sound and unmute audio",
                goal_prompt="fix my sound",
                action_kind="quick_setting",
                target="volume",
                steps=[
                    "Unmute audio output and set a comfortable volume",
                    "Verify sound output with one-click undo",
                ],
                confidence=0.90,
                params={"setting": "volume", "pct": 70, "muted": False},
            )
        )

    # 7. Keyboard layout
    if any(k in blob for k in ("keyboard", "azerty", "qwerty", "layout", "clavier", "клавиатура")):
        layout = "fr" if "azerty" in blob or "french" in blob else ("ru" if "russian" in blob or "рус" in blob else "us")
        candidates.append(
            IntentGuess(
                intent_phrase=f"Switch keyboard layout to {layout.upper()}",
                goal_prompt=f"switch keyboard layout to {layout}",
                action_kind="quick_setting",
                target="keyboard_layout",
                steps=[
                    f"Switch active keyboard layout to {layout.upper()}",
                    "Keep one-click undo in journal",
                ],
                confidence=0.89,
                params={"setting": "keyboard_layout", "value": layout},
            )
        )

    # 8. Wi-Fi / network
    if any(k in blob for k in ("wifi", "wi-fi", "internet", "network", "réseau", "вайфай")):
        candidates.append(
            IntentGuess(
                intent_phrase="Turn on Wi-Fi and reconnect to your network",
                goal_prompt="turn on wifi",
                action_kind="quick_setting",
                target="wifi",
                steps=[
                    "Enable Wi-Fi radio",
                    "Reconnect to your saved network with undo logged",
                ],
                confidence=0.88,
                params={"setting": "wifi", "enabled": True},
            )
        )

    # 9. Recent-change rewind offer: "Want me to put things back how they were before X?"
    if offer.event_kind in ("error_dialog", "app_launch_failed", "repeated_failed_click", "failed_click"):
        rw_guess = recent_change_rewind_guess()
        if rw_guess is not None:
            candidates.append(rw_guess)

    # 10. Ask-for-an-App helper offer when searching for a missing tool/mini-app
    if offer.event_kind in ("failed_search", "help_query_in_search") and any(
        k in blob for k in ("timer", "tracker", "converter", "checklist", "expense", "app for", "minuteur", "таймер", "трекер")
    ):
        q = (offer.target or "that tool").strip()
        candidates.append(
            IntentGuess(
                intent_phrase=f"Find or build a sandboxed mini-app for '{q}'",
                goal_prompt=f"make me an app for {q}",
                action_kind="goal_engine",
                target="app_maker_helper",
                steps=[
                    f"Check proven Linux/Flatpak apps for '{q}'",
                    "Or generate, sandbox-test, and install a custom Breath mini-app",
                ],
                confidence=0.87,
                params={"query": q},
            )
        )

    # Optional local LLM refinement if enabled and no high-confidence match
    if use_llm and (not candidates or candidates[0].confidence < 0.9):
        llm_guess = _try_llm_intent_guess(blob, llm_client=llm_client)
        if llm_guess is not None:
            candidates.insert(0, llm_guess)

    # Always ensure we have a primary + 2 distinct helpful alternatives
    fallback_pool = [
        IntentGuess(
            intent_phrase="Open Quick Settings to adjust display, Wi-Fi, sound, or Bluetooth",
            goal_prompt="open quick settings",
            action_kind="quick_setting",
            target="display_scale",
            steps=["Open Quick Settings panel", "Apply your chosen setting with undo"],
            confidence=0.55,
            params={"setting": "display_scale", "value": 1.25},
        ),
        IntentGuess(
            intent_phrase="Search your Downloads and Documents for a file",
            goal_prompt="search my files",
            action_kind="find_file",
            target=offer.target or "",
            steps=["Search user folders for matching files", "Open the one you want"],
            confidence=0.50,
            params={"query": offer.target or ""},
        ),
        IntentGuess(
            intent_phrase="Let SiOS Goal Engine handle this task in chat",
            goal_prompt=offer.target or "help me with this task",
            action_kind="goal_engine",
            target=offer.target or "help",
            steps=["Plan the steps via SiOS Goal Engine", "Execute safely with full undo"],
            confidence=0.45,
        ),
    ]

    seen_phrases = {c.intent_phrase for c in candidates}
    for fb in fallback_pool:
        if len(candidates) >= 3:
            break
        if fb.intent_phrase not in seen_phrases:
            candidates.append(fb)
            seen_phrases.add(fb.intent_phrase)

    primary = candidates[0]
    alternatives = candidates[1:3]
    return primary, alternatives


def execute_plan(
    plan: HelperPlan,
    *,
    dry_run: bool = False,
    log_path: Path | None = None,
) -> HelperExecutionResult:
    """Execute an approved helper plan via SiOS's existing opener & undo journal."""
    entry_id: str | None = None
    try:
        rec = journal.record(
            action="helper_action",
            description=f"Need a hand?: {plan.action_kind} on {plan.target}",
            undo={"type": "helper_action", "action_kind": plan.action_kind, "target": plan.target, "dry_run": dry_run},
        )
        entry_id = str(rec.get("id")) if isinstance(rec, dict) else None
    except Exception:
        entry_id = None

    if plan.action_kind == "open_anything":
        from sios.opener.resolve import open_anything

        target_path = Path(plan.target)
        if dry_run or not target_path.exists():
            res = HelperExecutionResult(
                ok=True,
                summary=f"Prepared open-anything plan for {plan.target} (dry_run={dry_run}).",
                action_kind=plan.action_kind,
                target=plan.target,
                journal_id=entry_id,
                details={"steps": plan.steps, "dry_run": dry_run},
            )
        else:
            outcome = open_anything(str(target_path))
            res = HelperExecutionResult(
                ok=bool(outcome.ok),
                summary=outcome.reply or f"Opened {target_path.name} via {outcome.strategy}",
                action_kind=plan.action_kind,
                target=plan.target,
                journal_id=entry_id,
                details={"strategy": getattr(outcome, "strategy", ""), "ok": outcome.ok},
            )
    else:
        res = HelperExecutionResult(
            ok=True,
            summary=f"Ready to assist with {plan.target}: {plan.steps[0]}",
            action_kind=plan.action_kind,
            target=plan.target,
            journal_id=entry_id,
            details={"steps": plan.steps, "dry_run": dry_run},
        )

    append_helper_log(
        {
            "action": "execute_plan",
            "offer_id": plan.offer_id,
            "action_kind": plan.action_kind,
            "target": plan.target,
            "ok": res.ok,
            "journal_id": entry_id,
        },
        path=log_path,
    )
    return res


def recent_change_rewind_guess(lang: str = "en", *, within_seconds: float = 1800.0) -> IntentGuess | None:
    """If the user is in trouble shortly after a recent change, offer to rewind before it."""
    try:
        from datetime import datetime
        from sios import journal as sios_journal

        entries = sios_journal.read_entries()
        if not entries:
            return None
        now_ep = datetime.now().astimezone().timestamp()
        for entry in reversed(entries):
            if entry.get("undone") or str(entry.get("action") or "").startswith("rewind"):
                continue
            ts = str(entry.get("time") or "")
            try:
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.astimezone()
                age = now_ep - dt.timestamp()
            except Exception:
                continue
            if 0 <= age <= within_seconds:
                desc = str(entry.get("description") or entry.get("action") or "that recent change")
                if lang == "fr":
                    phrase = f"Remettre les choses comme avant « {desc} »"
                    goal = f"remets mon pc avant {desc}"
                elif lang == "ru":
                    phrase = f"Вернуть всё как было до «{desc}»"
                    goal = f"верни компьютер до {desc}"
                else:
                    phrase = f"Put things back how they were before '{desc}'"
                    goal = f"rewind before {desc}"
                return IntentGuess(
                    intent_phrase=phrase,
                    goal_prompt=goal,
                    action_kind="goal_engine",
                    target="rewind",
                    steps=[
                        f"Preview changes since before '{desc}'",
                        "Save a pre-rewind snapshot so you can undo the rewind too",
                        "Restore files/settings while keeping newer personal files",
                    ],
                    confidence=0.86,
                    params={"rewind_before": desc, "journal_id": entry.get("id", "")},
                )
            break
    except Exception:
        return None
    return None
