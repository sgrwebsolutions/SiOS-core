"""Single Fail-Closed Permission Broker for SiOS Agent & Tools (ADR 0073).

Invariants:
- Fail-closed default: if confirm callback is None, missing, or raises, ANY
  privileged, confirm-level, or tainted action is DENIED (never defaults to True).
- Self-approval lock: the AI can NEVER modify confirmations/confirm_risky/safety
  settings via change_setting.
- Prompt-injection taint tracking: once an untrusted-data tool (read_file, browse,
  web_search, etc.) returns content in a turn, any subsequent write/shell/setting/
  goal/hive/network tool call must pass enforce_untrusted_action_gate AND obtain
  explicit user approval.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from sios.security.guard import detect_prompt_injection, enforce_untrusted_action_gate

ConfirmFn = Callable[[str], bool]

UNTRUSTED_SOURCE_TOOLS = frozenset(
    {
        "read_file",
        "browse",
        "web_search",
        "list_dir",
        "search_files",
        "file_info",
    }
)

TAINT_GATED_TOOLS = frozenset(
    {
        "run_command",
        "write_file",
        "delete_file",
        "move_file",
        "copy_file",
        "change_setting",
        "run_goal",
        "hive_control",
        "browse",
        "web_search",
        "open_anything",
        "improve_self",
        "rollback",
        "switch_mode",
    }
)

LOCKED_SETTINGS = frozenset(
    {
        "confirmations",
        "confirm_risky",
        "ask_before_risky_actions",
        "permission_prompts",
        "safety_gate",
        "auto_confirm",
    }
)


@dataclass
class PermissionDecision:
    allowed: bool
    reason: str = "ok"
    requires_confirm: bool = False


class PermissionBroker:
    """Central fail-closed permission and prompt-injection taint broker."""

    def __init__(self, confirm: ConfirmFn | None = None) -> None:
        self._confirm = confirm
        self.untrusted_seen: bool = False
        self.injection_detected: bool = False
        self.injection_reasons: list[str] = []

    def reset_turn(self) -> None:
        self.untrusted_seen = False
        self.injection_detected = False
        self.injection_reasons.clear()

    def request_approval(self, prompt: str) -> bool:
        """Fail-closed approval check: missing/None/raising callback ALWAYS denies."""
        if self._confirm is None:
            return False
        try:
            return bool(self._confirm(prompt))
        except Exception:  # Crash boundary: fail closed if user confirm callback raises
            return False

    def observe_tool_output(self, tool_name: str, output: str) -> tuple[bool, str]:
        """Mark turn tainted when untrusted-data tools return output and scan for prompt injection."""
        if tool_name in UNTRUSTED_SOURCE_TOOLS:
            self.untrusted_seen = True
            injected, why = detect_prompt_injection(output or "")
            if injected:
                self.injection_detected = True
                self.injection_reasons.append(why)
                return True, why
        return False, ""

    def authorize(
        self,
        tool_name: str,
        risk: str,
        args: dict[str, Any],
        description: str,
    ) -> PermissionDecision:
        """Authorize a tool call fail-closed against risk, locked settings, hive changes, and taint."""
        if risk == "deny":
            return PermissionDecision(False, f"I am not allowed to {description}.")

        # Hard-lock self-approval settings forever
        if tool_name == "change_setting":
            setting_name = str(args.get("name") or args.get("setting") or "").strip().lower().replace(" ", "_")
            if setting_name in LOCKED_SETTINGS:
                return PermissionDecision(
                    False,
                    "Blocked: confirmation and safety settings cannot be changed by the AI.",
                )

        needs_confirm = (risk == "confirm")

        # Hive sharing-level changes ALWAYS require explicit confirmation
        if tool_name == "hive_control":
            lvl = str(args.get("level") or "").strip().lower()
            act = str(args.get("action") or "").strip().lower()
            if lvl in ("full", "receive", "off") or act in ("full", "receive", "off"):
                needs_confirm = True

        # Prompt-injection / untrusted-content taint gate
        if self.untrusted_seen and tool_name in TAINT_GATED_TOOLS:
            proposed = f"{tool_name} {description} {args}"
            ok_gate, gate_msg = enforce_untrusted_action_gate(
                proposed_action=proposed,
                source_is_untrusted=True,
                user_explicitly_confirmed=False,
            )
            prompt = (
                f"Warning: untrusted content was read in this turn"
                f"{' (prompt-injection pattern detected)' if self.injection_detected else ''}. "
                f"May I {description}?"
            )
            if not self.request_approval(prompt):
                if not ok_gate:
                    return PermissionDecision(False, gate_msg, requires_confirm=True)
                return PermissionDecision(
                    False,
                    "Blocked: untrusted content cannot trigger privileged actions without explicit user confirmation.",
                    requires_confirm=True,
                )
            return PermissionDecision(True, "explicitly approved under taint gate", requires_confirm=True)

        if needs_confirm:
            if not self.request_approval(f"May I {description}?"):
                return PermissionDecision(False, "Okay, I will not do that.", requires_confirm=True)
            return PermissionDecision(True, "approved", requires_confirm=True)

        return PermissionDecision(True, "safe")
