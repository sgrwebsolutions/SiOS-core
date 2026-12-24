"""Local 'Need a hand?' struggle detector, intent/plan builder, and safe executor."""

from sios.helper.detector import (
    HelperDecision,
    HelperOffer,
    HelperSettings,
    StruggleDetector,
    StruggleEvent,
    SuppressionContext,
    load_helper_settings,
    save_helper_settings,
)
from sios.helper.planner import (
    HelperExecutionResult,
    HelperPlan,
    execute_plan,
    infer_plan,
)

from sios.helper.screen import (
    FocusedWindow,
    ScreenObserver,
    ScreenOffer,
    infer_screen_assistance,
)

__all__ = [
    "FocusedWindow",
    "ScreenObserver",
    "ScreenOffer",
    "infer_screen_assistance",
    "HelperDecision",
    "HelperExecutionResult",
    "HelperOffer",
    "HelperPlan",
    "HelperSettings",
    "StruggleDetector",
    "StruggleEvent",
    "SuppressionContext",
    "execute_plan",
    "infer_plan",
    "load_helper_settings",
    "save_helper_settings",
]
