"""SiOS Ask for an App, Get an App (ADR 0047 & ADR 0077)."""

from sios.apps.finder import AppDiscoveryResult, PROVEN_CATALOG, ProvenApp, detect_template, discover_apps
from sios.apps.forge import (
    APP_CSP_HEADER,
    AppForge,
    AppVerifyResult,
    ForgeResult,
    SafetyReport,
    SandboxCheckResult,
    analyze_app_safety,
    verify_in_bwrap,
)
from sios.apps.maker import AppMaker, AppPermissions, AppSpec, SandboxVerifyResult, propose_spec, verify_app_in_sandbox
from sios.apps.templates import ACCENT_COLORS, SUPPORTED_TEMPLATES, render_app_files, render_icon_svg

__all__ = [
    "ProvenApp",
    "AppDiscoveryResult",
    "PROVEN_CATALOG",
    "detect_template",
    "discover_apps",
    "AppPermissions",
    "AppSpec",
    "SandboxVerifyResult",
    "AppMaker",
    "propose_spec",
    "verify_app_in_sandbox",
    "SUPPORTED_TEMPLATES",
    "ACCENT_COLORS",
    "render_app_files",
    "render_icon_svg",
    "APP_CSP_HEADER",
    "AppForge",
    "AppVerifyResult",
    "ForgeResult",
    "SafetyReport",
    "SandboxCheckResult",
    "analyze_app_safety",
    "verify_in_bwrap",
]
