"""SiOS Goal Engine (Stage 6, ADR 0020).

Any user sentence becomes a goal with a concrete end state, resolved
recursively via capability probes and declarative, undo-backed provider
recipes.
"""

from sios.goals.engine import GoalEngine, run_goal_sentence
from sios.goals.intents import parse_goal_intent
from sios.goals.schema import (
    CapabilityRecipe,
    GoalExecutionResult,
    GoalIntent,
    GoalPlan,
    PlanStep,
    PreferenceQuestion,
    ProbeResult,
    validate_goal_recipe,
)
from sios.goals.system import (
    RealGoalSystem,
    SimulatedGoalSystem,
    get_goal_system,
    make_profile,
)

__all__ = [
    "CapabilityRecipe",
    "GoalEngine",
    "GoalExecutionResult",
    "GoalIntent",
    "GoalPlan",
    "PlanStep",
    "PreferenceQuestion",
    "ProbeResult",
    "RealGoalSystem",
    "SimulatedGoalSystem",
    "get_goal_system",
    "make_profile",
    "parse_goal_intent",
    "run_goal_sentence",
    "validate_goal_recipe",
]
