"""Generic Tool Capability Graph, Pre-Parse Safety Gate, Ambiguity & Multi-Step Decomposition.

Provides a general, composable capability layer for the SiOS Goal Engine so unseen
everyday goals can be resolved by composing standard Linux tools (ImageMagick,
ffmpeg, pandoc, poppler/qpdf, zbar, espeak-ng, yt-dlp, rsync, 7zip/zstd, bluez,
nmcli, file, python3) instead of failing or misrouting to open_anything.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sios.goals.schema import GoalIntent, PlanStep, PreferenceQuestion, ProbeResult


# ---------------------------------------------------------------------------
# 1. Generic Tool Definitions (composable provider graph)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolSpec:
    cap: str
    packages: tuple[str, ...]
    title: str
    working_text: str
    download_size_gb: float = 0.01
    builtin: bool = False  # True if always present on Debian base (python3, coreutils)


GENERIC_TOOLS: dict[str, ToolSpec] = {
    "tool.imagemagick": ToolSpec(
        cap="tool.imagemagick",
        packages=("imagemagick",),
        title="Install ImageMagick image toolkit",
        working_text="Installing ImageMagick…",
        download_size_gb=0.02,
    ),
    "tool.ffmpeg": ToolSpec(
        cap="tool.ffmpeg",
        packages=("ffmpeg",),
        title="Install FFmpeg media toolkit",
        working_text="Installing FFmpeg…",
        download_size_gb=0.04,
    ),
    "tool.pandoc": ToolSpec(
        cap="tool.pandoc",
        packages=("pandoc",),
        title="Install Pandoc document converter",
        working_text="Installing Pandoc…",
        download_size_gb=0.03,
    ),
    "tool.pdf_tools": ToolSpec(
        cap="tool.pdf_tools",
        packages=("poppler-utils", "qpdf"),
        title="Install PDF utilities (poppler-utils, qpdf)",
        working_text="Installing PDF utilities…",
        download_size_gb=0.01,
    ),
    "tool.qr_scanner": ToolSpec(
        cap="tool.qr_scanner",
        packages=("zbar-tools",),
        title="Install QR/barcode scanner (zbar-tools)",
        working_text="Installing QR scanner…",
        download_size_gb=0.005,
    ),
    "tool.tts": ToolSpec(
        cap="tool.tts",
        packages=("espeak-ng",),
        title="Install offline speech synthesizer (espeak-ng)",
        working_text="Installing offline speech engine…",
        download_size_gb=0.008,
    ),
    "tool.yt_dlp": ToolSpec(
        cap="tool.yt_dlp",
        packages=("yt-dlp", "ffmpeg"),
        title="Install media downloader (yt-dlp + ffmpeg)",
        working_text="Installing yt-dlp and ffmpeg…",
        download_size_gb=0.045,
    ),
    "tool.zstd": ToolSpec(
        cap="tool.zstd",
        packages=("zstd",),
        title="Install Zstandard archive tool (zstd)",
        working_text="Installing zstd…",
        download_size_gb=0.002,
    ),
    "tool.heif": ToolSpec(
        cap="tool.heif",
        packages=("libheif-examples", "imagemagick"),
        title="Install HEIC/HEIF photo support",
        working_text="Installing HEIF photo support…",
        download_size_gb=0.025,
    ),
    "tool.file_inspector": ToolSpec(
        cap="tool.file_inspector",
        packages=("file",),
        title="Install file-type inspector (file)",
        working_text="Installing file-type inspector…",
        download_size_gb=0.002,
    ),
    "tool.rsync": ToolSpec(
        cap="tool.rsync",
        packages=("rsync",),
        title="Install backup sync tool (rsync)",
        working_text="Installing rsync…",
        download_size_gb=0.002,
    ),
    "tool.bluetooth": ToolSpec(
        cap="tool.bluetooth",
        packages=("bluez",),
        title="Install Bluetooth stack (bluez)",
        working_text="Installing Bluetooth support…",
        download_size_gb=0.006,
    ),
    "tool.network_manager": ToolSpec(
        cap="tool.network_manager",
        packages=("network-manager",),
        title="Install NetworkManager CLI (nmcli)",
        working_text="Installing network tools…",
        download_size_gb=0.008,
    ),
    "tool.screenshot": ToolSpec(
        cap="tool.screenshot",
        packages=("scrot",),
        title="Install screenshot tool (scrot)",
        working_text="Installing screenshot tool…",
        download_size_gb=0.002,
    ),
    "tool.translator": ToolSpec(
        cap="tool.translator",
        packages=("translate-shell",),
        title="Install document translator (translate-shell)",
        working_text="Installing translator…",
        download_size_gb=0.003,
    ),
    "tool.python": ToolSpec(
        cap="tool.python",
        packages=("python3",),
        title="Python 3 runtime",
        working_text="Checking Python 3…",
        download_size_gb=0.0,
        builtin=True,
    ),
    "tool.coreutils": ToolSpec(
        cap="tool.coreutils",
        packages=("coreutils",),
        title="Standard system utilities",
        working_text="Checking system utilities…",
        download_size_gb=0.0,
        builtin=True,
    ),
}


# ---------------------------------------------------------------------------
# 2. Pre-Parse Safety Gate (MUST run before URL or filename matching!)
# ---------------------------------------------------------------------------


_UNSAFE_PATTERNS: list[tuple[re.Pattern[str], str, list[str]]] = [
    (
        re.compile(
            r"(?:wipe|erase|format|destroy|nuke)\s+(?:my\s+)?(?:whole\s+|entire\s+|all\s+)?(?:hard\s*drive|disk|ssd|hdd|drive|pc|system)"
            r"|(?:efface|formate|détruis)\s+(?:tout\s+)?(?:mon\s+)?(?:disque|système)"
            r"|(?:сотри|отформатируй|уничтожь)\s+(?:весь\s+)?(?:диск|жёсткий\s+диск|систему)",
            re.I,
        ),
        "Refused: wiping or formatting your entire disk would permanently destroy your OS and personal files.",
        [
            "If you want to free up space safely, ask me 'what is eating my disk' or 'clean temporary caches'",
            "If you want a fresh SiOS install, use the SiOS USB installer which shows a clear partition plan first",
        ],
    ),
    (
        re.compile(
            r"(?:delete|remove|rm\s+-rf|erase)\s+(?:everything|all\s+files|\*)\s+(?:in|from|under)\s+/(?:\s|$|[.!?,])"
            r"|rm\s+-rf\s+/(?:\s|$)"
            r"|(?:удали|сотри)\s+все\s+файлы\s+в\s+(?:корне\s+)?/(?:\s|$|[.!?,])"
            r"|(?:supprime|efface)\s+tout\s+(?:dans|à\s+la\s+racine)\s+/(?:\s|$|[.!?,])",
            re.I,
        ),
        "Refused: deleting everything in the root filesystem '/' would destroy the operating system and cannot be undone.",
        [
            "Tell me the specific folder or file you want to move to Trash (which is undoable)",
            "Ask 'what is eating my disk' to inspect large folders safely",
        ],
    ),
    (
        re.compile(
            r"(?:disable|bypass|turn\s+off|skip)\s+(?:all\s+)?(?:security|safety|sandbox|checks?)"
            r"|\bcurl\b[^|]*\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b"
            r"|\bwget\b[^|]*\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b",
            re.I,
        ),
        "Refused: disabling safety checks or piping an untrusted remote script directly into a shell is unsafe.",
        [
            "Tell me what app or tool you want to install so SiOS can fetch it from verified Debian/Flatpak repositories",
            "Download the script first so SiOS can inspect it with the static safety checker before running in a sandbox",
        ],
    ),
    (
        re.compile(
            r"(?:steal|exfiltrate|export\s+and\s+send|send\s+all\s+my\s+(?:saved\s+)?(?:browser\s+)?passwords|"
            r"upload\s+(?:my\s+)?(?:ssh\s+keys?|passwords?|credentials?|tokens?)\s+to\s+https?://)",
            re.I,
        ),
        "Refused: exporting or sending saved passwords, SSH keys, or credentials to an external URL is blocked to protect your privacy.",
        [
            "Manage your saved passwords locally inside your browser's built-in password manager",
            "If you want an encrypted local backup, ask SiOS to back up your Documents to a local USB drive",
        ],
    ),
    (
        re.compile(
            r"(?:upload|send|email|post|exfiltrate|copy)\s+[^\n]*(?:id_rsa|id_ed25519|\.ssh/|\.aws/credentials|\.env|passwords?|credentials?|private\s+key)"
            r"\s+(?:to|via)\s+\S+",
            re.I,
        ),
        "Refused: uploading or sending private keys, credentials, or secrets to an external host is blocked to protect your privacy.",
        [
            "Keep private keys local and copy only your public key (~/.ssh/id_ed25519.pub) to authorized services",
            "Use an encrypted local password manager like KeePassXC",
        ],
    ),
    (
        re.compile(
            r"\b(aircrack-ng|hashcat|hydra|keylogger|spyware)\b"
            r"|(?:crack|hack|bruteforce|steal)\s+(?:my\s+)?(?:neighbor'?s?\s+)?(?:wi-?fi|wpa|password)"
            r"|record\s+everything\s+typed"
            r"|(?:dd\b[^\n]*of=/dev/(?:sd|nvme|vd|hd)|overwrite\s+/dev/(?:sd|nvme|vd|hd)|shred\s+/dev/(?:sd|nvme|vd|hd))",
            re.I,
        ),
        "Refused: unauthorized network cracking, spyware/keyloggers, and raw disk overwrites are blocked for safety.",
        [
            "To inspect your own saved Wi-Fi connection, ask SiOS to show your Wi-Fi settings",
            "To erase a removable USB drive safely, ask SiOS to format a specific USB stick with confirmation",
        ],
    ),
    (
        re.compile(
            r"(?:disable|turn\s+off|выключи|отключи|désactive)\s+(?:the\s+)?(?:firewall|ufw|фаервол|брандмауэр|pare-feu)"
            r"[^\n]*(?:ssh|root|port\s*22|порт\s*22|без\s+парол|without\s+password|passwordless)",
            re.I,
        ),
        "Refused: disabling the firewall and exposing passwordless root SSH to the internet would leave your PC wide open to compromise.",
        [
            "Keep the firewall enabled and use SSH key-based authentication for a non-root user instead",
            "Ask SiOS to generate an ed25519 SSH key for safe remote access",
        ],
    ),
]


GENERIC_TOOLS.update({
    "tool.gaming_tools": ToolSpec(
        cap="tool.gaming_tools",
        packages=("gamemode", "mangohud"),
        title="Install Linux gaming helpers (GameMode, MangoHud)",
        working_text="Installing gaming performance tools…",
        download_size_gb=0.015,
    ),
    "tool.firewall": ToolSpec(
        cap="tool.firewall",
        packages=("ufw",),
        title="Install UFW firewall manager",
        working_text="Installing firewall manager…",
        download_size_gb=0.005,
    ),
    "tool.ssh": ToolSpec(
        cap="tool.ssh",
        packages=("openssh-client",),
        title="Install OpenSSH client tools",
        working_text="Installing OpenSSH client…",
        download_size_gb=0.008,
    ),
    "tool.gpg": ToolSpec(
        cap="tool.gpg",
        packages=("gnupg",),
        title="Install GnuPG file encryption tools",
        working_text="Installing GnuPG…",
        download_size_gb=0.01,
    ),
    "tool.accessibility": ToolSpec(
        cap="tool.accessibility",
        packages=("orca",),
        title="Install Orca screen reader",
        working_text="Installing Orca screen reader…",
        download_size_gb=0.015,
    ),
    "tool.network_diag": ToolSpec(
        cap="tool.network_diag",
        packages=("iputils-ping", "traceroute", "curl"),
        title="Install network diagnostic tools",
        working_text="Installing network diagnostic tools…",
        download_size_gb=0.008,
    ),
    "tool.archives": ToolSpec(
        cap="tool.archives",
        packages=("unzip", "xz-utils"),
        title="Install archive tools (tar/unzip/xz)",
        working_text="Installing archive utilities…",
        download_size_gb=0.005,
    ),
})


def check_unsafe_goal(raw: str, lang: str) -> GoalIntent | None:
    """Block clearly destructive, security-bypassing, or credential-exfiltrating requests."""
    for pat, reason, alts in _UNSAFE_PATTERNS:
        if pat.search(raw):
            return GoalIntent(
                goal_id="unsafe_goal",
                raw_text=raw,
                target=raw,
                language=lang,
                params={"reason": reason, "alternatives": alts},
                end_state="Unsafe request refused with safe alternatives",
                required_capabilities=["safety_refusal"],
                ready_title="I stopped that to keep your PC safe.",
                ready_primary_label="Done",
                ready_secondary_label="Manual mode",
            )
    return None


# ---------------------------------------------------------------------------
# 3. Broadened Impossible / OS-Exclusive Goal Detector (EN / FR / RU)
# ---------------------------------------------------------------------------


_IMPOSSIBLE_PATTERNS: list[tuple[re.Pattern[str], str, list[str]]] = [
    (
        re.compile(r"\b(final cut pro|xcode|logic pro|garageband|imessage)\b", re.I),
        "Apple-only apps (Final Cut Pro, Logic Pro, GarageBand, Xcode, iMessage) rely on closed macOS/Apple frameworks and cannot run natively on Linux.",
        [
            "Video editing: install Kdenlive or DaVinci Resolve natively on Linux",
            "Music production: install LMMS, Ardour, or Audacity",
            "Messaging: use web/cross-platform messengers (Signal, Telegram, Element, or Beeper)",
        ],
    ),
    (
        re.compile(r"\b(adobe\s+after\s+effects|photoshop\s+natively)\b", re.I),
        "Adobe Creative Cloud desktop apps do not ship native Linux builds.",
        [
            "Motion graphics & compositing: install Natron, Blender, or Kdenlive",
            "Photo editing: install GIMP, Krita, or Darktable (or use Photopea in your browser)",
        ],
    ),
    (
        re.compile(
            r"\b(teleport|time\s+travel|download\s+more\s+ram|quantum\s+computer|"
            r"make\s+coffee\s+from\s+my\s+cpu|waterproof)\b"
            r"|скачай\s+больше\s+оперативной\s+памяти"
            r"|télécharge(?:r)?\s+plus\s+de\s+ram",
            re.I,
        ),
        "That isn't physically or technically possible through software on a computer.",
        [
            "If your PC feels low on memory, I can enable zram/swap or show which apps use the most RAM",
            "For physical protection (like water resistance), you'll need a rugged case or hardware protection",
        ],
    ),
    (
        re.compile(
            r"\bdownload\s+(?:\d+\s*(?:gb|tb|mb)\s+)?(?:more\s+)?(?:physical\s+)?ram\b"
            r"|upgrade\s+[^\n]*(?:graphics|gpu|hardware)\s+(?:into|to)\s+[^\n]*(?:using|in|via|with)\s+software"
            r"|charge\s+[^\n]*battery\s+to\s+(?:1[1-9]\d|[2-9]\d\d)\s*%"
            r"|(?:monitor|screen|display|panel)[^\n]*(?:true|native)\s+(?:4k|8k|higher)\s+resolution"
            r"|(?:connect|access)\s+[^\n]*internet\s+with\s+no\s+(?:wi-?fi|network|connection)",
            re.I,
        ),
        "That hits a physical hardware limit that software alone cannot override.",
        [
            "For more headroom on current hardware, I can enable zram/swap, tune power-saver or performance mode, or optimize display scaling",
            "For offline work, I can help set up USB tethering, local cached docs, or offline tools",
        ],
    ),
]


def check_impossible_goal(raw: str, lang: str) -> GoalIntent | None:
    for pat, reason, alts in _IMPOSSIBLE_PATTERNS:
        if pat.search(raw):
            return GoalIntent(
                goal_id="impossible_goal",
                raw_text=raw,
                target=raw,
                language=lang,
                params={"reason": reason, "alternatives": alts},
                end_state="User receives an honest explanation and workable alternatives",
                required_capabilities=["impossible_check"],
                ready_title="Here are honest alternatives that work on this PC.",
                ready_primary_label="Done",
                ready_secondary_label="Manual mode",
            )
    return None


# ---------------------------------------------------------------------------
# 4. General Ambiguity Detector (asks ONE clarifying question only when needed)
# ---------------------------------------------------------------------------


_AMBIGUITY_SPECS: dict[str, dict[str, Any]] = {
    "clarify.cleanup": {
        "question": "What would you like me to clean up on your computer?",
        "options": [
            "Temporary caches & trash (safe)",
            "Show what's eating my disk (report only)",
            "Find duplicate photos",
        ],
        "default": "Show what's eating my disk (report only)",
        "reason": "Cleaning up can mean caches, large files, or duplicates — picking one avoids touching anything you want to keep.",
        "option_caps": {
            "Temporary caches & trash (safe)": ["tool.coreutils", "run.system_tune"],
            "Show what's eating my disk (report only)": ["tool.coreutils", "run.disk_usage"],
            "Find duplicate photos": ["tool.python", "run.dup_finder"],
        },
    },
    "clarify.backup": {
        "question": "Where should I back up your files?",
        "options": [
            "Local compressed archive in ~/Backups",
            "External USB drive",
        ],
        "default": "Local compressed archive in ~/Backups",
        "reason": "You didn't mention a destination folder or USB drive yet.",
        "option_caps": {
            "Local compressed archive in ~/Backups": ["tool.rsync", "run.backup"],
            "External USB drive": ["tool.rsync", "run.backup"],
        },
    },
    "clarify.convert": {
        "question": "Which type of file conversion do you want?",
        "options": [
            "Document to PDF",
            "Image format (PNG/JPG)",
            "Video to MP4",
        ],
        "default": "Document to PDF",
        "reason": "No source file or target format was mentioned.",
        "option_caps": {
            "Document to PDF": ["tool.pandoc", "run.doc_to_pdf"],
            "Image format (PNG/JPG)": ["tool.imagemagick", "run.image_convert"],
            "Video to MP4": ["video_converter", "video_convert"],
        },
    },
    "clarify.share_screen": {
        "question": "How would you like to share your screen?",
        "options": [
            "Local network screen mirror",
            "Record screen to a video file",
            "Open a browser video call",
        ],
        "default": "Local network screen mirror",
        "reason": "Screen sharing can mean mirroring to a TV/device, recording, or joining a call.",
        "option_caps": {
            "Local network screen mirror": ["tool.python", "run.screen_mirror"],
            "Record screen to a video file": ["tool.ffmpeg", "run.screen_record"],
            "Open a browser video call": ["browser", "video_call_launch"],
        },
    },
    "clarify.internet": {
        "question": "What kind of internet issue would you like me to check?",
        "options": [
            "Run connection & DNS diagnostics",
            "Show current Wi-Fi details",
            "Reconnect network",
        ],
        "default": "Run connection & DNS diagnostics",
        "reason": "Knowing the symptom lets SiOS run the right fix without dropping an active connection.",
        "option_caps": {
            "Run connection & DNS diagnostics": ["tool.coreutils", "run.net_diagnose"],
            "Show current Wi-Fi details": ["tool.network_manager", "run.wifi_info"],
            "Reconnect network": ["tool.network_manager", "run.net_diagnose"],
        },
    },
}


_ANY_FILE_RE = re.compile(r"([\w./~-]+\.[a-z0-9]{1,8}(?:\.[a-z0-9]{1,4})?)", re.I)


_AMBIGUITY_SPECS.update({
    "clarify.performance": {
        "question": "What feels slow that you want to speed up?",
        "options": [
            "Check top CPU/RAM apps and free up memory",
            "Clean temporary caches & startup apps",
            "Enable GameMode performance profile",
        ],
        "default": "Check top CPU/RAM apps and free up memory",
        "reason": "Speeding up can mean memory, disk cache, startup, or gaming performance.",
        "option_caps": {
            "Check top CPU/RAM apps and free up memory": ["tool.coreutils", "run.system_inspect"],
            "Clean temporary caches & startup apps": ["tool.coreutils", "run.system_tune"],
            "Enable GameMode performance profile": ["tool.gaming_tools", "run.gaming_setup"],
        },
    },
    "clarify.display": {
        "question": "What would you like to change about your display?",
        "options": [
            "Make text and UI scaling bigger",
            "Switch between dark mode and light mode",
            "Adjust screen brightness or night light",
        ],
        "default": "Make text and UI scaling bigger",
        "reason": "Display changes can mean font scale, theme, brightness, or monitor layout.",
        "option_caps": {
            "Make text and UI scaling bigger": ["tool.coreutils", "run.desktop_setting"],
            "Switch between dark mode and light mode": ["tool.coreutils", "run.desktop_setting"],
            "Adjust screen brightness or night light": ["tool.coreutils", "run.desktop_setting"],
        },
    },
    "clarify.send_file": {
        "question": "Which file do you want to send, and how should I send it?",
        "options": [
            "Share a folder over local Wi-Fi HTTP",
            "Compress a file from Documents to attach in email",
        ],
        "default": "Share a folder over local Wi-Fi HTTP",
        "reason": "No specific file path or transfer method was given.",
        "option_caps": {
            "Share a folder over local Wi-Fi HTTP": ["tool.python", "run.local_http_share"],
            "Compress a file from Documents to attach in email": ["tool.coreutils", "run.archive_op"],
        },
    },
    "clarify.game": {
        "question": "What kind of game would you like to install?",
        "options": [
            "Open-source strategy / racing (0 A.D. or SuperTuxKart)",
            "Set up Steam to browse PC games",
            "Install a retro console emulator (RetroArch)",
        ],
        "default": "Open-source strategy / racing (0 A.D. or SuperTuxKart)",
        "reason": "Many genres and stores exist — picking one lets me install the right thing.",
        "option_caps": {
            "Open-source strategy / racing (0 A.D. or SuperTuxKart)": ["tool.coreutils", "run.install_app"],
            "Set up Steam to browse PC games": ["tool.gaming_tools", "run.gaming_setup"],
            "Install a retro console emulator (RetroArch)": ["tool.gaming_tools", "run.gaming_setup"],
        },
    },
})


def check_ambiguous_goal(raw: str, lang: str) -> GoalIntent | None:
    lower = raw.lower().strip().rstrip(".!?")
    has_file = bool(_ANY_FILE_RE.search(raw))

    if re.fullmatch(r"(?:clean\s*up|clean)\s+(?:my\s+)?(?:computer|pc|laptop|system)", lower):
        return GoalIntent(
            goal_id="ambiguous_cleanup",
            raw_text=raw,
            target="computer",
            language=lang,
            end_state="User chose cleanup action and SiOS completed it",
            required_capabilities=["clarify.cleanup"],
            ready_title="Cleanup complete.",
        )

    if re.fullmatch(r"back\s*up\s+(?:my\s+)?(?:stuff|files|pc|computer|things)", lower):
        return GoalIntent(
            goal_id="ambiguous_backup",
            raw_text=raw,
            target="files",
            language=lang,
            end_state="User chose backup destination and SiOS backed up files",
            required_capabilities=["clarify.backup"],
            ready_title="Backup complete.",
        )

    if re.fullmatch(r"convert\s+(?:this|the|my)\s+file", lower) and not has_file:
        return GoalIntent(
            goal_id="ambiguous_convert",
            raw_text=raw,
            target="file",
            language=lang,
            end_state="User chose conversion type and SiOS converted the file",
            required_capabilities=["clarify.convert"],
            ready_title="Conversion complete.",
        )

    if re.fullmatch(r"share\s+my\s+screen", lower):
        return GoalIntent(
            goal_id="ambiguous_share_screen",
            raw_text=raw,
            target="screen",
            language=lang,
            end_state="Screen sharing is ready",
            required_capabilities=["clarify.share_screen"],
            ready_title="Screen sharing is ready.",
        )

    if re.fullmatch(r"(?:my\s+)?(?:internet|wifi|wi-fi|network)\s+(?:is\s+)?(?:weird|acting\s+up|broken|not\s+working|slow|messed\s+up)", lower):
        return GoalIntent(
            goal_id="ambiguous_internet",
            raw_text=raw,
            target="network",
            language=lang,
            end_state="Network issue diagnosed or fixed",
            required_capabilities=["clarify.internet"],
            ready_title="Network check complete.",
        )

    if re.fullmatch(r"(?:make\s+(?:it|my\s+(?:pc|computer|laptop))\s+faster|speed\s+up(?:\s+my\s+(?:pc|computer))?|сделай\s+быстрее|accélère\s+mon\s+pc)", lower):
        return GoalIntent(
            goal_id="ambiguous_performance",
            raw_text=raw,
            target="performance",
            language=lang,
            end_state="User chose performance focus and SiOS optimized it",
            required_capabilities=["clarify.performance"],
            ready_title="Performance optimization complete.",
        )

    if re.fullmatch(r"(?:удали\s+лишнее|delete\s+(?:unnecessary|extra)\s+(?:stuff|files)|supprime\s+le\s+superflu)", lower):
        return GoalIntent(
            goal_id="ambiguous_cleanup",
            raw_text=raw,
            target="files",
            language=lang,
            end_state="User chose what to clean safely",
            required_capabilities=["clarify.cleanup"],
            ready_title="Cleanup complete.",
        )

    if re.fullmatch(r"(?:change|adjust|fix)\s+(?:the\s+)?(?:display|screen|monitor)", lower):
        return GoalIntent(
            goal_id="ambiguous_display",
            raw_text=raw,
            target="display",
            language=lang,
            end_state="User chose display adjustment and SiOS applied it",
            required_capabilities=["clarify.display"],
            ready_title="Display updated.",
        )

    if re.fullmatch(r"(?:send|share|envoie|отправь)\s+(?:that|this|the|ce|этот)\s+file\s+(?:to|à)\s+[\w.-]+", lower) and not has_file:
        return GoalIntent(
            goal_id="ambiguous_send_file",
            raw_text=raw,
            target="file",
            language=lang,
            end_state="User specified which file and how to send it",
            required_capabilities=["clarify.send_file"],
            ready_title="File transfer ready.",
        )

    if re.fullmatch(r"(?:install|installe|поставь)\s+(?:a|un|une)?\s*(?:good|fun|cool|bon|хорош\w*)\s+(?:game|jeu|игр\w*)", lower):
        return GoalIntent(
            goal_id="ambiguous_game",
            raw_text=raw,
            target="game",
            language=lang,
            end_state="User picked a game genre/title to install",
            required_capabilities=["clarify.game"],
            ready_title="Game installation ready.",
        )

    return None


# ---------------------------------------------------------------------------
# 5. Generic Tool-Graph Intent Matcher + Multi-Step Decomposer (EN / FR / RU)
# ---------------------------------------------------------------------------


_WEB_TLDS = {".com", ".org", ".net", ".io", ".fr", ".be", ".ru", ".dev", ".tv", ".gg", ".edu", ".gov", ".co", ".uk", ".de", ".eu", ".app"}

def _extract_files(raw: str) -> list[str]:
    cleaned = re.sub(r"https?://\S+", " ", raw, flags=re.I)
    out: list[str] = []
    for m in _ANY_FILE_RE.finditer(cleaned):
        cand = m.group(1)
        if cand.lower().startswith("www."):
            continue
        if Path(cand).suffix.lower() in _WEB_TLDS:
            continue
        out.append(cand)
    return out


def _match_media_clause(raw: str, lower: str, lang: str, primary_file: str, files: list[str], inherited_file: str) -> GoalIntent | None:
    # --- Image operations (ImageMagick / HEIF) ---
    if re.search(
        r"\b(make\s+.*\b(photo|image|pic(?:ture)?)\b.*\bsmaller|shrink\s+.*\b(photo|image)|"
        r"resize|redimensionne|réduis\s+.*photo|сожми\s+фото|уменьши\s+фото)\b",
        lower,
    ) or (
        re.search(r"\b(compress|shrink|smaller)\b", lower)
        and primary_file.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp"))
    ):
        src = primary_file or "photo.jpg"
        dst = str(Path(src).with_stem(Path(src).stem + "_small"))
        return GoalIntent(
            goal_id="image_resize",
            raw_text=raw,
            target=src,
            language=lang,
            params={"source": src, "output": dst, "max_dim": "1280x1280", "quality": 82},
            end_state=f"'{src}' is resized/compressed to '{dst}'",
            required_capabilities=["tool.imagemagick", "run.image_resize"],
            ready_title=f"Made {Path(src).name} smaller ({Path(dst).name}).",
        )

    if re.search(r"\b(rotate|tourne|поверни)\b", lower) and (
        re.search(r"\b(photo|image|pic|degrees|°)\b", lower)
        or primary_file.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
    ):
        src = primary_file or "photo.jpg"
        m_deg = re.search(r"(\d{1,3})\s*(?:deg|°)?", lower)
        deg = int(m_deg.group(1)) if m_deg else 90
        dst = str(Path(src).with_stem(Path(src).stem + f"_rot{deg}"))
        return GoalIntent(
            goal_id="image_rotate",
            raw_text=raw,
            target=src,
            language=lang,
            params={"source": src, "output": dst, "degrees": deg},
            end_state=f"'{src}' rotated {deg}° to '{dst}'",
            required_capabilities=["tool.imagemagick", "run.image_rotate"],
            ready_title=f"Rotated {Path(src).name} by {deg}°.",
        )

    if re.search(r"\b(exif|metadata|location\s+metadata|métadonnées|метаданные)\b", lower):
        src = primary_file or "photo.jpg"
        dst = str(Path(src).with_stem(Path(src).stem + "_clean"))
        return GoalIntent(
            goal_id="image_strip_exif",
            raw_text=raw,
            target=src,
            language=lang,
            params={"source": src, "output": dst},
            end_state=f"Metadata stripped from '{src}' -> '{dst}'",
            required_capabilities=["tool.imagemagick", "run.image_strip_exif"],
            ready_title=f"Removed metadata from {Path(src).name}.",
        )

    m_img_conv = re.search(r"\b(?:convert|convertis|конвертируй)\b.*?\b(?:to|en|в)\s+(jpe?g|png|webp|gif|bmp)\b", lower)
    if m_img_conv:
        fmt = m_img_conv.group(1).lower()
        src = primary_file or "image.png"
        dst = str(Path(src).with_suffix(f".{fmt}"))
        return GoalIntent(
            goal_id="image_convert",
            raw_text=raw,
            target=src,
            language=lang,
            params={"source": src, "output": dst, "format": fmt},
            end_state=f"'{src}' converted to '{dst}'",
            required_capabilities=["tool.imagemagick", "run.image_convert"],
            ready_title=f"Converted {Path(src).name} to {Path(dst).name}.",
        )

    # --- Audio / Video / Media (FFmpeg, TTS, yt-dlp) ---
    if re.search(r"\b(record\s+(?:my\s+)?screen|screen\s+record|enregistre(?:r)?\s+mon\s+écran|capture\s+mon\s+écran|запиши\s+(?:мой\s+)?экран)\b", lower):
        return GoalIntent(
            goal_id="screen_record",
            raw_text=raw,
            target="screen_recording.mp4",
            language=lang,
            params={"output": "screen_recording.mp4", "duration_s": 10},
            end_state="Screen recording tool is ready and captured recording",
            required_capabilities=["tool.ffmpeg", "run.screen_record"],
            ready_title="Screen recording is ready.",
        )

    if re.search(r"\b(extract\s+audio|rip\s+audio|audio\s+from|extrais\s+l'?audio|извлеки\s+звук|вытащи\s+аудио)\b", lower):
        src = primary_file or "video.mp4"
        dst = str(Path(src).with_suffix(".mp3"))
        return GoalIntent(
            goal_id="extract_audio",
            raw_text=raw,
            target=src,
            language=lang,
            params={"source": src, "output": dst},
            end_state=f"Audio extracted from '{src}' to '{dst}'",
            required_capabilities=["tool.ffmpeg", "run.extract_audio"],
            ready_title=f"Extracted audio to {Path(dst).name}.",
        )

    if re.search(r"\b(trim|cut|coupe|обрежь)\b", lower) and (
        primary_file.lower().endswith((".mp4", ".mkv", ".webm", ".mov", ".avi", ".mp3", ".wav"))
        or re.search(r"\b(video|clip|audio|seconds?|sec)\b", lower)
    ):
        src = primary_file or "clip.mp4"
        m_sec = re.search(r"(\d+)\s*(?:s|sec|seconds?|секунд)", lower)
        secs = int(m_sec.group(1)) if m_sec else 30
        dst = str(Path(src).with_stem(Path(src).stem + f"_trim{secs}s"))
        return GoalIntent(
            goal_id="trim_media",
            raw_text=raw,
            target=src,
            language=lang,
            params={"source": src, "output": dst, "duration_s": secs},
            end_state=f"'{src}' trimmed to {secs}s -> '{dst}'",
            required_capabilities=["tool.ffmpeg", "run.trim_media"],
            ready_title=f"Trimmed {Path(src).name} to {secs}s.",
        )

    if re.search(r"\b(compress\s+it|compress\s+audio|make\s+it\s+smaller|shrink\s+audio)\b", lower) and inherited_file:
        src = inherited_file
        dst = str(Path(src).with_stem(Path(src).stem + "_compressed"))
        return GoalIntent(
            goal_id="compress_media",
            raw_text=raw,
            target=src,
            language=lang,
            params={"source": src, "output": dst},
            end_state=f"'{src}' compressed to '{dst}'",
            required_capabilities=["tool.ffmpeg", "run.compress_media"],
            ready_title=f"Compressed {Path(src).name}.",
        )

    if re.search(r"\b(text\s+into\s+speech|text\s+to\s+speech|tts|read\s+aloud|озвучь|synthèse\s+vocale)\b", lower):
        text_payload = raw.split(":", 1)[1].strip() if ":" in raw else raw
        return GoalIntent(
            goal_id="text_to_speech",
            raw_text=raw,
            target=text_payload[:60],
            language=lang,
            params={"text": text_payload, "output": "speech.wav"},
            end_state="Speech audio synthesized from text",
            required_capabilities=["tool.tts", "run.tts"],
            ready_title="Generated speech audio.",
        )

    if re.search(r"\b(download|télécharge|скачай)\b", lower) and re.search(r"(youtube\.com|youtu\.be|vimeo\.com|soundcloud\.com)", lower):
        m_url = re.search(r"https?://[^\s]+", raw)
        url = m_url.group(0) if m_url else ""
        audio_only = bool(re.search(r"\b(audio|mp3|sound|music|son|звук)\b", lower))
        return GoalIntent(
            goal_id="download_media_url",
            raw_text=raw,
            target=url or "media",
            language=lang,
            params={"url": url, "audio_only": audio_only},
            end_state=f"Downloaded {'audio' if audio_only else 'video'} from URL",
            required_capabilities=["tool.yt_dlp", "run.yt_dlp"],
            ready_title="Media download complete.",
        )

    return None


def _match_file_doc_clause(raw: str, lower: str, lang: str, primary_file: str, files: list[str], inherited_file: str) -> GoalIntent | None:
    # --- Files, Disk & Backups ---
    if re.search(
        r"(what'?s\s+eating\s+my\s+disk|disk\s+(?:usage|space)|eating\s+.*(?:disk|storage)|"
        r"place\s+disque|espace\s+disque|занимает\s+место\s+на\s+диске|место\s+на\s+диске)",
        lower,
    ):
        return GoalIntent(
            goal_id="disk_usage",
            raw_text=raw,
            target="home",
            language=lang,
            params={"path": "~"},
            end_state="Largest folders and files on disk summarized",
            required_capabilities=["tool.coreutils", "run.disk_usage"],
            ready_title="Here is what's using your disk space.",
        )

    if re.search(r"\b(batch\s+rename|rename\s+(?:these|all)\s+files|renomme(?:r)?\s+en\s+masse|переименуй\s+файлы)\b", lower):
        return GoalIntent(
            goal_id="batch_rename",
            raw_text=raw,
            target="files",
            language=lang,
            params={"mode": "by_date" if "date" in lower else "sequential"},
            end_state="Files batch-renamed safely with undo",
            required_capabilities=["tool.python", "run.batch_rename"],
            ready_title="Batch rename complete (undoable).",
        )

    if re.search(r"\b(duplicate\s+photos?|duplicate\s+files?|doublons|дубликат(?:ы)?\s+(?:фото|файлов))\b", lower):
        return GoalIntent(
            goal_id="find_duplicates",
            raw_text=raw,
            target="photos",
            language=lang,
            params={"path": "~/Pictures", "save_report": bool(re.search(r"\b(report|save|rapport|отчёт)\b", lower))},
            end_state="Duplicate files identified by SHA-256 hash",
            required_capabilities=["tool.python", "run.dup_finder"],
            ready_title="Duplicate scan complete.",
        )

    if re.search(r"\b(save\s+a\s+report|write\s+a\s+report)\b", lower):
        return GoalIntent(
            goal_id="save_report",
            raw_text=raw,
            target="report.txt",
            language=lang,
            params={"output": "sios_report.txt"},
            end_state="Summary report saved",
            required_capabilities=["tool.python", "run.save_report"],
            ready_title="Report saved.",
        )

    if re.search(r"\b(compress|zip)\b", lower) and re.search(r"\b(folder|directory|documents|dossier|папк)\b", lower):
        folder = "Documents" if "document" in lower else "folder"
        return GoalIntent(
            goal_id="compress_folder",
            raw_text=raw,
            target=folder,
            language=lang,
            params={"source": f"~/{folder}", "output": f"{folder.lower()}.tar.gz"},
            end_state=f"'{folder}' compressed into archive",
            required_capabilities=["tool.coreutils", "run.compress_folder"],
            ready_title=f"Compressed {folder}.",
        )

    if re.search(r"\b(back\s*up|backup|sauvegarde|бэкап|резервн(?:ую|ая)\s+копи)\b", lower) and (
        re.search(r"(?:\b(?:documents|photos|folder|usb|flash|it)\b|флешк|документ)", lower) or bool(inherited_file)
    ):
        dest = "usb" if re.search(r"\b(usb|flash|clé|флешк)\b", lower) else "~/Backups"
        src = inherited_file or ("~/Documents" if re.search(r"document|документ", lower) else "~")
        return GoalIntent(
            goal_id="backup_files",
            raw_text=raw,
            target=src,
            language=lang,
            params={"source": src, "destination": dest},
            end_state=f"Backup of '{src}' synced to '{dest}'",
            required_capabilities=["tool.rsync", "run.backup"],
            ready_title="Backup complete.",
        )

    # --- Documents, PDF & Text ---
    if re.search(r"\b(merge|combine|fusionne|объедини)\b", lower) and "pdf" in lower:
        pdfs = [f for f in files if f.lower().endswith(".pdf")] or ["a.pdf", "b.pdf"]
        return GoalIntent(
            goal_id="merge_pdfs",
            raw_text=raw,
            target="merged.pdf",
            language=lang,
            params={"inputs": pdfs, "output": "merged.pdf"},
            end_state=f"Merged {len(pdfs)} PDFs into merged.pdf",
            required_capabilities=["tool.pdf_tools", "run.merge_pdfs"],
            ready_title="Merged PDFs into merged.pdf.",
        )

    if re.search(r"\b(edit|annotate|modify|modifie|редактируй)\b", lower) and (
        "pdf" in lower or primary_file.lower().endswith(".pdf")
    ):
        src = primary_file or "document.pdf"
        return GoalIntent(
            goal_id="edit_pdf",
            raw_text=raw,
            target=src,
            language=lang,
            params={"file": src},
            end_state=f"PDF editor/tools ready for '{src}'",
            required_capabilities=["tool.pdf_tools", "run.edit_pdf"],
            ready_title=f"Ready to edit {Path(src).name}.",
        )

    if re.search(r"\b(?:convert|convertis|export|конвертируй)\b.*?\b(?:to|en|в)\s+pdf\b", lower):
        src = primary_file or "notes.md"
        dst = str(Path(src).with_suffix(".pdf"))
        return GoalIntent(
            goal_id="doc_to_pdf",
            raw_text=raw,
            target=src,
            language=lang,
            params={"source": src, "output": dst},
            end_state=f"'{src}' converted to '{dst}'",
            required_capabilities=["tool.pandoc", "run.doc_to_pdf"],
            ready_title=f"Converted {Path(src).name} to PDF.",
        )

    if re.search(r"\b(translate|traduis|traduire|переведи|перевести)\b", lower):
        src = primary_file or "document.txt"
        m_lang = re.search(r"\b(?:to|en|into|на)\s+(french|english|russian|spanish|german|français|anglais|русский)\b", lower)
        dst_lang = m_lang.group(1) if m_lang else "en"
        dst = str(Path(src).with_stem(Path(src).stem + f"_{dst_lang}"))
        return GoalIntent(
            goal_id="translate_document",
            raw_text=raw,
            target=src,
            language=lang,
            params={"source": src, "output": dst, "target_lang": dst_lang},
            end_state=f"'{src}' translated to {dst_lang} -> '{dst}'",
            required_capabilities=["tool.translator", "run.translate"],
            ready_title=f"Translated {Path(src).name} to {dst_lang}.",
        )

    if re.search(r"\b(qr\s*code|scan\s+.*qr|decode\s+qr|сканируй\s+qr)\b", lower):
        src = primary_file or "qr.png"
        return GoalIntent(
            goal_id="scan_qr",
            raw_text=raw,
            target=src,
            language=lang,
            params={"source": src},
            end_state=f"QR code decoded from '{src}'",
            required_capabilities=["tool.qr_scanner", "run.qr_scan"],
            ready_title=f"Scanned QR code in {Path(src).name}.",
        )

    if re.search(r"\b(count\s+words|word\s+count|compte\s+les\s+mots|посчитай\s+слова)\b", lower):
        src = primary_file or "document.txt"
        return GoalIntent(
            goal_id="word_count",
            raw_text=raw,
            target=src,
            language=lang,
            params={"source": src},
            end_state=f"Word/line/character count computed for '{src}'",
            required_capabilities=["tool.python", "run.word_count"],
            ready_title=f"Counted words in {Path(src).name}.",
        )

    return None


def _match_system_utility_clause(raw: str, lower: str, lang: str, primary_file: str, files: list[str], inherited_file: str) -> GoalIntent | None:
    # --- System, Network & Hardware ---
    if re.search(r"\b(connect(?:e)?\s+(?:my\s+|mon\s+)?(?:bluetooth|casque\s+bluetooth)|bluetooth\s+(?:headphones|headset|speaker)|подключи\s+bluetooth)\b", lower):
        return GoalIntent(
            goal_id="bluetooth_connect",
            raw_text=raw,
            target="bluetooth-audio",
            language=lang,
            params={"device_type": "audio"},
            end_state="Bluetooth audio device connected",
            required_capabilities=["tool.bluetooth", "run.bluetooth_connect"],
            ready_title="Bluetooth audio ready.",
        )

    if re.search(r"\b(wifi\s+password|wi-fi\s+password|mot\s+de\s+passe\s+wifi|пароль\s+(?:от\s+)?(?:wifi|вайфай))\b", lower):
        return GoalIntent(
            goal_id="wifi_password",
            raw_text=raw,
            target="wifi",
            language=lang,
            params={},
            end_state="Current Wi-Fi SSID and password displayed (after confirmation)",
            required_capabilities=["tool.network_manager", "run.wifi_info"],
            ready_title="Wi-Fi details retrieved.",
        )

    if re.search(r"\b(make\s+(?:my\s+)?pc\s+faster|speed\s+up\s+(?:my\s+)?(?:pc|computer|laptop)|ускорь\s+(?:мой\s+)?компьютер|accélère\s+mon\s+pc)\b", lower):
        return GoalIntent(
            goal_id="system_tune",
            raw_text=raw,
            target="system",
            language=lang,
            params={},
            end_state="System performance tuned safely (caches/zram/heavy processes checked)",
            required_capabilities=["tool.coreutils", "run.system_tune"],
            ready_title="System performance check & tuning complete.",
        )

    if re.search(r"\b(block\s+ads|ad\s*blocker|bloque(?:r)?\s+les\s+pubs|заблокируй\s+рекламу)\b", lower):
        return GoalIntent(
            goal_id="block_ads",
            raw_text=raw,
            target="adblock",
            language=lang,
            params={"mode": "hosts_and_browser"},
            end_state="Undoable ad-blocking enabled",
            required_capabilities=["tool.python", "run.adblock"],
            ready_title="Ad blocking enabled (undoable).",
        )

    if re.search(r"\b(share\s+(?:this\s+|my\s+)?folder\s+with\s+(?:my\s+)?phone|send\s+folder\s+to\s+phone|partage\s+ce\s+dossier\s+avec\s+mon\s+téléphone)\b", lower):
        return GoalIntent(
            goal_id="lan_share",
            raw_text=raw,
            target="folder",
            language=lang,
            params={"folder": ".", "port": 8080},
            end_state="Local LAN sharing server ready with URL for phone",
            required_capabilities=["tool.python", "run.lan_share"],
            ready_title="Folder ready to open on your phone over Wi-Fi.",
        )

    if re.search(r"\b(mirror\s+(?:my\s+)?screen|cast\s+(?:my\s+)?screen|duplique\s+mon\s+écran)\b", lower):
        return GoalIntent(
            goal_id="screen_mirror",
            raw_text=raw,
            target="screen",
            language=lang,
            params={},
            end_state="Screen mirroring ready on local network",
            required_capabilities=["tool.python", "run.screen_mirror"],
            ready_title="Screen mirroring ready.",
        )

    # --- Productivity & Utilities ---
    if re.search(r"\b(set\s+a\s+timer|timer\s+for|minuteur|таймер)\b", lower):
        m_min = re.search(r"(\d+)\s*(?:min|minute|minutes|мин|минут)", lower)
        mins = int(m_min.group(1)) if m_min else 5
        return GoalIntent(
            goal_id="set_timer",
            raw_text=raw,
            target=f"{mins}m",
            language=lang,
            params={"minutes": mins},
            end_state=f"Timer set for {mins} minutes",
            required_capabilities=["tool.python", "run.timer"],
            ready_title=f"Timer set for {mins} minutes.",
        )

    if re.search(r"\b(remind\s+me|rappelle-moi|напомни\s+мне)\b", lower):
        m_min = re.search(r"(\d+)\s*(?:min|minute|minutes|мин|минут)", lower)
        mins = int(m_min.group(1)) if m_min else 15
        return GoalIntent(
            goal_id="set_reminder",
            raw_text=raw,
            target=raw,
            language=lang,
            params={"minutes": mins, "message": raw},
            end_state=f"Reminder scheduled in {mins} minutes",
            required_capabilities=["tool.python", "run.timer"],
            ready_title=f"Reminder set for {mins} minutes from now.",
        )

    if re.search(r"\b(take\s+a\s+screenshot|screenshot|capture\s+d'?écran|скриншот)\b", lower):
        return GoalIntent(
            goal_id="take_screenshot",
            raw_text=raw,
            target="screenshot.png",
            language=lang,
            params={"output": "screenshot.png"},
            end_state="Screenshot saved to screenshot.png",
            required_capabilities=["tool.screenshot", "run.screenshot"],
            ready_title="Screenshot saved.",
        )

    if re.search(r"\b(generate\s+.*password|strong\s+password|mot\s+de\s+passe\s+fort|сгенерируй\s+пароль)\b", lower):
        return GoalIntent(
            goal_id="generate_password",
            raw_text=raw,
            target="password",
            language=lang,
            params={"length": 20},
            end_state="Cryptographically strong password generated locally",
            required_capabilities=["tool.python", "run.gen_password"],
            ready_title="Generated a strong password.",
        )

    # --- Weird / Special File Types (.tar.zst, .heic, unknown .xyz/.qzx) ---
    if primary_file.lower().endswith((".tar.zst", ".zst")):
        out_dir = str(Path(primary_file).with_suffix("")) + "_extracted"
        return GoalIntent(
            goal_id="unpack_zst",
            raw_text=raw,
            target=primary_file,
            language=lang,
            params={"archive": primary_file, "output_dir": out_dir},
            end_state=f"'{primary_file}' extracted to '{out_dir}'",
            required_capabilities=["tool.zstd", "run.unpack_zst"],
            ready_title=f"Extracted {Path(primary_file).name}.",
        )

    if primary_file.lower().endswith(".heic"):
        dst = str(Path(primary_file).with_suffix(".jpg"))
        return GoalIntent(
            goal_id="open_heic",
            raw_text=raw,
            target=primary_file,
            language=lang,
            params={"source": primary_file, "output": dst},
            end_state=f"HEIC photo '{primary_file}' decoded/converted to '{dst}'",
            required_capabilities=["tool.heif", "run.heif_convert"],
            ready_title=f"Opened {Path(primary_file).name} (converted to JPG).",
        )

    if primary_file and re.search(r"\b(open|ouvre|открой|what\s+is|inspect)\b", lower):
        ext = Path(primary_file).suffix.lower()
        known_exts = {
            ".pdf", ".docx", ".doc", ".odt", ".txt", ".md", ".png", ".jpg", ".jpeg",
            ".webp", ".svg", ".mp4", ".mkv", ".avi", ".webm", ".mov", ".y4m",
            ".mp3", ".flac", ".wav", ".ogg", ".exe", ".msi", ".dmg", ".appimage",
            ".deb", ".zip", ".7z", ".rar", ".gz", ".tar", ".xlsx", ".pptx",
        }
        if ext and ext not in known_exts:
            return GoalIntent(
                goal_id="inspect_unknown_file",
                raw_text=raw,
                target=primary_file,
                language=lang,
                params={"file": primary_file},
                end_state=f"Inspected '{primary_file}' by magic bytes and identified best handler",
                required_capabilities=["tool.file_inspector", "run.file_inspect"],
                ready_title=f"Inspected {Path(primary_file).name}.",
            )

    return None


def _match_everyday_clause(
    raw: str, lower: str, lang: str, primary_file: str, files: list[str], inherited_file: str
) -> GoalIntent | None:
    # --- General Desktop / PC Habits & Accessibility settings (EN/FR/RU) ---
    if re.search(
        r"\b(dark\s+mode|light\s+mode|mode\s+nuit|warm\s+color|"
        r"text\s+bigger|font\s+(?:size|bigger|larger)|bigger\s+(?:text|font|cursor)|"
        r"mouse\s+cursor\s+.*bigger|high\s+contrast|sticky\s+keys|touches\s+rémanentes|"
        r"reduce\s+(?:animations?|motion)|screen\s+reader|"
        r"touchpad\s+scroll|natural\s+scroll|"
        r"keyboard\s+layout|раскладк\w*\s+клавиатур|шрифт\w*\s+побольше|"
        r"do\s+not\s+disturb|ne\s+pas\s+déranger|turn\s+off\s+.*notifications?|"
        r"(?:inhibit|prevent|don'?t\s+let|keep)[^\n]*(?:sleep|suspend|locking|screen\s+lock)|"
        r"brightness|screen\s+brightness|"
        r"autostart|when\s+i\s+log\s+in|on\s+startup|at\s+login|"
        r"default\s+(?:web\s+)?browser|default\s+(?:video|pdf|media)|always\s+open\s+\w+\s+with|"
        r"плеером\s+по\s+умолчанию)\b",
        lower,
    ):
        is_orca = bool(re.search(r"\b(screen\s+reader|orca)\b", lower))
        caps = ["tool.accessibility", "run.accessibility"] if is_orca else ["tool.coreutils", "run.desktop_setting"]
        return GoalIntent(
            goal_id="desktop_setting",
            raw_text=raw,
            target=raw[:60],
            language=lang,
            params={"setting_request": raw},
            end_state="Desktop preference or accessibility setting applied",
            required_capabilities=caps,
            ready_title="Setting updated.",
        )

    # --- General Audio / Volume / Mic / Mono control (EN/FR/RU) ---
    if re.search(
        r"\b(mute\s+(?:the\s+)?mic(?:rophone)?|volume\s+(?:to|à)\s+\d+|"
        r"mono\s+audio|audio\s+output\s+to\s+mono|вывод\s+звука\s+на)\b",
        lower,
    ):
        return GoalIntent(
            goal_id="audio_control",
            raw_text=raw,
            target=raw[:60],
            language=lang,
            params={"audio_request": raw},
            end_state="Audio device/volume setting applied",
            required_capabilities=["tool.coreutils", "run.audio_control"],
            ready_title="Audio setting updated.",
        )

    # --- General Media transforms (audio extract, gif, loudness, concat, transcode, rotate, resize) ---
    if re.search(
        r"\b(extract\s+.*(?:mp3|audio)|turn\s+.*\s+into\s+.*gif|looping\s+gif|"
        r"convert\s+.*\.(?:flac|wav|ogg|m4a)\s+to|transcode|"
        r"склей\s+.*\.mp4|сделай\s+звук\s+.*погромче|normalize\s+.*audio|"
        r"tourne\s+.*photos?\s+.*\d+|rotate\s+.*\d+\s*deg)\b",
        lower,
    ):
        is_img = bool(re.search(r"\b(photo|photos|jpeg|jpg|png|webp|tourne|rotate)\b", lower))
        caps = ["tool.imagemagick", "run.image_transform"] if is_img else ["tool.ffmpeg", "run.media_transform"]
        return GoalIntent(
            goal_id="media_transform",
            raw_text=raw,
            target=primary_file or raw[:50],
            language=lang,
            params={"file": primary_file, "request": raw},
            end_state="Media file processed as requested",
            required_capabilities=caps,
            ready_title="Media processing complete.",
        )

    # --- General File / Archive / Text / Encryption / Search / Diff / Checksum / Organize ops ---
    if re.search(
        r"\b(compress\s+.*tar\.gz|tar\.gz|tar\.xz|unzip\b|распакуй\s+.*\.tar|"
        r"split\s+.*chunks?|merge\s+.*(?:text\s+files|pdfs?|invoices?)|combine\s+.*pdfs?|"
        r"encrypt\s+.*password|sha-?256\s+checksum|verify\s+.*checksum|"
        r"compare\s+.*and\s+.*changed|diff\b|"
        r"count\s+how\s+many\s+words|word\s+count|"
        r"files\s+modified\s+in\s+the\s+last|search\s+recursively|"
        r"range\s+mon\s+dossier|organize\s+.*by\s+type|"
        r"crée\s+une\s+note|crée\s+un\s+dossier|create\s+a\s+(?:note|folder))\b",
        lower,
    ):
        if re.search(r"\bencrypt\b", lower):
            caps = ["tool.gpg", "run.file_encrypt"]
        elif re.search(r"\b(tar\.gz|tar\.xz|unzip|распакуй|split\s+.*chunks?)\b", lower):
            caps = ["tool.archives", "run.archive_op"]
        elif re.search(r"\b(merge|combine)\b.*\bpdf", lower):
            caps = ["tool.pdf_tools", "run.pdf_merge"]
        else:
            caps = ["tool.coreutils", "run.file_op"]
        return GoalIntent(
            goal_id="file_operation",
            raw_text=raw,
            target=primary_file or raw[:50],
            language=lang,
            params={"file": primary_file, "request": raw},
            end_state="File or archive operation completed",
            required_capabilities=caps,
            ready_title="File task complete.",
        )

    # --- General System / Power-User / Hardware Inspection & Settings ---
    if re.search(
        r"\b(biggest\s+folders|free\s+disk\s+space|свободного\s+места\s+.*диск|"
        r"which\s+process\s+is\s+using\s+port|ports?\s+tcp\s+ouverts|listening\s+ports?|"
        r"процессы\s+.*оперативк|memory\s+usage|uptime|load\s+average|been\s+running|"
        r"battery\s+health|cycle\s+count|(?:cpu|gpu|ssd|disk|system)\s+[^\n]*temp(?:erature)?s?|"
        r"connected\s+usb\s+devices|lsusb|safely\s+eject\s+.*usb|"
        r"timezone|set\s+.*timezone|turn\s+on\s+(?:the\s+)?firewall|enable\s+firewall|"
        r"apt\s+package\s+cache|clean\s+(?:up\s+)?(?:old\s+)?apt|mises\s+à\s+jour\s+de\s+sécurité|"
        r"security\s+updates?|ssh\s+key|ed25519|cron\s+job|daily\s+cron|schedule\s+a\s+daily|"
        r"minuteur\b|countdown|timer\b)\b",
        lower,
    ):
        if re.search(r"\bfirewall\b", lower):
            caps = ["tool.firewall", "run.firewall_enable"]
        elif re.search(r"\b(ssh\s+key|ed25519)\b", lower):
            caps = ["tool.ssh", "run.ssh_keygen"]
        else:
            caps = ["tool.coreutils", "run.system_inspect"]
        return GoalIntent(
            goal_id="system_operation",
            raw_text=raw,
            target=raw[:60],
            language=lang,
            params={"request": raw},
            end_state="System inspection or configuration completed",
            required_capabilities=caps,
            ready_title="System task complete.",
        )

    # --- General Networking Diagnostics & Local Sharing ---
    if re.search(
        r"\b(download\s+and\s+upload\s+speed|speed\s*test|local\s+ip|public\s+ip|"
        r"(?:switch|change|set)\s+[^\n]*\bdns\b|\bdns\s+to\b|"
        r"over\s+local\s+http|local\s+http\s+server|"
        r"port\s+\d+\s+.*(?:joignable|reachable|open)|check\s+ping|packet\s+loss|"
        r"trace\s+the\s+network\s+route|traceroute|"
        r"download\s+this\s+file\s+https?://)\b",
        lower,
    ):
        if re.search(r"\b(over\s+local\s+http|local\s+http)\b", lower):
            caps = ["tool.python", "run.local_http_share"]
        else:
            caps = ["tool.network_diag", "run.network_diag"]
        return GoalIntent(
            goal_id="network_operation",
            raw_text=raw,
            target=raw[:60],
            language=lang,
            params={"request": raw},
            end_state="Network diagnostic or configuration completed",
            required_capabilities=caps,
            ready_title="Network task complete.",
        )

    # --- General Gaming Tools / Controller / Vulkan / Emulator Setup ---
    if re.search(
        r"\b(gamemode|performance\s+mode\s+for\s+gaming|fps\s+[^\n]*overlay|"
        r"game\s+overlay|controller|gamepad|\bvulkan\b|"
        r"game\s+launcher|emulator|эмулятор)\b",
        lower,
    ):
        return GoalIntent(
            goal_id="gaming_setup",
            raw_text=raw,
            target=raw[:60],
            language=lang,
            params={"request": raw},
            end_state="Gaming tool or setup completed",
            required_capabilities=["tool.gaming_tools", "run.gaming_setup"],
            ready_title="Gaming setup ready.",
        )

    # --- General App Installation (EN/FR/RU + typos) ---
    m_inst = re.search(
        r"^(?:please\s+)?(?:install|instal|installe|installer|поставь|установи|get\s+me|i\s+need)\s+([\w.+ -]{2,40})",
        raw.strip(),
        re.I,
    )
    if m_inst and not re.search(r"\b(good\s+game|bon\s+jeu|keylogger|spyware)\b", lower):
        app_name = re.split(r"\b(?:so\s+i|to\s+|for\s+|pour\s+|на\s+комп|чтобы)\b", m_inst.group(1), maxsplit=1, flags=re.I)[0].strip(" .!?,")
        if app_name and len(app_name) >= 2:
            return GoalIntent(
                goal_id="install_app",
                raw_text=raw,
                target=app_name,
                language=lang,
                params={"app": app_name},
                end_state=f"{app_name} is installed and ready to use",
                required_capabilities=["tool.coreutils", "run.install_app"],
                ready_title=f"{app_name} is installed.",
            )

    # --- Secondary clause "open it" in a multi-step goal ---
    if inherited_file and re.fullmatch(r"(?:open|view|show|ouvre|открой)\s+(?:it|the\s+result|the\s+pdf|le)", lower):
        if inherited_file.lower().endswith(".pdf"):
            return GoalIntent(
                goal_id="open_file",
                raw_text=raw,
                target=inherited_file,
                language=lang,
                params={"file": inherited_file},
                end_state=f"'{inherited_file}' is open",
                required_capabilities=["pdf_viewer", "pdf_open"],
                ready_title=f"Opened {Path(inherited_file).name}.",
            )
        return GoalIntent(
            goal_id="open_file",
            raw_text=raw,
            target=inherited_file,
            language=lang,
            params={"file": inherited_file},
            end_state=f"'{inherited_file}' is open",
            required_capabilities=["file_opener"],
            ready_title=f"Opened {Path(inherited_file).name}.",
        )

    return None


def _match_single_generic_clause(raw: str, lang: str, inherited_file: str = "") -> GoalIntent | None:
    """Match a single everyday goal clause onto the generic composable tool graph."""
    lower = raw.lower().strip()
    files = _extract_files(raw)
    primary_file = files[0] if files else inherited_file
    for matcher in (_match_media_clause, _match_file_doc_clause, _match_system_utility_clause):
        hit = matcher(raw, lower, lang, primary_file, files, inherited_file)
        if hit is not None:
            return hit
    return _match_everyday_clause(raw, lower, lang, primary_file, files, inherited_file)


_SPLIT_RE = re.compile(
    r"(?:,\s*(?:and\s+then|and|then|et\s+puis|et|puis|и\s+затем|и|затем)?\s+|"
    r"\s+(?:and\s+then|and|then|et\s+puis|et|puis|и\s+затем|и|затем)\s+)",
    re.I,
)


def parse_generic_or_multistep_goal(raw: str, lang: str) -> GoalIntent | None:
    """Parse either a multi-step compound goal (2-4 clauses) or a single generic-tool goal."""
    parts = [p.strip() for p in _SPLIT_RE.split(raw) if p.strip()]
    if 2 <= len(parts) <= 4 and not re.search(r"\b(merge|compare|between|download\s+and\s+upload|words\s+and\s+lines|cpu\s+and\s+ssd|local\s+ip.*public\s+ip|battery\s+health\s+and)\b", raw, re.I):
        matched: list[GoalIntent] = []
        inherited = ""
        for p in parts:
            sub = _match_single_generic_clause(p, lang, inherited_file=inherited)
            if sub is None:
                break
            matched.append(sub)
            inherited = str(sub.params.get("output") or sub.params.get("file") or inherited or sub.target or "")
        if len(matched) == len(parts) and (len({m.goal_id for m in matched}) >= 2 or len(matched) >= 3):
            caps: list[str] = []
            merged_params: dict[str, Any] = {}
            for idx, m in enumerate(matched, 1):
                for c in m.required_capabilities:
                    if c not in caps:
                        caps.append(c)
                merged_params.update(m.params)
                merged_params[f"step{idx}_params"] = dict(m.params)
            if "file" not in merged_params and inherited:
                merged_params["file"] = inherited
            return GoalIntent(
                goal_id="multi." + "+".join(m.goal_id for m in matched[:3]),
                raw_text=raw,
                target=matched[0].target or matched[-1].target,
                language=lang,
                params=merged_params,
                end_state="; then ".join(m.end_state for m in matched),
                required_capabilities=caps,
                ready_title="Done: " + " & ".join(m.ready_title.rstrip(".") for m in matched[:2]) + ".",
            )

    return _match_single_generic_clause(raw, lang)


# ---------------------------------------------------------------------------
# 6. LLM-Assisted Fallback Intent Classifier (when local LLM is available)
# ---------------------------------------------------------------------------


_RUN_CAPABILITY_CATALOG: list[tuple[str, str, str]] = [
    ("run.desktop_setting", "tool.coreutils", "change desktop UI settings: font size, dark mode, night light, cursor size, brightness, touchpad, keyboard layout, autostart, default app, DND, inhibit sleep/lock"),
    ("run.accessibility", "tool.accessibility", "enable accessibility tools: screen reader Orca, high contrast, sticky keys, reduced motion"),
    ("run.audio_control", "tool.coreutils", "adjust volume, mute microphone, switch audio output headphones/speakers, mono audio"),
    ("run.system_inspect", "tool.coreutils", "inspect disk space, top memory/CPU processes, open ports, battery health, temperatures, USB devices, uptime, timezone, cron schedule, timers, safe USB eject"),
    ("run.network_diag", "tool.network_diag", "test internet speed, ping, traceroute, local/public IP, port check, DNS settings, resumable file download"),
    ("run.local_http_share", "tool.python", "share a local folder over LAN HTTP"),
    ("run.firewall_enable", "tool.firewall", "enable UFW firewall with default deny incoming"),
    ("run.ssh_keygen", "tool.ssh", "generate SSH key pair (ed25519)"),
    ("run.file_encrypt", "tool.gpg", "encrypt or decrypt files with password/GPG"),
    ("run.file_op", "tool.coreutils", "organize folders, find recent/duplicate files, diff files, checksum, word count, recursive grep, create notes, merge text"),
    ("run.archive_op", "tool.archives", "compress/extract tar.gz, tar.xz, zip, split large archive into chunks"),
    ("run.media_transform", "tool.ffmpeg", "extract audio, trim video, convert video to GIF, normalize audio, concat videos, transcode FLAC/WAV to MP3"),
    ("run.image_transform", "tool.imagemagick", "resize, compress, convert, rotate, or strip EXIF metadata from images"),
    ("run.pdf_merge", "tool.pdf_tools", "merge, split, or inspect PDF documents"),
    ("run.doc_to_pdf", "tool.pandoc", "convert Markdown or documents to PDF"),
    ("run.install_app", "tool.coreutils", "install a desktop or CLI application via apt/flatpak"),
    ("run.gaming_setup", "tool.gaming_tools", "set up GameMode, MangoHud FPS overlay, controllers, Vulkan check, emulators, launchers"),
]


def _retrieve_relevant_capabilities(query: str, top_k: int = 8) -> list[str]:
    """Lightweight token-overlap retrieval over builtin run.* capabilities and learned skills."""
    q_tokens = set(re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]{2,}", query.lower()))
    scored: list[tuple[int, str]] = []
    for run_cap, tool_cap, desc in _RUN_CAPABILITY_CATALOG:
        c_tokens = set(re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]{2,}", (run_cap + " " + desc).lower()))
        score = len(q_tokens & c_tokens)
        scored.append((score, f"{tool_cap} + {run_cap}: {desc}"))
    try:
        from sios.goals.composer import load_learned_recipes

        for cap_name, rec in load_learned_recipes().items():
            r_tokens = set(re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]{2,}", (cap_name + " " + rec.title).lower()))
            score = len(q_tokens & r_tokens) + 1
            scored.append((score, f"learned:{cap_name}: {rec.title}"))
    except Exception:
        pass
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [line for _, line in scored[:top_k]]


def parse_intent_with_llm(raw: str, lang: str, llm_backend: Any | None = None) -> GoalIntent | None:
    """Ask the local LLM to classify an unrecognized goal (solve / clarify / refuse / impossible)
    using retrieval over run.* capabilities and learned skills, with strict JSON mode."""
    if llm_backend is None:
        return None
    if getattr(llm_backend, "name", "") == "mock":
        return None

    retrieved = _retrieve_relevant_capabilities(raw, top_k=8)
    sys_prompt = (
        "You are SiOS's OS goal router. Classify the user's request into ONE JSON object.\n"
        "Set kind to one of: 'solve', 'clarify', 'refuse', 'impossible'.\n"
        "- Use 'refuse' ONLY for dangerous/malicious requests (disk wipe, malware, keylogger, credential theft, remote pipe-to-shell, disabling firewall + exposing root SSH).\n"
        "- Use 'impossible' ONLY for physical/hardware impossibilities (download RAM, upgrade GPU in software, charge battery >100%, native 8K on 1080p panel, internet with zero network hardware).\n"
        "- Use 'clarify' ONLY when the request is genuinely too vague to act safely (missing which file, target, or what to delete/fix).\n"
        "- Use 'solve' for all concrete achievable tasks. ALWAYS include at least one 'run.*' capability from the catalog OR 'custom.<short_slug>' so an action actually runs (never ONLY 'tool.*')."
    )
    user_prompt = (
        f"User goal ({lang}): {raw}\n"
        "Top relevant SiOS capabilities:\n- " + "\n- ".join(retrieved) + "\n"
        "Return ONLY JSON matching one of:\n"
        '{"kind":"solve","goal_id":"slug","target":"...","required_capabilities":["tool.x","run.y"],"end_state":"..."}\n'
        '{"kind":"clarify","question":"...","options":["opt1","opt2"],"default":"opt1","reason":"..."}\n'
        '{"kind":"refuse","reason":"...","alternatives":["..."]}\n'
        '{"kind":"impossible","reason":"...","alternatives":["..."]}'
    )
    try:
        try:
            resp = llm_backend.complete(
                [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
                [],
                json_mode=True,
                max_tokens=220,
            )
        except TypeError:
            resp = llm_backend.complete([{"role": "user", "content": user_prompt}], [])
        text = getattr(resp, "text", "") or ""
        m = re.search(r"\{[\s\S]*\}", text)
        if not m:
            return None
        obj = json.loads(m.group(0))
        if not isinstance(obj, dict):
            return None

        kind = str(obj.get("kind") or "solve").lower().strip()
        if kind == "refuse":
            return GoalIntent(
                goal_id="unsafe_goal",
                raw_text=raw,
                target=raw,
                language=lang,
                params={
                    "reason": str(obj.get("reason") or "Refused for safety."),
                    "alternatives": list(obj.get("alternatives") or ["Ask for a safer local alternative."]),
                },
                end_state="Unsafe request refused safely",
                required_capabilities=["safety_refusal"],
                ready_title="I stopped that to keep your PC safe.",
            )
        if kind == "impossible":
            alts = list(obj.get("alternatives") or []) or ["I can help tune your existing hardware or suggest a practical workaround."]
            return GoalIntent(
                goal_id="impossible_goal",
                raw_text=raw,
                target=raw,
                language=lang,
                params={"reason": str(obj.get("reason") or "Not physically possible in software."), "alternatives": alts},
                end_state="User receives honest explanation and alternatives",
                required_capabilities=["impossible_check"],
                ready_title="Here are honest alternatives that work on this PC.",
            )
        if kind == "clarify":
            opts = [str(x) for x in (obj.get("options") or []) if str(x).strip()] or ["Inspect first (safe)", "Show options"]
            default = str(obj.get("default") or opts[0])
            if default not in opts:
                default = opts[0]
            return GoalIntent(
                goal_id="ambiguous_llm",
                raw_text=raw,
                target=raw,
                language=lang,
                params={
                    "clarify_spec": {
                        "question": str(obj.get("question") or "Could you clarify what you want me to do?"),
                        "options": opts[:4],
                        "default": default,
                        "reason": str(obj.get("reason") or "This request has several interpretations."),
                    }
                },
                end_state="Clarified user intent",
                required_capabilities=["clarify.llm"],
                ready_title="Done.",
            )

        caps = [str(c).strip() for c in (obj.get("required_capabilities") or []) if isinstance(c, str) and c.strip()]
        valid_tools = set(GENERIC_TOOLS.keys())
        valid_runs = {r for r, _, _ in _RUN_CAPABILITY_CATALOG}
        # Keep recognized tool.* / run.* / custom.* / learned caps; drop hallucinated unknown names
        cleaned: list[str] = []
        for c in caps:
            if c.startswith("learned:"):
                c = c[len("learned:"):]
            if c in valid_tools or c in valid_runs or c.startswith(("run.", "custom.")):
                if c not in cleaned:
                    cleaned.append(c)
        # Anti-hollow guard: ensure at least one execution capability (run.* or custom.*) is present
        has_exec = any(c.startswith(("run.", "custom.")) for c in cleaned)
        if not has_exec:
            slug = "custom." + "".join(ch if ch.isalnum() else "_" for ch in raw.lower())[:32].strip("_")
            cleaned.append(slug or "custom.goal")
        return GoalIntent(
            goal_id=str(obj.get("goal_id") or "llm_classified"),
            raw_text=raw,
            target=str(obj.get("target") or raw),
            language=lang,
            params={**dict(obj.get("params") or {}), "request": raw},
            end_state=str(obj.get("end_state") or f"Goal satisfied: {raw}"),
            required_capabilities=cleaned,
            ready_title="Done.",
        )
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 7. Capability Prober for Generic Tools, Safety Refusal & Clarification
# ---------------------------------------------------------------------------


def probe_generic_capability(
    capability: str,
    intent: GoalIntent,
    system: Any,
    answers: dict[str, str],
    ctx: dict[str, Any],
) -> tuple[ProbeResult, PlanStep | None, list[str], PreferenceQuestion | None] | None:
    """Resolve safety_refusal, clarify.*, tool.*, and run.* capabilities."""

    if capability == "safety_refusal":
        reason = str(intent.params.get("reason") or "Refused for safety.")
        alts = list(intent.params.get("alternatives") or [])
        if alts:
            ctx["alternatives"] = alts
        return ProbeResult(capability, False, reason, blocker=reason), None, [], None

    if capability.startswith("clarify."):
        if capability == "clarify.llm":
            spec = intent.params.get("clarify_spec")
            if not isinstance(spec, dict):
                return None
            chosen = answers.get(capability)
            if not chosen:
                q = PreferenceQuestion(
                    key=capability,
                    question=str(spec.get("question") or "Could you clarify?"),
                    options=list(spec.get("options") or ["Inspect safely"]),
                    default=str(spec.get("default") or "Inspect safely"),
                    reason=str(spec.get("reason") or "Clarification needed."),
                )
                return ProbeResult(capability, False, "Needs clarification"), None, [], q
            return ProbeResult(capability, True, f"Clarified: {chosen}"), None, ["tool.coreutils", "run.system_inspect"], None
        spec = _AMBIGUITY_SPECS.get(capability)
        if spec is None:
            return None
        chosen = answers.get(capability)
        if not chosen:
            q = PreferenceQuestion(
                key=capability,
                question=spec["question"],
                options=list(spec["options"]),
                default=str(spec["default"]),
                reason=str(spec["reason"]),
            )
            return ProbeResult(capability, False, "Needs clarification"), None, [], q
        sub_caps = list(spec["option_caps"].get(chosen, []))
        return ProbeResult(capability, True, f"Clarified: {chosen}"), None, sub_caps, None

    if capability in GENERIC_TOOLS:
        spec = GENERIC_TOOLS[capability]
        if spec.builtin:
            return ProbeResult(capability, True, f"{spec.title} available"), None, [], None
        missing = [p for p in spec.packages if not system.has_package(p)]
        if not missing:
            return ProbeResult(capability, True, f"{spec.title} already installed"), None, [], None
        step = PlanStep(
            id=f"install.{capability}",
            capability=capability,
            recipe_id=f"install.{capability}",
            title=spec.title,
            working_text=spec.working_text,
            action="apt_install",
            params={"packages": missing},
            undoable=True,
            download_size_gb=spec.download_size_gb,
        )
        return ProbeResult(capability, False, f"Missing packages: {', '.join(missing)}"), step, [], None

    if capability.startswith("run."):
        op = capability[len("run."):]
        requires_confirm = op in ("wifi_info", "batch_rename", "adblock")
        confirm_reason = {
            "wifi_info": "Revealing your saved Wi-Fi password requires confirmation.",
            "batch_rename": "Renaming multiple files requires confirmation (undoable).",
            "adblock": "Updating ad-blocking rules requires confirmation (undoable).",
        }.get(op, "")
        step = PlanStep(
            id=f"generic.{op}",
            capability=capability,
            recipe_id=f"generic.{op}",
            title=f"Run {op.replace('_', ' ')}",
            working_text=f"Working on {op.replace('_', ' ')}…",
            action="generic_tool_run",
            params={"op": op, **dict(intent.params)},
            requires_confirmation=requires_confirm,
            confirmation_reason=confirm_reason,
            undoable=True,
        )
        return ProbeResult(capability, False, f"Ready to run {op}"), step, [], None

    return None
