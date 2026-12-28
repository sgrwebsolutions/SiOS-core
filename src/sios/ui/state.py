"""Pure-Python state machine, theme tokens, and comfort-motion policy for Breath evolved."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from sios.helper.detector import HelperOffer
from sios.helper.planner import HelperPlan, infer_plan


class UIScreen(str, Enum):
    HOME = "home"
    LISTENING = "listening"
    WORKING = "working"
    READY = "ready"
    MANUAL = "manual"
    FIRST_BOOT = "first_boot"


class HelperUIState(str, Enum):
    HIDDEN = "hidden"
    PILL = "pill"
    PLAN = "plan"
    ALTERNATIVES = "alternatives"
    RUNNING = "running"


class ComfortMotion(str, Enum):
    FULL = "full"        # 15 fps smooth breathing
    REDUCED = "reduced"  # 10 fps gentle updates
    MINIMAL = "minimal"  # Static redraw on state change (0% idle CPU)


@dataclass(frozen=True)
class ThemeTokens:
    """Color and material tokens — light daylight now, structured for dark/evening later."""

    name: str
    bg_start: str
    bg_mid: str
    bg_end: str
    glass_bg: str
    glass_border: str
    text_primary: str
    text_secondary: str
    accent_coral: str
    accent_rose: str
    accent_periwinkle: str
    primary_btn_start: str
    primary_btn_end: str
    primary_btn_text: str


THEMES: dict[str, ThemeTokens] = {
    "light": ThemeTokens(
        name="light",
        bg_start="#f7ede7",
        bg_mid="#f1eef2",
        bg_end="#e8eaf3",
        glass_bg="rgba(255, 255, 255, 0.72)",
        glass_border="rgba(255, 255, 255, 0.92)",
        text_primary="#2b2d38",
        text_secondary="#5f6375",
        accent_coral="#ff9e85",
        accent_rose="#e8a0c5",
        accent_periwinkle="#95aef9",
        primary_btn_start="#ec7b62",
        primary_btn_end="#6b7ff0",
        primary_btn_text="#ffffff",
    ),
    # Structured for a future dark/evening variant (not active by default in Stage 5)
    "evening": ThemeTokens(
        name="evening",
        bg_start="#161824",
        bg_mid="#1b1e2e",
        bg_end="#211f32",
        glass_bg="rgba(34, 38, 58, 0.72)",
        glass_border="rgba(255, 255, 255, 0.16)",
        text_primary="#f2f3f8",
        text_secondary="#b3b7cc",
        accent_coral="#ff9478",
        accent_rose="#d98bb8",
        accent_periwinkle="#829df8",
        primary_btn_start="#eb745a",
        primary_btn_end="#6177f0",
        primary_btn_text="#ffffff",
    ),
}


def motion_for_comfort(comfort_mode: str = "balanced", ram_gb: float = 8.0) -> ComfortMotion:
    mode = (comfort_mode or "balanced").lower()
    if mode == "quiet" or ram_gb < 3.0:
        return ComfortMotion.MINIMAL
    if ram_gb < 6.0:
        return ComfortMotion.REDUCED
    if mode == "turbo":
        return ComfortMotion.FULL
    return ComfortMotion.FULL


def fps_for_motion(motion: ComfortMotion) -> int:
    if motion == ComfortMotion.FULL:
        return 15
    if motion == ComfortMotion.REDUCED:
        return 10
    return 0


def transition_duration_ms(motion: ComfortMotion) -> int:
    if motion == ComfortMotion.FULL:
        return 220
    if motion == ComfortMotion.REDUCED:
        return 100
    return 0


MANUAL_TRIGGERS = (
    "i wanna use the pc manually",
    "i want to use the pc manually",
    "use the pc manually",
    "switch to manual mode",
    "switch to manual",
    "enter manual mode",
    "go to manual mode",
    "open manual mode",
    "manual mode",
    "open desktop",
    "mode manuel",
    "utiliser le pc manuellement",
    "ручной режим",
    "использовать пк вручную",
)

CHAT_RETURN_TRIGGERS = (
    "back to chat",
    "return to sios",
    "chat mode",
    "retour au chat",
    "вернуться в чат",
)


@dataclass
class UIController:
    """Display-independent state machine for the Breath evolved shell."""

    screen: UIScreen = UIScreen.HOME
    theme_name: str = "light"
    motion: ComfortMotion = ComfortMotion.FULL
    prompt_placeholder: str = "What do you want to do today?"
    status_text: str = ""
    progress: float = 0.0
    ready_title: str = "Everything is ready. You wanna play now?"
    ready_primary_label: str = "Play now"
    ready_secondary_label: str = "Later"
    reply_text: str = ""
    voice_listening_state: str = "idle_ptt"
    voice_indicator_text: str = "Push-to-talk ready"
    voice_mic_available: bool = True
    voice_wake_enabled: bool = False
    active_folder: str | None = None
    settings_open: bool = False
    helper_state: HelperUIState = HelperUIState.HIDDEN
    helper_offer: HelperOffer | None = None
    helper_plan: HelperPlan | None = None
    first_boot_flow: Any = None
    goal_question: Any = None
    goal_plan: Any = None
    goal_result: Any = None
    goal_prompt: str = ""
    helper_game_running: bool = False
    helper_call_active: bool = False
    history: list[dict[str, str]] = field(default_factory=list)

    @property
    def theme(self) -> ThemeTokens:
        return THEMES.get(self.theme_name, THEMES["light"])

    def set_theme(self, name: str) -> None:
        if name in THEMES:
            self.theme_name = name

    def go_home(self) -> None:
        self.screen = UIScreen.HOME
        self.active_folder = None
        self.status_text = ""
        self.progress = 0.0

    def set_voice_indicator(self, state_name: str, label: str, *, mic_available: bool | None = None, wake_enabled: bool | None = None) -> None:
        self.voice_listening_state = state_name
        self.voice_indicator_text = label
        if mic_available is not None:
            self.voice_mic_available = bool(mic_available)
        if wake_enabled is not None:
            self.voice_wake_enabled = bool(wake_enabled)

    def start_listening(self) -> None:
        self.screen = UIScreen.LISTENING
        self.status_text = "Listening..."

    def stop_listening(self) -> None:
        if self.screen == UIScreen.LISTENING:
            self.screen = UIScreen.HOME
            self.status_text = ""

    def start_working(self, label: str, progress: float = 0.08) -> None:
        self.screen = UIScreen.WORKING
        self.status_text = label
        self.progress = max(0.0, min(1.0, float(progress)))

    def update_progress(self, progress: float, label: str | None = None) -> None:
        self.progress = max(0.0, min(1.0, float(progress)))
        if label is not None:
            self.status_text = label

    def finish_ready(
        self,
        title: str = "Everything is ready. You wanna play now?",
        primary: str = "Play now",
        secondary: str = "Later",
    ) -> None:
        self.screen = UIScreen.READY
        self.progress = 1.0
        self.ready_title = title
        self.ready_primary_label = primary
        self.ready_secondary_label = secondary

    def enter_manual(self, folder: str | None = None) -> None:
        self.screen = UIScreen.MANUAL
        self.active_folder = folder

    def submit_prompt(self, text: str) -> str:
        """Route user text from the main bar; returns intent tag ('manual' | 'chat')."""
        cleaned = (text or "").strip()
        if not cleaned:
            return "empty"
        self.history.append({"role": "user", "text": cleaned})
        from sios.ui.native_chat import detect_mode_switch_intent

        if detect_mode_switch_intent(cleaned) == "manual":
            self.enter_manual()
            return "manual"
        self.start_working(f"Working on: {cleaned}", progress=0.15)
        return "chat"

    def show_helper_offer(self, offer: HelperOffer) -> None:
        self.helper_offer = offer
        self.helper_plan = None
        self.helper_state = HelperUIState.PILL

    def accept_helper_pill(self) -> HelperPlan | None:
        if not self.helper_offer:
            return None
        self.helper_plan = infer_plan(self.helper_offer)
        self.helper_state = HelperUIState.PLAN
        return self.helper_plan

    def dismiss_helper(self) -> None:
        self.helper_state = HelperUIState.HIDDEN
        self.helper_offer = None
        self.helper_plan = None

    def show_goal_question(self, question: Any, prompt: str = "") -> None:
        self.screen = UIScreen.HOME
        self.goal_question = question
        self.goal_plan = None
        if prompt:
            self.goal_prompt = prompt

    def show_goal_plan(self, plan: Any, prompt: str = "") -> None:
        self.screen = UIScreen.HOME
        self.goal_question = None
        self.goal_plan = plan
        if prompt:
            self.goal_prompt = prompt

    def answer_goal_question_by_voice(self, spoken_text: str) -> tuple[str, str] | None:
        """Match a spoken STT transcript against the active preference question's options."""
        if self.goal_question is None:
            return None
        from sios.goals.preferences import match_preference_option

        matched = match_preference_option(spoken_text, list(self.goal_question.options))
        if matched is None:
            return None
        return self.goal_question.key, matched

    def clear_goal_overlays(self) -> None:
        self.goal_question = None
        self.goal_plan = None

    def finish_goal_ready(self, result: Any) -> None:
        self.clear_goal_overlays()
        self.goal_result = result
        self.finish_ready(
            title=getattr(result, "ready_title", "Everything is ready."),
            primary=getattr(result, "ready_primary_label", "Open now"),
            secondary=getattr(result, "ready_secondary_label", "Later"),
        )

    def defer_current_goal(self) -> dict[str, Any] | None:
        """Remember the ready goal when the user clicks 'Later'."""
        res = self.goal_result
        entry = None
        if res is not None:
            from sios.goals.preferences import remember_deferred_goal

            entry = remember_deferred_goal(
                goal_id=getattr(res, "goal_id", "goal"),
                target=getattr(res, "target", ""),
                launch_uri=getattr(res, "launch_uri", None),
                ready_title=getattr(res, "ready_title", ""),
            )
        self.goal_result = None
        self.go_home()
        return entry

    def mark_goal_active(self, goal_id: str) -> None:
        if goal_id == "play_game":
            self.helper_game_running = True
        elif goal_id == "video_call":
            self.helper_call_active = True

    def snapshot(self) -> dict[str, Any]:
        return {
            "screen": self.screen.value,
            "theme": self.theme_name,
            "motion": self.motion.value,
            "status_text": self.status_text,
            "progress": self.progress,
            "ready_title": self.ready_title,
            "active_folder": self.active_folder,
            "helper_state": self.helper_state.value,
            "has_goal_question": self.goal_question is not None,
            "has_goal_plan": self.goal_plan is not None,
            "helper_game_running": self.helper_game_running,
            "helper_call_active": self.helper_call_active,
        }

    def start_first_boot(self, flow: Any) -> None:
        self.first_boot_flow = flow
        self.screen = UIScreen.FIRST_BOOT

    def finish_first_boot(self) -> None:
        self.first_boot_flow = None
        self.screen = UIScreen.HOME
