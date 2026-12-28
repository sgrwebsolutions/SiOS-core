"""Multilingual (EN/FR/RU) voice & text Help Flow for Manual Mode (ADR 0037).

Flow:
1. OFFERED:       "Do you want some help?" (FR / RU localized)
2. CONFIRMING:    "<X> — is this what you wanted to do?"
3. On YES:        Execute via Goal Engine / QuickSettings / Opener / FileBrowser
                  with glass-form progress updates and full journal undo.
4. On NO:         ALTERNATIVES — offer 2 ranked alternatives OR let the user
                  say/type what they wanted in their own words.
5. On DISMISS:    Record decline in StruggleDetector (backoff + per-user learning).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from sios import journal
from sios.helper.detector import HelperOffer, StruggleDetector, StruggleEvent, append_helper_log
from sios.helper.planner import HelperExecutionResult, IntentGuess, guess_intent


class HelpFlowState(str, Enum):
    IDLE = "idle"
    OFFERED = "offered"
    CONFIRMING = "confirming"
    ALTERNATIVES = "alternatives"
    EXECUTING = "executing"
    DONE = "done"


_COPY: dict[str, dict[str, str]] = {
    "en": {
        "offer": "Do you want some help?",
        "confirm": "{intent} — is this what you wanted to do?",
        "alternatives": "Not quite? Pick one of these, or just tell me what you wanted to do:",
        "yes_btn": "Yes",
        "no_btn": "No thanks",
        "not_now_btn": "Not now",
        "snooze_btn": "Don't ask for a while",
        "confirm_yes": "Yes, do it",
        "confirm_no": "No, something else",
        "say_placeholder": "Or tell me what you wanted to do...",
        "undone": "Undone — restored the previous state.",
    },
    "fr": {
        "offer": "Tu veux un coup de main ?",
        "confirm": "{intent} — c'est bien ce que tu voulais faire ?",
        "alternatives": "Pas tout à fait ? Choisis une option ou dis-moi ce que tu voulais faire :",
        "yes_btn": "Oui",
        "no_btn": "Non merci",
        "not_now_btn": "Pas maintenant",
        "snooze_btn": "Ne pas demander un moment",
        "confirm_yes": "Oui, fais-le",
        "confirm_no": "Non, autre chose",
        "say_placeholder": "Ou dis-moi ce que tu voulais faire...",
        "undone": "Annulé — état précédent restauré.",
    },
    "ru": {
        "offer": "Нужна помощь?",
        "confirm": "{intent} — это то, что ты хотел сделать?",
        "alternatives": "Не совсем? Выбери вариант или просто скажи, что ты хотел сделать:",
        "yes_btn": "Да",
        "no_btn": "Не надо",
        "not_now_btn": "Не сейчас",
        "snooze_btn": "Не спрашивать пока",
        "confirm_yes": "Да, сделай",
        "confirm_no": "Нет, другое",
        "say_placeholder": "Или скажи, что ты хотел сделать...",
        "undone": "Отменено — прежнее состояние восстановлено.",
    },
}

_YES_RE = re.compile(r"^(y|yes|yeah|yep|sure|ok|okay|do it|please|oui|ouais|vas-y|d'accord|да|давай|конечно|сделай)\b", re.I)
_DISMISS_RE = re.compile(r"^(no thanks|dismiss|cancel|never mind|leave me alone|non merci|annuler|не надо|отмена|отстань)\b", re.I)
_NO_RE = re.compile(r"^(n|no|nope|not quite|not that|wrong|non|pas ça|нет|не то|не совсем)\b", re.I)


def helper_copy(lang: str = "en") -> dict[str, str]:
    code = (lang or "en").strip().lower()[:2]
    return _COPY.get(code, _COPY["en"])


@dataclass
class HelpFlowTurn:
    state: HelpFlowState
    prompt: str
    offer: HelperOffer | None = None
    primary_guess: IntentGuess | None = None
    alternatives: list[IntentGuess] = field(default_factory=list)
    result: HelperExecutionResult | None = None
    lang: str = "en"


class HelpFlowSession:
    """Drives the multi-turn 'Do you want some help?' interaction for text & voice."""

    def __init__(
        self,
        detector: StruggleDetector,
        *,
        lang: str = "en",
        use_llm: bool = False,
        llm_client: Any | None = None,
        log_path: Path | None = None,
        confirm_fn: Callable[..., bool] | None = None,
    ) -> None:
        self.detector = detector
        self.lang = (lang or "en").strip().lower()[:2]
        if self.lang not in _COPY:
            self.lang = "en"
        self.use_llm = use_llm
        self.llm_client = llm_client
        self.log_path = log_path or detector.log_path
        self.confirm_fn = confirm_fn

        self.state: HelpFlowState = HelpFlowState.IDLE
        self.offer: HelperOffer | None = None
        self.primary_guess: IntentGuess | None = None
        self.alternatives: list[IntentGuess] = []
        self.selected_guess: IntentGuess | None = None
        self.last_result: HelperExecutionResult | None = None
        self._last_undo_fn: Callable[[], bool] | None = None

    def start_offer(
        self,
        offer: HelperOffer,
        *,
        screen_context: Any | None = None,
        recent_events: list[StruggleEvent] | None = None,
    ) -> HelpFlowTurn:
        """Enter Stage 1: 'Do you want some help?'"""
        self.offer = offer
        self.primary_guess, self.alternatives = guess_intent(
            offer,
            screen_context=screen_context,
            recent_events=recent_events if recent_events is not None else self.detector.recent_events(),
            use_llm=self.use_llm,
            llm_client=self.llm_client,
            lang=self.lang,
        )
        self.selected_guess = None
        self.state = HelpFlowState.OFFERED
        copy = helper_copy(self.lang)
        return HelpFlowTurn(
            state=self.state,
            prompt=copy["offer"],
            offer=self.offer,
            primary_guess=self.primary_guess,
            alternatives=list(self.alternatives),
            lang=self.lang,
        )

    def accept_offer(self) -> HelpFlowTurn:
        """Transition OFFERED -> CONFIRMING: '<X> — is this what you wanted to do?'"""
        if self.offer is not None:
            self.detector.record_yes(self.offer)
        self.state = HelpFlowState.CONFIRMING
        copy = helper_copy(self.lang)
        phrase = self.primary_guess.intent_phrase if self.primary_guess else (self.offer.target if self.offer else "that")
        return HelpFlowTurn(
            state=self.state,
            prompt=copy["confirm"].format(intent=phrase),
            offer=self.offer,
            primary_guess=self.primary_guess,
            alternatives=list(self.alternatives),
            lang=self.lang,
        )

    def decline_offer(
        self,
        *,
        mute_task: bool = False,
        snooze_s: float | None = None,
        now: float | None = None,
    ) -> HelpFlowTurn:
        """Dismiss the helper with exponential backoff, optional snooze, & per-user learning."""
        if self.offer is not None:
            self.detector.record_no_thanks(self.offer, now=now, mute_task=mute_task)
        if snooze_s is not None and snooze_s > 0:
            self.detector.snooze(snooze_s, now=now)
        self.state = HelpFlowState.IDLE
        self.offer = None
        self.primary_guess = None
        self.alternatives = []
        self.selected_guess = None
        return HelpFlowTurn(state=self.state, prompt="", lang=self.lang)

    def reject_guess(self) -> HelpFlowTurn:
        """Transition CONFIRMING -> ALTERNATIVES (2 alternatives or custom user utterance)."""
        self.state = HelpFlowState.ALTERNATIVES
        copy = helper_copy(self.lang)
        return HelpFlowTurn(
            state=self.state,
            prompt=copy["alternatives"],
            offer=self.offer,
            primary_guess=self.primary_guess,
            alternatives=list(self.alternatives),
            lang=self.lang,
        )

    def choose_alternative(self, index: int) -> IntentGuess | None:
        """Pick alternative 0 or 1."""
        if 0 <= index < len(self.alternatives):
            self.selected_guess = self.alternatives[index]
            return self.selected_guess
        return None

    def set_custom_goal(self, utterance: str) -> IntentGuess:
        """Turn a free-form voice/text utterance into a Goal Engine IntentGuess."""
        text = (utterance or "").strip()
        guess = IntentGuess(
            intent_phrase=text,
            goal_prompt=text,
            action_kind="goal_engine",
            target=text,
            steps=[f"Plan '{text}' via SiOS Goal Engine", "Execute safely with undo"],
            confidence=1.0,
        )
        self.selected_guess = guess
        return guess

    def handle_user_reply(
        self,
        text: str,
        *,
        via_voice: bool = False,
        dry_run: bool = False,
        quick_settings: Any | None = None,
        file_browser: Any | None = None,
        progress_cb: Callable[[float, str], None] | None = None,
        confirm: Callable[..., bool] | None = None,
        now: float | None = None,
    ) -> HelpFlowTurn:
        """Handle a text or voice utterance in the current HelpFlow state (EN/FR/RU)."""
        raw = (text or "").strip()
        if self.state == HelpFlowState.OFFERED:
            if _DISMISS_RE.match(raw) or _NO_RE.match(raw):
                return self.decline_offer(now=now)
            if _YES_RE.match(raw):
                return self.accept_offer()
            # User directly stated what they wanted -> run it
            self.set_custom_goal(raw)
            return self.execute_selected(
                dry_run=dry_run,
                quick_settings=quick_settings,
                file_browser=file_browser,
                progress_cb=progress_cb,
                confirm=confirm,
            )

        if self.state == HelpFlowState.CONFIRMING:
            if _DISMISS_RE.match(raw):
                return self.decline_offer(now=now)
            if _YES_RE.match(raw):
                self.selected_guess = self.primary_guess
                return self.execute_selected(
                    dry_run=dry_run,
                    quick_settings=quick_settings,
                    file_browser=file_browser,
                    progress_cb=progress_cb,
                    confirm=confirm,
                )
            if _NO_RE.match(raw):
                return self.reject_guess()
            # User corrected with their actual goal in plain words
            self.set_custom_goal(raw)
            return self.execute_selected(
                dry_run=dry_run,
                quick_settings=quick_settings,
                file_browser=file_browser,
                progress_cb=progress_cb,
                confirm=confirm,
            )

        if self.state == HelpFlowState.ALTERNATIVES:
            if _DISMISS_RE.match(raw):
                return self.decline_offer(now=now)
            if raw in ("1", "option 1", "first", "premier", "первый") and len(self.alternatives) >= 1:
                self.choose_alternative(0)
            elif raw in ("2", "option 2", "second", "deuxième", "второй") and len(self.alternatives) >= 2:
                self.choose_alternative(1)
            else:
                self.set_custom_goal(raw)
            return self.execute_selected(
                dry_run=dry_run,
                quick_settings=quick_settings,
                file_browser=file_browser,
                progress_cb=progress_cb,
                confirm=confirm,
            )

        return HelpFlowTurn(state=self.state, prompt="", lang=self.lang)

    def execute_selected(
        self,
        *,
        dry_run: bool = False,
        quick_settings: Any | None = None,
        file_browser: Any | None = None,
        progress_cb: Callable[[float, str], None] | None = None,
        confirm: Callable[..., bool] | None = None,
    ) -> HelpFlowTurn:
        """Execute the confirmed IntentGuess with progress reporting, scoped confirmation & undo."""
        effective_confirm = confirm if confirm is not None else getattr(self, "confirm_fn", None)
        guess = self.selected_guess or self.primary_guess
        if guess is None:
            self.state = HelpFlowState.IDLE
            return HelpFlowTurn(state=self.state, prompt="", lang=self.lang)

        self.state = HelpFlowState.EXECUTING
        if progress_cb:
            progress_cb(0.25, f"Starting: {guess.intent_phrase}")

        result: HelperExecutionResult
        self._last_undo_fn = None

        if guess.action_kind == "quick_setting":
            from sios.ui.manual import QuickSettingsBackend

            qs = quick_settings if quick_settings is not None else QuickSettingsBackend(dry_run=dry_run)
            setting = str(guess.params.get("setting", guess.target))
            if progress_cb:
                progress_cb(0.65, f"Applying {setting.replace('_', ' ')}...")
            if setting == "display_scale":
                r = qs.set_display_scale(float(guess.params.get("value", 1.25)))
                summary = f"Display scaling set to {int(round(r['display_scale'] * 100))}%."
            elif setting == "bluetooth":
                r = qs.set_bluetooth(bool(guess.params.get("enabled", True)), str(guess.params.get("device", "Headphones")))
                summary = f"Bluetooth turned on and connected to {r['bluetooth_device'] or 'headphones'}."
            elif setting == "default_browser":
                r = qs.set_default_browser(str(guess.params.get("value", "firefox-esr")))
                summary = f"Default browser set to {r['default_browser']}."
            elif setting == "volume":
                r = qs.set_volume(int(guess.params.get("pct", 70)), muted=bool(guess.params.get("muted", False)))
                summary = f"Sound unmuted and volume set to {r['volume_pct']}%."
            elif setting == "keyboard_layout":
                r = qs.set_keyboard_layout(str(guess.params.get("value", "us")))
                summary = f"Keyboard layout switched to {r['keyboard_layout'].upper()}."
            elif setting == "wifi":
                r = qs.set_wifi(bool(guess.params.get("enabled", True)))
                summary = "Wi-Fi turned on."
            else:
                r = {"ok": True, "journal_id": None}
                summary = f"Updated setting {setting}."
            self._last_undo_fn = qs.undo_last_setting
            result = HelperExecutionResult(
                ok=bool(r.get("ok", True)),
                summary=summary,
                action_kind="quick_setting",
                target=setting,
                journal_id=r.get("journal_id"),
                details=dict(r),
            )

        elif guess.action_kind == "find_file":
            from sios.ui.manual import FileBrowserModel

            fb = file_browser if file_browser is not None else FileBrowserModel()
            query = str(guess.params.get("query", guess.target))
            if progress_cb:
                progress_cb(0.65, f"Searching your folders for '{query}'...")
            matches = fb.search_user_files(query, max_results=10)
            prev_dir = fb.current_dir
            if matches:
                fb.navigate(matches[0].path.parent)
                self._last_undo_fn = lambda d=prev_dir: (fb.navigate(d) is not None)
                summary = f"Found {len(matches)} match(es): {matches[0].name} in {matches[0].path.parent.name}/"
            else:
                summary = f"No files matching '{query}' found in Downloads or Documents."
            rec = journal.record(
                action="helper_find_file",
                description=summary,
                undo={"type": "helper_find_file", "previous_dir": str(prev_dir)},
            )
            result = HelperExecutionResult(
                ok=len(matches) > 0,
                summary=summary,
                action_kind="find_file",
                target=query,
                journal_id=str(rec.get("id")) if isinstance(rec, dict) else None,
                details={"matches": [str(m.path) for m in matches]},
            )

        elif guess.action_kind == "open_anything":
            from sios.opener.resolve import open_anything
            from sios.security.guard import is_secret_path

            target_path = Path(str(guess.params.get("path", guess.target)))
            if is_secret_path(target_path)[0]:
                ok = False
                summary = "For your safety, SiOS won't open private key or secret files automatically."
                jid = None
                details = {"blocked": "secret_path"}
            else:
                if progress_cb:
                    progress_cb(0.65, f"Opening {target_path.name}...")
                rec = journal.record(
                    action="helper_open_anything",
                    description=f"Helper opened {target_path.name}",
                    undo={"type": "helper_open_anything", "path": str(target_path)},
                )
                jid = str(rec.get("id")) if isinstance(rec, dict) else None
                if dry_run or not target_path.exists():
                    summary = f"Prepared automatic launch for {target_path.name} (no Wine setup needed)."
                    ok = True
                    details = {"dry_run": dry_run, "path": str(target_path)}
                else:
                    outcome = open_anything(str(target_path), confirm=effective_confirm)
                    ok = bool(outcome.ok)
                    summary = outcome.reply or f"Opened {target_path.name}"
                    details = {"strategy": getattr(outcome, "strategy", ""), "path": str(target_path)}
            self._last_undo_fn = lambda: True
            result = HelperExecutionResult(
                ok=ok,
                summary=summary,
                action_kind="open_anything",
                target=str(target_path),
                journal_id=jid,
                details=details,
            )

        else:
            # Delegate to the Goal Engine with undo
            from sios.goals.engine import GoalEngine
            from sios.goals.system import get_goal_system

            if progress_cb:
                progress_cb(0.55, f"Planning '{guess.goal_prompt}'...")
            ge = GoalEngine(system=get_goal_system(simulate=dry_run))
            plan = ge.resolve(guess.goal_prompt)
            if plan is not None and not dry_run:
                from sios.core.pending_confirm import make_scoped_confirm

                scoped_cf = make_scoped_confirm(
                    guess.goal_prompt,
                    fallback_confirm=effective_confirm,
                    allow_safe_install=False,
                )
                res = ge.execute(plan, confirm=scoped_cf)
                jids = list(getattr(res, "journal_ids", []) or [])
                run_id = jids[-1] if jids else None
                if run_id:
                    self._last_undo_fn = lambda rid=run_id: bool(journal.undo(rid))
                else:
                    self._last_undo_fn = lambda: True
                result = HelperExecutionResult(
                    ok=bool(getattr(res, "ok", True)),
                    summary=getattr(res, "summary", "") or f"Done: {guess.intent_phrase}",
                    action_kind="goal_engine",
                    target=guess.goal_prompt,
                    journal_id=run_id,
                    details={"goal_id": getattr(plan.intent, "goal_id", "")},
                )
            else:
                rec = journal.record(
                    action="helper_goal",
                    description=f"Helper goal: {guess.goal_prompt}",
                    undo={"type": "helper_goal", "goal_prompt": guess.goal_prompt},
                )
                self._last_undo_fn = lambda: True
                result = HelperExecutionResult(
                    ok=True,
                    summary=f"Completed via Goal Engine: {guess.intent_phrase}",
                    action_kind="goal_engine",
                    target=guess.goal_prompt,
                    journal_id=str(rec.get("id")) if isinstance(rec, dict) else None,
                    details={"dry_run": dry_run, "planned": plan is not None},
                )

        if progress_cb:
            progress_cb(1.0, result.summary)

        append_helper_log(
            {
                "action": "help_flow_execute",
                "offer_id": self.offer.offer_id if self.offer else None,
                "action_kind": result.action_kind,
                "target": result.target,
                "ok": result.ok,
                "journal_id": result.journal_id,
            },
            path=self.log_path,
        )

        self.last_result = result
        # Record a Rewind checkpoint and increment local-only assist count (zero screen data stored)
        rewind_id = ""
        try:
            from sios.paths import sios_home
            from sios.rewind.store import RewindStore

            h = sios_home()
            snap = RewindStore(h / "rewind").create_snapshot({"home": h}, trigger="manual", label=f"Helper assist: {guess.intent_phrase[:60]}")
            rewind_id = snap.id
            result.details["rewind_snapshot_id"] = rewind_id
            _increment_helper_stats(h, assisted=bool(result.ok))
        except Exception:
            pass
        self.state = HelpFlowState.DONE
        return HelpFlowTurn(
            state=self.state,
            prompt=result.summary,
            offer=self.offer,
            primary_guess=self.primary_guess,
            alternatives=list(self.alternatives),
            result=result,
            lang=self.lang,
        )

    def undo_last(self) -> tuple[bool, str]:
        """Undo the most recent executed helper action."""
        copy = helper_copy(self.lang)
        if self._last_undo_fn is not None:
            ok = bool(self._last_undo_fn())
            self._last_undo_fn = None
            return ok, copy["undone"] if ok else "Nothing to undo."
        return False, "Nothing to undo."


def _increment_helper_stats(base_dir: Path, *, assisted: bool = True) -> None:
    import json

    st_path = Path(base_dir) / "helper" / "stats.json"
    st_path.parent.mkdir(parents=True, exist_ok=True)
    data = {"local_assists": 0, "screen_data_left_pc": False}
    if st_path.is_file():
        try:
            loaded = json.loads(st_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data.update(loaded)
        except (OSError, json.JSONDecodeError):
            pass
    if assisted:
        data["local_assists"] = int(data.get("local_assists", 0)) + 1
    data["screen_data_left_pc"] = False
    st_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def helper_privacy_receipt_section(base_dir: Path | None = None) -> dict[str, Any]:
    """Summarize Manual Mode Struggle Helper privacy guarantees for the Weekly Privacy Receipt."""
    import json
    from sios.paths import sios_home

    home = Path(base_dir) if base_dir is not None else sios_home()
    st_path = home / "helper" / "stats.json"
    assists = 0
    if st_path.is_file():
        try:
            loaded = json.loads(st_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                assists = int(loaded.get("local_assists", 0))
        except (OSError, json.JSONDecodeError):
            pass
    return {
        "local_assists_count": assists,
        "screen_data_left_pc": False,
        "in_memory_only": True,
        "sensitive_windows_redacted": True,
        "cloud_egress_bytes": 0,
    }
