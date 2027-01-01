"""Universal App & Format Compatibility Resolver (ADR 0101).

Given any file path, extension, or plain-English app/game name, inspects
real local runtimes (via shutil.which) and the machine's hardware tier
(Weak / Mid / Strong) to return a plain-English CompatAdvice dry-run plan.

Security invariants:
- Strictly advisory / dry-run only: NEVER executes commands or installs packages.
- Game stores (Steam, Lutris, Heroic) are NEVER pre-installed or silently installed.
- Any file path is validated through sios.security.guard (Audit 4 user-folder
  allowlist + secret-path & hidden-folder blocking).
- Zero direct sudo, zero shell invocation.
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios.core.hardware_tuner import detect_hardware_tier
# sios.security.guard loads on the first guard check instead of at import (ADR 0202).
def is_secret_path(path):
    from sios.security.guard import is_secret_path as _guard_is_secret_path

    return _guard_is_secret_path(path)


def check_user_file_access(*args, **kwargs):
    from sios.security.guard import check_user_file_access as _guard_check_user_file_access

    return _guard_check_user_file_access(*args, **kwargs)

RUNTIME_BINS: tuple[str, ...] = (
    "wine",
    "steam",
    "flatpak",
    "vlc",
    "mpv",
    "gimp",
    "libreoffice",
    "blender",
    "code",
    "fusermount",
    "fusermount3",
    "7z",
    "unzip",
    "dpkg",
    "python3",
    "firefox",
    "chromium",
    "evince",
    "okular",
    "discord",
    "spotify",
    "lutris",
)

_SHELL_INJECTION_RE = re.compile(r"(?:[;|\x60]|&&|\|\||\$\(|>\s*/|<\s*/|\n|\r)")

_MEDIA_VIDEO_EXTS = frozenset({".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v"})
_MEDIA_AUDIO_EXTS = frozenset({".mp3", ".flac", ".wav", ".ogg", ".m4a", ".opus"})
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"})
_OFFICE_EXTS = frozenset({".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt", ".odt", ".ods", ".odp", ".csv"})
_ARCHIVE_EXTS = frozenset({".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar"})


@dataclass
class CompatAdvice:
    target: str
    kind: str
    strategy: str
    plain_summary: str
    missing_runtimes: list[str] = field(default_factory=list)
    detected_runtimes: dict[str, bool] = field(default_factory=dict)
    hardware_tier: str = "Mid"
    hardware_fit: str = "ok"
    hardware_note: str = ""
    dry_run_steps: list[str] = field(default_factory=list)
    alternatives: list[str] = field(default_factory=list)
    requires_confirmation: bool = False
    blocked: bool = False
    block_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def detect_local_runtimes(
    override: dict[str, bool] | None = None,
) -> dict[str, bool]:
    """Probe real local executables via shutil.which (no fake claims)."""
    if override is not None:
        base = {name: False for name in RUNTIME_BINS}
        for key, val in override.items():
            base[str(key)] = bool(val)
        base["fuse"] = bool(base.get("fuse") or base.get("fusermount") or base.get("fusermount3"))
        return base

    found: dict[str, bool] = {name: bool(shutil.which(name)) for name in RUNTIME_BINS}
    found["fuse"] = bool(found.get("fusermount") or found.get("fusermount3"))
    return found


def _looks_like_path(raw: str) -> bool:
    s = raw.strip()
    if not s:
        return False
    if s.startswith(("/", "~", "./", "../")):
        return True
    if "/" in s or "\\" in s:
        return True
    return False


def _extract_extension(raw: str) -> str:
    s = raw.strip()
    if s.startswith(".") and " " not in s and len(s) <= 16:
        return s.lower()
    name = os.path.basename(s.rstrip("/\\"))
    if "." in name and not name.startswith("."):
        ext = os.path.splitext(name)[1].lower()
        if 1 < len(ext) <= 12 and ext[1:].isalnum():
            return ext
    return ""


def _validate_file_target(
    raw: str,
    *,
    home_dir: Path | None = None,
) -> tuple[bool, str]:
    """Validate a path target against Audit 4 secret-path and user-folder rules."""
    secret, why = is_secret_path(raw)
    if secret:
        return False, f"Blocked for your safety: this path points to protected secret or system data ({why})."

    allowed, needs_confirm, reason = check_user_file_access(
        raw,
        operation="read",
        home_dir=home_dir,
        confirmed=False,
    )
    if not allowed:
        if needs_confirm:
            return (
                False,
                "Blocked by default: SiOS only opens files inside your normal folders "
                "(Documents, Downloads, Pictures, Music, Videos, Desktop) and protects hidden or system folders.",
            )
        return False, f"Blocked for your safety: {reason}"
    return True, "ok"


def _blocked_advice(
    target: str,
    reason: str,
    *,
    hw: dict[str, Any],
    runtimes: dict[str, bool],
) -> CompatAdvice:
    return CompatAdvice(
        target=target,
        kind="blocked",
        strategy="blocked",
        plain_summary=reason,
        missing_runtimes=[],
        detected_runtimes=runtimes,
        hardware_tier=hw["tier"],
        hardware_fit="ok",
        hardware_note="No files were touched and nothing was run.",
        dry_run_steps=[],
        alternatives=[],
        requires_confirmation=True,
        blocked=True,
        block_reason=reason,
    )


def _advice_for_installer_ext(
    target: str,
    ext: str,
    display: str,
    *,
    hw: dict[str, Any],
    runtimes: dict[str, bool],
) -> CompatAdvice | None:
    tier = hw["tier"]
    tier_key = hw["tier_key"]
    cores = hw["cores"]
    ram_gb = hw["ram_gb"]

    if ext in (".exe", ".msi"):
        has_wine = bool(runtimes.get("wine"))
        missing = [] if has_wine else ["wine"]
        fit = "ok" if tier_key != "weak" else "heavy_for_this_pc"
        if has_wine:
            summary = (
                f"I can run {display} using Wine, which is already installed on this PC. "
                "Confirm once when you are ready to launch it."
            )
            steps = [
                f"Verify {display} is in a safe user folder.",
                f"Launch {display} inside an isolated Wine compatibility prefix after your confirmation.",
            ]
        else:
            summary = (
                f"I can run {display} using Wine. "
                "Wine isn't installed yet — want me to set it up once?"
            )
            steps = [
                "Ask for your confirmation before installing Wine (nothing is installed automatically).",
                f"Create a clean Wine prefix and launch {display} once setup finishes.",
            ]
        hw_note = (
            f"Your PC is in Weak mode ({cores} core(s), {ram_gb:g} GB RAM), so heavy Windows apps may feel slow under Wine."
            if tier_key == "weak"
            else f"Your PC ({tier} mode) has enough headroom to run Windows installers through Wine."
        )
        return CompatAdvice(
            target=target,
            kind="file",
            strategy="wine",
            plain_summary=summary,
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit=fit,
            hardware_note=hw_note,
            dry_run_steps=steps,
            alternatives=["Check if a native Linux or web version of this app is available."],
            requires_confirmation=True,
        )

    if ext == ".dmg":
        has_7z = bool(runtimes.get("7z"))
        missing = [] if has_7z else ["7z"]
        steps = (
            [f"Extract files from {display} into a new folder inside Downloads after confirmation."]
            if has_7z
            else [
                "Install 7z after your confirmation if you want to inspect files inside the image.",
                "Or switch to the native Linux or browser version of the app.",
            ]
        )
        return CompatAdvice(
            target=target,
            kind="file",
            strategy="web_or_extract",
            plain_summary=(
                f"{display} is a macOS disk image, so it cannot run directly on Linux. "
                "I can extract any files inside it or help you find the native Linux or web version."
            ),
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="ok",
            hardware_note="Extracting files works cleanly on any hardware tier.",
            dry_run_steps=steps,
            alternatives=["Use the native Linux AppImage/Flatpak or the official web app."],
            requires_confirmation=True,
        )

    if ext == ".appimage":
        has_fuse = bool(runtimes.get("fuse"))
        missing = [] if has_fuse else ["fuse"]
        return CompatAdvice(
            target=target,
            kind="file",
            strategy="appimage",
            plain_summary=(
                f"{display} is a portable Linux AppImage and can run directly without a full install."
                if has_fuse
                else f"{display} is a portable Linux AppImage. FUSE support isn't detected yet — want me to set it up or extract-and-run it?"
            ),
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="great" if tier_key != "weak" else "ok",
            hardware_note="AppImages run natively without extra translation overhead.",
            dry_run_steps=[
                f"Mark {display} runnable only after your confirmation.",
                f"Launch {display} directly as a portable app." if has_fuse else f"Enable FUSE or extract {display} to run it safely.",
            ],
            alternatives=[],
            requires_confirmation=True,
        )

    if ext == ".deb":
        return CompatAdvice(
            target=target,
            kind="file",
            strategy="deb_package",
            plain_summary=(
                f"{display} is a native Debian/SiOS package. "
                "I can inspect it and install it through the safe SiOS helper once you confirm."
            ),
            missing_runtimes=[],
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="great",
            hardware_note="Native packages run at full speed on this PC.",
            dry_run_steps=[
                f"Inspect package metadata for {display} without changing the system.",
                "Ask for your confirmation before installing via the authenticated SiOS helper.",
            ],
            alternatives=[],
            requires_confirmation=True,
        )

    if ext in (".flatpak", ".flatpakref"):
        has_fp = bool(runtimes.get("flatpak"))
        missing = [] if has_fp else ["flatpak"]
        return CompatAdvice(
            target=target,
            kind="file",
            strategy="flatpak",
            plain_summary=(
                f"{display} is a sandboxed Flatpak app and Flatpak is ready on this PC."
                if has_fp
                else f"{display} is a Flatpak app. Flatpak isn't installed yet — want me to set it up once?"
            ),
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="great" if tier_key != "weak" else "ok",
            hardware_note="Flatpak apps run sandboxed from your core system.",
            dry_run_steps=[
                "Confirm Flatpak setup if needed." if not has_fp else "Verify Flatpak runtime is ready.",
                f"Install {display} only after your confirmation.",
            ],
            alternatives=[],
            requires_confirmation=True,
        )

    if ext in (".sh", ".py"):
        is_py = ext == ".py"
        has_py = bool(runtimes.get("python3"))
        missing = [] if (not is_py or has_py) else ["python3"]
        kind_label = "Python script" if is_py else "shell script"
        return CompatAdvice(
            target=target,
            kind="file",
            strategy="script",
            plain_summary=(
                f"{display} is a {kind_label}. Because scripts can change files on your PC, "
                "I will preview what it does and ask for your confirmation before running it."
            ),
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="great",
            hardware_note="Scripts run with almost no hardware overhead.",
            dry_run_steps=[
                f"Inspect {display} in read-only mode first.",
                "Ask for your explicit confirmation before running it.",
            ],
            alternatives=[],
            requires_confirmation=True,
        )

    return None


def _advice_for_media_or_doc_ext(
    target: str,
    ext: str,
    display: str,
    *,
    hw: dict[str, Any],
    runtimes: dict[str, bool],
) -> CompatAdvice | None:
    tier = hw["tier"]
    tier_key = hw["tier_key"]

    if ext in _ARCHIVE_EXTS:
        need = "unzip" if ext == ".zip" else "7z"
        has_tool = bool(runtimes.get(need) or runtimes.get("7z") or runtimes.get("unzip"))
        missing = [] if has_tool else [need]
        return CompatAdvice(
            target=target,
            kind="file",
            strategy="web_or_extract",
            plain_summary=(
                f"{display} is a compressed archive. I can unpack it cleanly into a new folder for you."
                if has_tool
                else f"{display} is a compressed archive. I need {need} to unpack it — want me to install it once?"
            ),
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="great",
            hardware_note="Unpacking archives works smoothly on every PC.",
            dry_run_steps=[
                f"Create a clean folder next to {display}.",
                "Extract files safely without overwriting existing documents.",
            ],
            alternatives=[],
            requires_confirmation=False,
        )

    if ext == ".pdf":
        has_viewer = bool(runtimes.get("evince") or runtimes.get("okular") or runtimes.get("firefox") or runtimes.get("chromium"))
        missing = [] if has_viewer else ["evince"]
        return CompatAdvice(
            target=target,
            kind="file",
            strategy="native",
            plain_summary=(
                f"{display} is a PDF document and can open right away."
                if has_viewer
                else f"{display} is a PDF document. No PDF viewer is installed yet — want me to install a lightweight reader?"
            ),
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="great",
            hardware_note="PDF documents open quickly even on Weak hardware.",
            dry_run_steps=[f"Open {display} in your PDF reader."],
            alternatives=[],
            requires_confirmation=False,
        )

    if ext in _MEDIA_VIDEO_EXTS or ext in _MEDIA_AUDIO_EXTS:
        has_player = bool(runtimes.get("vlc") or runtimes.get("mpv"))
        missing = [] if has_player else ["mpv" if tier_key == "weak" else "vlc"]
        player_label = "MPV (extra light)" if tier_key == "weak" else "VLC"
        return CompatAdvice(
            target=target,
            kind="file",
            strategy="native",
            plain_summary=(
                f"{display} is a media file and can play right away on this PC."
                if has_player
                else f"{display} is a media file. Want me to install {player_label} to play it?"
            ),
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="great",
            hardware_note="Media playback is smooth across all hardware tiers.",
            dry_run_steps=[f"Play {display} using your media player."],
            alternatives=["MPV (lightweight)", "VLC Media Player"],
            requires_confirmation=not has_player,
        )

    if ext in _IMAGE_EXTS:
        return CompatAdvice(
            target=target,
            kind="file",
            strategy="native",
            plain_summary=f"{display} is an image file and opens natively on this PC with zero extra setup.",
            missing_runtimes=[],
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="great",
            hardware_note="Viewing images uses minimal memory.",
            dry_run_steps=[f"Open {display} in the image viewer."],
            alternatives=[],
            requires_confirmation=False,
        )

    if ext in _OFFICE_EXTS:
        has_lo = bool(runtimes.get("libreoffice"))
        missing = [] if has_lo else ["libreoffice"]
        return CompatAdvice(
            target=target,
            kind="file",
            strategy="native",
            plain_summary=(
                f"{display} is an office document and opens natively in LibreOffice."
                if has_lo
                else f"{display} is an office document. LibreOffice isn't installed yet — want me to set it up once?"
            ),
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="great" if tier_key != "weak" else "ok",
            hardware_note="Office documents run comfortably on this PC.",
            dry_run_steps=[
                "Confirm LibreOffice setup if not installed." if not has_lo else f"Open {display} in LibreOffice.",
            ],
            alternatives=["Microsoft Office on the web", "Google Docs"],
            requires_confirmation=not has_lo,
        )

    return None


def _advice_for_extension(
    target: str,
    ext: str,
    *,
    hw: dict[str, Any],
    runtimes: dict[str, bool],
) -> CompatAdvice | None:
    display = os.path.basename(target.strip()) or target.strip()
    return _advice_for_installer_ext(
        target, ext, display, hw=hw, runtimes=runtimes
    ) or _advice_for_media_or_doc_ext(
        target, ext, display, hw=hw, runtimes=runtimes
    )


def _catalog_game_advice(
    target: str,
    low: str,
    *,
    hw: dict[str, Any],
    runtimes: dict[str, bool],
) -> CompatAdvice | None:
    tier = hw["tier"]
    tier_key = hw["tier_key"]
    cores = hw["cores"]
    ram_gb = hw["ram_gb"]

    if any(k in low for k in ("cyberpunk", "elden ring", "gta v", "gta 5", "red dead", "witcher")):
        has_steam = bool(runtimes.get("steam"))
        missing = [] if has_steam else ["steam"]
        if tier_key == "weak":
            fit = "heavy_for_this_pc"
            hw_note = (
                f"Your PC is in Weak mode ({cores} core(s), {ram_gb:g} GB RAM), so {target.strip()} "
                "would stutter heavily locally. Cloud streaming is the smoothest option here."
            )
            strategy = "lightweight_alternative"
            summary = (
                f"{target.strip()} runs on Linux via Steam Proton, but your PC is in Weak mode "
                f"({cores} core(s), {ram_gb:g} GB RAM) so local play would stutter. "
                "Cloud gaming works smoothly instead, and no game store is ever pre-installed."
            )
        else:
            fit = "great" if tier_key == "strong" else "ok"
            hw_note = f"Your PC ({tier} mode, {cores} core(s), {ram_gb:g} GB RAM) can run {target.strip()} via Proton."
            strategy = "proton"
            summary = (
                f"I can run {target.strip()} using Steam Proton."
                + (
                    " Steam is ready on this PC."
                    if has_steam
                    else " Steam isn't installed yet (game stores are never pre-installed) — want me to set it up once?"
                )
            )
        return CompatAdvice(
            target=target,
            kind="game",
            strategy=strategy,
            plain_summary=summary,
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit=fit,
            hardware_note=hw_note,
            dry_run_steps=[
                "Confirm before installing Steam (game stores are never installed without asking)." if not has_steam else "Open Steam with Proton compatibility enabled.",
                f"Launch {target.strip()} with settings matched to {tier} hardware.",
            ],
            alternatives=["GeForce NOW / cloud gaming in browser"] if tier_key == "weak" else [],
            requires_confirmation=True,
        )

    if any(k in low for k in ("valorant", "fortnite", "league of legends")):
        return CompatAdvice(
            target=target,
            kind="game",
            strategy="web_or_extract",
            plain_summary=(
                f"{target.strip()} uses Windows kernel anti-cheat that blocks Linux right now. "
                "You can still play supported titles through cloud streaming in your browser without dual-booting."
            ),
            missing_runtimes=[],
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="ok",
            hardware_note="Anti-cheat compatibility is set by the game publisher, not your hardware.",
            dry_run_steps=["Open a browser cloud gaming service if you want to play without rebooting into Windows."],
            alternatives=["Xbox Cloud Gaming / GeForce NOW in browser", "Linux-native competitive games (CS2, Dota 2)"],
            requires_confirmation=False,
        )

    if "steam" in low:
        has_steam = bool(runtimes.get("steam"))
        missing = [] if has_steam else ["steam"]
        return CompatAdvice(
            target=target,
            kind="game",
            strategy="native",
            plain_summary=(
                "Steam is already installed and ready on this PC."
                if has_steam
                else "Steam runs natively on SiOS (with Proton for Windows games). Game stores are never pre-installed — want me to install Steam once you confirm?"
            ),
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="ok" if tier_key == "weak" else "great",
            hardware_note="Steam itself is light; individual games depend on your hardware tier.",
            dry_run_steps=[
                "Ask for your confirmation before installing Steam.",
                "Enable Proton compatibility so Windows games work smoothly.",
            ],
            alternatives=[],
            requires_confirmation=not has_steam,
        )

    return None


def _catalog_desktop_app_advice(
    target: str,
    low: str,
    *,
    hw: dict[str, Any],
    runtimes: dict[str, bool],
) -> CompatAdvice | None:
    tier = hw["tier"]
    tier_key = hw["tier_key"]
    cores = hw["cores"]
    ram_gb = hw["ram_gb"]

    if "photoshop" in low:
        has_gimp = bool(runtimes.get("gimp"))
        missing = [] if has_gimp else ["gimp"]
        summary = (
            f"Adobe Photoshop doesn't ship natively for Linux, and your PC is in Weak mode ({cores} core(s), {ram_gb:g} GB RAM). "
            "I recommend Photopea in your browser (opens PSD files right away) or lightweight GIMP."
            if tier_key == "weak"
            else "Adobe Photoshop isn't native to Linux, so the smoothest options are Photopea in your browser "
            "(full PSD support, zero setup) or GIMP installed natively."
        )
        return CompatAdvice(
            target=target,
            kind="app",
            strategy="lightweight_alternative",
            plain_summary=summary,
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="heavy_for_this_pc" if tier_key == "weak" else "ok",
            hardware_note="Photopea runs cleanly in any browser and GIMP runs natively without Wine overhead.",
            dry_run_steps=[
                "Open Photopea in your browser for instant PSD editing.",
                "Or confirm installing GIMP for offline native photo editing." if not has_gimp else "Launch GIMP natively for offline photo editing.",
            ],
            alternatives=["Photopea (web, opens PSD files)", "GIMP (native)", "Krita (native)"],
            requires_confirmation=not has_gimp,
        )

    if any(k in low for k in ("microsoft word", "ms word", "excel", "powerpoint", "microsoft office")):
        has_lo = bool(runtimes.get("libreoffice"))
        missing = [] if has_lo else ["libreoffice"]
        return CompatAdvice(
            target=target,
            kind="app",
            strategy="native" if has_lo else "lightweight_alternative",
            plain_summary=(
                f"I can open and edit {target.strip()} files natively using LibreOffice, or open Microsoft Office on the web."
                if has_lo
                else f"{target.strip()} files work great in LibreOffice (native) or Microsoft Office on the web. LibreOffice isn't installed yet — want me to set it up once?"
            ),
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="great" if tier_key != "weak" else "ok",
            hardware_note="Office editing runs comfortably on this hardware.",
            dry_run_steps=[
                "Use Microsoft Office on the web with zero installation.",
                "Or confirm installing LibreOffice for full offline editing." if not has_lo else "Open LibreOffice natively.",
            ],
            alternatives=["LibreOffice (native offline)", "Microsoft 365 Web", "OnlyOffice"],
            requires_confirmation=not has_lo,
        )

    if "blender" in low:
        has_blender = bool(runtimes.get("blender"))
        missing = [] if has_blender else ["blender"]
        if tier_key == "weak":
            return CompatAdvice(
                target=target,
                kind="app",
                strategy="lightweight_alternative",
                plain_summary=(
                    f"Your PC is in Weak mode ({cores} core(s), {ram_gb:g} GB RAM), so Blender would stutter; "
                    "I can install lightweight alternatives or run it with low-memory settings."
                ),
                missing_runtimes=missing,
                detected_runtimes=runtimes,
                hardware_tier=tier,
                hardware_fit="heavy_for_this_pc",
                hardware_note="3D rendering needs extra RAM and CPU headroom; Eco mode keeps the rest of the PC responsive.",
                dry_run_steps=[
                    "Switch to Eco tuning if you want to keep background RAM free.",
                    "Confirm before installing Blender (with low-memory viewport settings) or try a lighter 3D web tool.",
                ],
                alternatives=["Tinkercad (web)", "Blockbench (lightweight)", "Blender in low-memory mode"],
                requires_confirmation=True,
            )
        return CompatAdvice(
            target=target,
            kind="app",
            strategy="native",
            plain_summary=(
                "Blender is already installed and runs natively on this PC."
                if has_blender
                else "Blender runs natively on SiOS. It isn't installed yet — want me to set it up once you confirm?"
            ),
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="great" if tier_key == "strong" else "ok",
            hardware_note=f"Your PC ({tier} mode) handles Blender modeling smoothly.",
            dry_run_steps=["Confirm before installing Blender natively." if not has_blender else "Launch Blender."],
            alternatives=[],
            requires_confirmation=not has_blender,
        )

    if any(k in low for k in ("vs code", "vscode", "visual studio code")):
        has_code = bool(runtimes.get("code"))
        missing = [] if has_code else ["code"]
        return CompatAdvice(
            target=target,
            kind="app",
            strategy="native",
            plain_summary=(
                "VS Code is already installed and ready on this PC."
                if has_code
                else "VS Code runs natively on SiOS. It isn't installed yet — want me to set it up once you confirm?"
            ),
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="ok" if tier_key == "weak" else "great",
            hardware_note=(
                "On Weak hardware, keep extensions minimal so memory stays free."
                if tier_key == "weak"
                else "VS Code runs quickly on this PC."
            ),
            dry_run_steps=["Confirm before installing VS Code." if not has_code else "Launch VS Code."],
            alternatives=["Mousepad / lightweight editor"] if tier_key == "weak" else [],
            requires_confirmation=not has_code,
        )

    if "vlc" in low:
        has_vlc = bool(runtimes.get("vlc"))
        missing = [] if has_vlc else ["vlc"]
        return CompatAdvice(
            target=target,
            kind="app",
            strategy="native",
            plain_summary=(
                "VLC is already installed and plays almost any video or audio file."
                if has_vlc
                else "VLC runs natively on SiOS and plays almost every video or audio format. Want me to install it once?"
            ),
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="great",
            hardware_note="VLC runs smoothly on Weak, Mid, and Strong PCs.",
            dry_run_steps=["Confirm before installing VLC." if not has_vlc else "Open VLC Media Player."],
            alternatives=["MPV (ultra-lightweight)"],
            requires_confirmation=not has_vlc,
        )

    if "discord" in low or "spotify" in low:
        app_name = "Discord" if "discord" in low else "Spotify"
        bin_name = app_name.lower()
        has_app = bool(runtimes.get(bin_name))
        if tier_key == "weak" and not has_app:
            return CompatAdvice(
                target=target,
                kind="app",
                strategy="web_or_extract",
                plain_summary=(
                    f"Your PC is in Weak mode ({cores} core(s), {ram_gb:g} GB RAM), so the {app_name} web app "
                    "is much lighter than the desktop client and works right away in your browser."
                ),
                missing_runtimes=[],
                detected_runtimes=runtimes,
                hardware_tier=tier,
                hardware_fit="ok",
                hardware_note="Using the web version saves hundreds of MB of RAM on Weak hardware.",
                dry_run_steps=[f"Open {app_name} in your browser (zero install needed)."],
                alternatives=[f"{app_name} Web App", f"{app_name} Flatpak (heavier)"],
                requires_confirmation=False,
            )
        has_fp = bool(runtimes.get("flatpak"))
        missing = [] if (has_app or has_fp) else ["flatpak"]
        return CompatAdvice(
            target=target,
            kind="app",
            strategy="native" if has_app else "flatpak",
            plain_summary=(
                f"{app_name} is already installed and ready to launch."
                if has_app
                else f"I can run {app_name} natively via Flatpak or open it right away in your browser."
            ),
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="great" if tier_key == "strong" else "ok",
            hardware_note=f"{app_name} runs comfortably in {tier} mode.",
            dry_run_steps=[
                f"Launch {app_name}." if has_app else f"Confirm installing {app_name} via Flatpak, or open the web app.",
            ],
            alternatives=[f"{app_name} Web App"],
            requires_confirmation=not has_app,
        )

    if "gimp" in low or "libreoffice" in low:
        app_name = "GIMP" if "gimp" in low else "LibreOffice"
        bin_name = app_name.lower()
        has_app = bool(runtimes.get(bin_name))
        missing = [] if has_app else [bin_name]
        return CompatAdvice(
            target=target,
            kind="app",
            strategy="native",
            plain_summary=(
                f"{app_name} is already installed and ready on this PC."
                if has_app
                else f"{app_name} runs natively on SiOS. It isn't installed yet — want me to set it up once?"
            ),
            missing_runtimes=missing,
            detected_runtimes=runtimes,
            hardware_tier=tier,
            hardware_fit="great" if tier_key != "weak" else "ok",
            hardware_note=f"{app_name} works well on {tier} hardware.",
            dry_run_steps=[f"Launch {app_name}." if has_app else f"Confirm before installing {app_name}."],
            alternatives=[],
            requires_confirmation=not has_app,
        )

    return None


def resolve_compat(
    target: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | None = None,
    hardware: Any | None = None,
    runtimes_override: dict[str, bool] | None = None,
) -> CompatAdvice:
    """Resolve compatibility and hardware fit for any file, extension, or app name (dry-run only)."""
    _ = base_dir
    clean = str(target or "").strip()
    hw = detect_hardware_tier(hardware)
    runtimes = detect_local_runtimes(override=runtimes_override)

    if not clean:
        return CompatAdvice(
            target="",
            kind="unknown",
            strategy="web_or_extract",
            plain_summary="Tell me the app name or file you want to run, and I'll check how to open it safely on this PC.",
            missing_runtimes=[],
            detected_runtimes=runtimes,
            hardware_tier=hw["tier"],
            hardware_fit="ok",
            hardware_note=hw["what_this_pc_can_run"],
            dry_run_steps=[],
            alternatives=[],
            requires_confirmation=False,
        )

    if _SHELL_INJECTION_RE.search(clean):
        return _blocked_advice(
            clean,
            "Blocked for your safety: app or file names cannot contain shell operators or command chains.",
            hw=hw,
            runtimes=runtimes,
        )

    if _looks_like_path(clean) or (clean.startswith(".") and len(clean) > 1 and not _extract_extension(clean)):
        ok, why = _validate_file_target(clean, home_dir=home_dir)
        if not ok:
            return _blocked_advice(clean, why, hw=hw, runtimes=runtimes)
    else:
        secret, why = is_secret_path(clean)
        if secret:
            return _blocked_advice(
                clean,
                f"Blocked for your safety: this target matches protected secret data ({why}).",
                hw=hw,
                runtimes=runtimes,
            )

    ext = _extract_extension(clean)
    if ext:
        ext_advice = _advice_for_extension(clean, ext, hw=hw, runtimes=runtimes)
        if ext_advice is not None:
            return ext_advice

    low = clean.lower()
    app_advice = _catalog_game_advice(clean, low, hw=hw, runtimes=runtimes) or _catalog_desktop_app_advice(
        clean, low, hw=hw, runtimes=runtimes
    )
    if app_advice is not None:
        return app_advice

    has_flatpak = bool(runtimes.get("flatpak"))
    has_wine = bool(runtimes.get("wine"))
    return CompatAdvice(
        target=clean,
        kind="unknown",
        strategy="flatpak" if has_flatpak else "web_or_extract",
        plain_summary=(
            f"I don't have a built-in profile for '{clean}' yet. "
            "I can check for a native Linux or web version first, or try a Windows installer with Wine if you have one."
        ),
        missing_runtimes=[] if (has_flatpak or has_wine) else ["flatpak"],
        detected_runtimes=runtimes,
        hardware_tier=hw["tier"],
        hardware_fit="ok",
        hardware_note=hw["what_this_pc_can_run"],
        dry_run_steps=[
            f"Check if '{clean}' has a native Linux Flatpak or official web app.",
            "If you only have a Windows .exe installer, run it through Wine after your confirmation.",
        ],
        alternatives=["Official web version", "Flatpak / native Linux build"],
        requires_confirmation=True,
    )


check_compatibility = resolve_compat
