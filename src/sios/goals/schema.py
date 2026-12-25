"""Core data structures and Ants-shareable declarative recipe schema for the Goal Engine."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

ALLOWED_ACTIONS = (
    "apt_install",
    "apt_multiarch",
    "apt_repo_component",
    "audio_load_firmware",
    "audio_start_service",
    "audio_select_sink",
    "audio_unmute",
    "bluetooth_connect",
    "steam_enable_proton",
    "steam_install_game",
    "gamemode_enable",
    "cups_enable",
    "cups_discover_printer",
    "cups_print",
    "check_media_device",
    "launch_uri",
    "launch_app",
    "open_anything",
    "hardware_advisory",
    "flatpak_install",
    "service_enable",
    "set_setting",
    "allowlisted_cmd",
    "account_signin",
    "script_recipe",
    "generic_tool_run",
    "heroic_install_game",
    "lutris_install_game",
    "noop",
)

COMPOSER_ALLOWED_ACTIONS = (
    "apt_install",
    "flatpak_install",
    "service_enable",
    "set_setting",
    "launch_uri",
    "launch_app",
    "allowlisted_cmd",
)

COMPOSER_ALLOWED_COMMANDS = (
    "wpctl",
    "pactl",
    "lpstat",
    "bluetoothctl",
    "xdg-open",
    "systemctl",
)

ALLOWED_RISK_LEVELS = ("safe", "confirm")

RECIPE_FIELDS = {
    "id",
    "capability",
    "title",
    "working_text",
    "requires",
    "action",
    "params",
    "applies_when",
    "risk_level",
    "confirmation_reason",
    "undo_strategy",
    "verified_tier",
    "version",
    "requires_reboot",
    "download_size_gb",
    "tier",
    "allow_network",
    "sandbox_verified",
    "sandbox_backend",
    "script_sha256",
    "script_summary",
}

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,64}$")
_PKG_RE = re.compile(r"^[a-z0-9][a-z0-9.+_-]{0,80}$")


@dataclass
class GoalIntent:
    goal_id: str
    raw_text: str
    target: str = ""
    language: str = "en"
    params: dict[str, Any] = field(default_factory=dict)
    end_state: str = ""
    required_capabilities: list[str] = field(default_factory=list)
    ready_title: str = "Everything is ready."
    ready_primary_label: str = "Open now"
    ready_secondary_label: str = "Later"
    suppress_helper_while_active: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PreferenceQuestion:
    key: str
    question: str
    options: list[str]
    default: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ProbeResult:
    capability: str
    satisfied: bool
    detail: str = ""
    facts: dict[str, Any] = field(default_factory=dict)
    blocker: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PlanStep:
    id: str
    capability: str
    recipe_id: str
    title: str
    working_text: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    requires_confirmation: bool = False
    confirmation_reason: str = ""
    undoable: bool = True
    estimated_seconds: float = 4.0
    requires_reboot: bool = False
    download_size_gb: float = 0.0
    fallback_recipes: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GoalPlan:
    intent: GoalIntent
    steps: list[PlanStep] = field(default_factory=list)
    pending_question: PreferenceQuestion | None = None
    warnings: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    advisories: dict[str, Any] = field(default_factory=dict)
    already_satisfied: bool = False
    download_heads_up: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GoalExecutionResult:
    ok: bool
    goal_id: str
    target: str
    end_state_reached: bool
    summary: str
    steps_executed: list[dict[str, Any]] = field(default_factory=list)
    journal_ids: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    launch_uri: str | None = None
    launch_options: str | None = None
    ready_title: str = "Everything is ready."
    ready_primary_label: str = "Open now"
    ready_secondary_label: str = "Later"
    suppress_helper: bool = False
    goal_run_id: str = ""
    awaiting_reboot: bool = False
    awaiting_signin: bool = False
    cancelled: bool = False
    alternatives: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CapabilityRecipe:
    """Declarative, data-only capability provider recipe (shareable via Ants)."""

    id: str
    capability: str
    title: str
    working_text: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    requires: list[str] = field(default_factory=list)
    applies_when: dict[str, Any] = field(default_factory=dict)
    risk_level: str = "safe"
    confirmation_reason: str = ""
    undo_strategy: str = "journal"
    verified_tier: str = "any"
    version: int = 1
    requires_reboot: bool = False
    download_size_gb: float = 0.0
    tier: str = "A"
    allow_network: bool = False
    sandbox_verified: bool = False
    sandbox_backend: str = ""
    script_sha256: str = ""
    script_summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CapabilityRecipe":
        ok, err = validate_goal_recipe(data)
        if not ok:
            raise ValueError(f"Invalid capability recipe: {err}")
        return cls(
            id=str(data["id"]),
            capability=str(data["capability"]),
            title=str(data["title"]),
            working_text=str(data.get("working_text") or data["title"]),
            action=str(data["action"]),
            params=dict(data.get("params") or {}),
            requires=list(data.get("requires") or []),
            applies_when=dict(data.get("applies_when") or {}),
            risk_level=str(data.get("risk_level") or "safe"),
            confirmation_reason=str(data.get("confirmation_reason") or ""),
            undo_strategy=str(data.get("undo_strategy") or "journal"),
            verified_tier=str(data.get("verified_tier") or "any"),
            version=int(data.get("version") or 1),
            requires_reboot=bool(data.get("requires_reboot", False)),
            download_size_gb=float(data.get("download_size_gb") or 0.0),
            tier=str(data.get("tier") or "A"),
            allow_network=bool(data.get("allow_network", False)),
            sandbox_verified=bool(data.get("sandbox_verified", False)),
            sandbox_backend=str(data.get("sandbox_backend") or ""),
            script_sha256=str(data.get("script_sha256") or ""),
            script_summary=str(data.get("script_summary") or ""),
        )


def validate_goal_recipe(body: Any) -> tuple[bool, str]:
    """Validate a declarative capability recipe (data-only, no executable code)."""
    if not isinstance(body, dict):
        return False, "recipe is not a dict"
    extra = set(body) - RECIPE_FIELDS
    if extra:
        return False, f"unknown fields: {sorted(extra)}"
    for req in ("id", "capability", "title", "action"):
        if not isinstance(body.get(req), str) or not body[req].strip():
            return False, f"missing or invalid '{req}'"
    if not _ID_RE.match(body["id"]):
        return False, f"invalid recipe id: {body['id']!r}"
    if not _ID_RE.match(body["capability"]):
        return False, f"invalid capability id: {body['capability']!r}"
    if body["action"] not in ALLOWED_ACTIONS:
        return False, f"action not in allowlist: {body['action']!r}"
    risk = body.get("risk_level", "safe")
    if risk not in ALLOWED_RISK_LEVELS:
        return False, f"invalid risk_level: {risk!r}"
    params = body.get("params", {})
    if not isinstance(params, dict):
        return False, "params must be a dict"
    # Validate package names if present (prevent shell metacharacters)
    pkgs = params.get("packages")
    if pkgs is not None:
        if not isinstance(pkgs, list) or not all(isinstance(p, str) and _PKG_RE.match(p) for p in pkgs):
            return False, "invalid package list in params"
    pkg = params.get("package")
    if pkg is not None:
        if not isinstance(pkg, str) or not _PKG_RE.match(pkg):
            return False, "invalid package name in params"
    # Disallow shell metacharacters in string params except URIs (and Tier B scripts which use check_script_safety)
    is_script = body["action"] == "script_recipe"
    if is_script:
        if not isinstance(params.get("script"), str) or not params["script"].strip():
            return False, "script_recipe requires non-empty string params.script"
        lang = str(params.get("language") or "bash").lower()
        if lang not in ("bash", "sh", "python", "python3"):
            return False, f"unsupported script language: {lang!r}"
        if risk != "confirm":
            return False, "script_recipe must have risk_level='confirm'"
    for k, v in params.items():
        if is_script and k in ("script", "summary", "language"):
            continue
        if isinstance(v, str) and k not in ("uri", "url", "title", "message", "launch_options"):
            if any(ch in v for ch in (";", "|", "&", "`", "$(", "\n")):
                return False, f"disallowed character in param '{k}'"
    if body["action"] == "allowlisted_cmd":
        cmd = params.get("cmd")
        if not isinstance(cmd, list) or not cmd or str(cmd[0]) not in COMPOSER_ALLOWED_COMMANDS:
            return False, f"allowlisted_cmd must start with one of {COMPOSER_ALLOWED_COMMANDS}"
    reqs = body.get("requires", [])
    if not isinstance(reqs, list) or not all(isinstance(r, str) and _ID_RE.match(r) for r in reqs):
        return False, "requires must be a list of capability ids"
    return True, ""
