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

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from sios.paths import sios_home
from sios.security.guard import detect_prompt_injection, enforce_untrusted_action_gate

ConfirmFn = Callable[[str], bool]

UNTRUSTED_SOURCE_TOOLS = frozenset(
    {
        "read_file",
        "browse",
        "web_search",
        "list_dir",
        "find_files",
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
        "organize_folder",
        "make_folder",
        "remember",
        "change_setting",
        "run_goal",
        "hive_control",
        "browse",
        "web_search",
        "open_anything",
        "improve_self",
        "rollback",
        "set_mode",
    }
)

ALWAYS_CONFIRM_TOOLS = frozenset({"set_mode"})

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


def broker_decisions_path(base_dir: Path | None = None) -> Path:
    root = Path(base_dir) if base_dir is not None else sios_home()
    return root / "security" / "broker_decisions.jsonl"


def read_broker_decisions(base_dir: Path | None = None, limit: int = 40) -> list[dict[str, Any]]:
    """Read recent PermissionBroker decisions newest-first."""
    path = broker_decisions_path(base_dir)
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            continue
    out.reverse()
    return out[: max(limit, 1)]


class PermissionBroker:
    """Central fail-closed permission and prompt-injection taint broker."""

    def __init__(self, confirm: ConfirmFn | None = None, *, base_dir: Path | None = None) -> None:
        self._confirm = confirm
        self._base_dir = Path(base_dir) if base_dir is not None else None
        self.untrusted_seen: bool = False
        self.injection_detected: bool = False
        self.injection_reasons: list[str] = []

    def reset_turn(self) -> None:
        self.untrusted_seen = False
        self.injection_detected = False
        self.injection_reasons.clear()

    def _record_decision(
        self,
        tool_name: str,
        risk: str,
        description: str,
        decision: PermissionDecision,
    ) -> PermissionDecision:
        try:
            log_path = broker_decisions_path(self._base_dir)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            rec = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "tool": tool_name,
                "risk": risk,
                "allowed": decision.allowed,
                "requires_confirm": decision.requires_confirm,
                "reason": decision.reason,
                "description": (description or "")[:200],
                "tainted": self.untrusted_seen,
            }
            line = (json.dumps(rec, sort_keys=True) + "\n").encode("utf-8")
            fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)
        except OSError:
            pass
        return decision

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
            return self._record_decision(
                tool_name, risk, description, PermissionDecision(False, f"I am not allowed to {description}.")
            )

        # Hard-lock self-approval settings forever
        if tool_name == "change_setting":
            setting_name = str(args.get("name") or args.get("setting") or "").strip().lower().replace(" ", "_")
            if setting_name in LOCKED_SETTINGS:
                return self._record_decision(
                    tool_name,
                    risk,
                    description,
                    PermissionDecision(
                        False,
                        "Blocked: confirmation and safety settings cannot be changed by the AI.",
                    ),
                )

        needs_confirm = (risk == "confirm") or (tool_name in ALWAYS_CONFIRM_TOOLS)

        # File tools: allowlist of user home folders + hidden-folder confirmation
        if tool_name in ("read_file", "list_dir", "find_files", "move_file", "copy_file", "organize_folder", "write_file", "delete_file"):
            from sios.security.guard import check_user_file_access

            op = "move" if tool_name == "move_file" else ("copy" if tool_name == "copy_file" else "read")
            for key in ("path", "source", "src", "from", "destination", "dst", "to", "folder", "root"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    ok_f, req_c, why_f = check_user_file_access(val, operation=op, confirmed=False)
                    if not ok_f and not req_c:
                        return self._record_decision(
                            tool_name, risk, description, PermissionDecision(False, f"Refused: {why_f}.")
                        )
                    if req_c:
                        needs_confirm = True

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
                    return self._record_decision(
                        tool_name, risk, description, PermissionDecision(False, gate_msg, requires_confirm=True)
                    )
                return self._record_decision(
                    tool_name,
                    risk,
                    description,
                    PermissionDecision(
                        False,
                        "Blocked: untrusted content cannot trigger privileged actions without explicit user confirmation.",
                        requires_confirm=True,
                    ),
                )
            return self._record_decision(
                tool_name,
                risk,
                description,
                PermissionDecision(True, "explicitly approved under taint gate", requires_confirm=True),
            )

        if needs_confirm:
            if not self.request_approval(f"May I {description}?"):
                return self._record_decision(
                    tool_name,
                    risk,
                    description,
                    PermissionDecision(False, "Okay, I will not do that.", requires_confirm=True),
                )
            return self._record_decision(
                tool_name, risk, description, PermissionDecision(True, "approved", requires_confirm=True)
            )

        return self._record_decision(tool_name, risk, description, PermissionDecision(True, "safe"))
