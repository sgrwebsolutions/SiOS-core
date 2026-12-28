"""Unified Natural-Language Multi-Step Orchestrator (ADR 0121).

Lets a user speak naturally with compound requests such as:
  "check my pc health and battery, then tell me what time it is in Tokyo"
  "show my notes and check my clipboard history"
  "check my privacy receipt and scan for duplicate files"

Design & Safety Invariants:
- Zero sudo, zero shell=True, zero eval/exec, 100% offline.
- Lazy-imports each capability module ONLY when that step is actually invoked.
- Strictly caps compound chains at MAX_STEPS = 5 to prevent abuse.
- Safety by construction: read-only steps execute immediately; state-changing
  steps NEVER silently mutate user files or settings and instead return
  status="needs_confirmation" with a clear plain-English preview/instruction.
- Unmatched clauses return status="unmatched" without failing other steps.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

MAX_STEPS = 5

_CAPABILITIES: tuple[dict[str, str], ...] = (
    {
        "id": "file_recovery",
        "label": "Deleted-File Recovery (Trash & Rewind)",
        "category": "rewind",
        "mode": "read_only",
        "description": "Searches XDG Trash and SiOS Rewind for accidentally deleted files and prepares a safe, reversible restore preview.",
        "example": "I deleted my essay by accident, get it back",
        "cli_hint": "sios rewind",
    },
    {
        "id": "voice_comfort",
        "label": "Voice, Comfort & Accessibility Studio + Spoken Daily Brief",
        "category": "comfort",
        "mode": "read_only",
        "description": "Reads your calm Spoken Daily Brief or previews local voice, text-scale, reduced-motion, and high-contrast comfort settings.",
        "example": "read my daily brief",
        "cli_hint": "sios comfort --brief",
    },
    {
        "id": "mode_bridge",
        "label": "Talk / Hybrid / Manual Mode Switcher & Calm Helper",
        "category": "comfort",
        "mode": "read_only",
        "description": "Switch reversibly between Talk, Hybrid, and Manual modes or check calm offline friction assistance.",
        "example": "switch to hybrid mode",
        "cli_hint": "sios mode status",
    },
    {
        "id": "boot_safety_sentinel",
        "label": "Check boot & voice safety",
        "category": "privacy",
        "mode": "read_only",
        "description": "Run the 5-pillar read-only Boot-Safety Sentinel and verify boot, protected core, and voice readiness.",
        "example": "check boot safety",
        "cli_hint": "sios sentinel status",
    },
    {
        "id": "self_improvement_audit_log",
        "label": "Self-improvement audit log",
        "category": "privacy",
        "mode": "read_only",
        "description": "Inspect and SHA-256 verify the 6-stage self-improvement audit ledger.",
        "example": "show self-improvement audit log",
        "cli_hint": "sios sentinel ledger",
    },
    {
        "id": "old_os_migration",
        "label": "Import files from my old OS (optional)",
        "category": "backup",
        "mode": "read_only",
        "description": "Optionally preview safe files from Windows, macOS, or Linux (read-only on source, zero secrets copied, skippable anytime).",
        "example": "import files from my old os",
        "cli_hint": "sios migrate status",
    },
    {
        "id": "model_lifecycle_fit",
        "label": "Best local AI for my PC",
        "category": "models",
        "mode": "read_only",
        "description": "Pick the right local AI model for your PC with guaranteed RAM headroom so your PC never glitches.",
        "example": "best local model for my pc",
        "cli_hint": "sios model-fit status",
    },
    {
        "id": "model_knowledge_transfer",
        "label": "Transfer my AI knowledge",
        "category": "models",
        "mode": "read_only",
        "description": "Export a SHA-256 verified, secret-free local knowledge bundle before upgrading your AI model.",
        "example": "transfer my ai knowledge",
        "cli_hint": "sios model-fit bundle",
    },
    {
        "id": "app_goal_concierge",
        "label": "Goal-to-Ready App & Game Concierge",
        "category": "apps",
        "mode": "read_only",
        "description": "Turn any app, game, or plain-English task into a hardware-honest Weak/Standard/Strong plan with a calm ready-to-open handoff.",
        "example": "I want to edit a video",
        "cli_hint": "sios want edit a video",
    },
    {
        "id": "offline_catchup_plan",
        "label": "Offline Catch-Up Plan",
        "category": "backup",
        "mode": "read_only",
        "description": "Review deferred requests from weeks offline in preview-only mode with secret-path blocking.",
        "example": "offline catch up",
        "cli_hint": "sios catchup status",
    },
    {
        "id": "weekly_privacy_receipt",
        "label": "Verifiable Weekly Privacy Receipt",
        "category": "privacy",
        "mode": "read_only",
        "description": "Build and SHA-256 verify a local-only weekly privacy receipt strictly from real on-disk state.",
        "example": "weekly privacy receipt",
        "cli_hint": "sios privacy-receipt --verify",
    },
    {
        "id": "continuity_resume",
        "label": "Living Continuity & 7-Day Local Adaptation",
        "category": "memory",
        "mode": "read_only",
        "description": "Preview safe recent work items ('Pick up where I left off') and inspect or forget transparent 7-day local rhythm traits.",
        "example": "pick up where I left off",
        "cli_hint": "sios resume",
    },
    {
        "id": "open_anything",
        "label": "Universal Open Anything File & Installer Concierge",
        "category": "apps",
        "mode": "read_only",
        "description": "Plans how to open .exe, .msi, .dmg, .AppImage, .deb, archives, documents, and media — native Linux first, compatibility layer second, manual option always.",
        "example": "open setup.exe",
        "cli_hint": "sios open-any setup.exe",
    },
    {
        "id": "hardware_preflight",
        "label": "Real-Hardware & Dual-Boot Pre-Flight Check",
        "category": "health",
        "mode": "read_only",
        "description": "Read-only, zero-sudo check of CPU architecture, UEFI/Secure Boot, Windows/BitLocker dual-boot safety, battery, disk space, and Wi-Fi/GPU/audio/Bluetooth readiness.",
        "example": "will SiOS work on my laptop",
        "cli_hint": "sios preflight",
    },
    {
        "id": "self_repair",
        "label": "Safe Local Self-Repair & Recovery Engine",
        "category": "health",
        "mode": "read_only",
        "description": "Diagnoses core integrity, local store JSON health & 0o600 permissions, backups, disk headroom, and UI assets, and previews reversible local repairs.",
        "example": "run self repair",
        "cli_hint": "sios self-repair",
    },
    {
        "id": "personal_backup",
        "label": "Personal OS Backup & Safe Restore",
        "category": "rewind",
        "mode": "read_only",
        "description": "Lists and verifies SHA-256 local personal OS backups (excluding clipboard and secrets) and previews reversible restores.",
        "example": "list my backups",
        "cli_hint": "sios backup",
    },
    {
        "id": "local_ai_advisor",
        "label": "Local AI Model Readiness & Hardware-Fit Advisor",
        "category": "models",
        "mode": "read_only",
        "description": "Assesses local PC hardware fit, model & voice readiness, Knowledge Continuity across upgrades, and preview-first reversible AI profile switching.",
        "example": "check ai readiness",
        "cli_hint": "sios ai-ready",
    },
    {
        "id": "trust_center",
        "label": "Trust & Privacy Proof Center",
        "category": "privacy",
        "mode": "read_only",
        "description": "Audits core integrity, 0o600 local store permissions, network posture, secret hygiene, and Rewind readiness into a SHA-256 verifiable proof plus reversible Offline Lockdown.",
        "example": "show trust proof",
        "cli_hint": "sios trust-proof",
    },
    {
        "id": "personal_recipes",
        "label": "Personal Plain-English Recipes",
        "category": "memory",
        "mode": "read_only",
        "description": "Lists, previews, and runs saved plain-English multi-step workflows (Morning Brief, Deep Work, Game Readiness, or custom recipes).",
        "example": "run recipe Morning Brief",
        "cli_hint": "sios recipes",
    },
    {
        "id": "command_palette",
        "label": "Ask Anything Command Palette",
        "category": "health",
        "mode": "read_only",
        "description": "Instant local fuzzy search across every SiOS capability, pinned app, saved moment, quick action, note, mode, and tab.",
        "example": "find action pdf",
        "cli_hint": "sios find-action pdf",
    },
    {
        "id": "smart_home_hub",
        "label": "Today Hub & Hybrid Assist",
        "category": "health",
        "mode": "read_only",
        "description": "Synthesizes your local resume moment, focus status, notes, pinned apps, habits, and power pulse into adaptive daily cards.",
        "example": "show my today hub",
        "cli_hint": "sios today",
    },
    {
        "id": "session_continuity",
        "label": "Pick Up Where I Left Off",
        "category": "rewind",
        "mode": "read_only",
        "description": "Shows your last saved privacy-safe work moment and where you left off.",
        "example": "show where I left off",
        "cli_hint": "sios resume",
    },
    {
        "id": "app_concierge",
        "label": "One-Ask App & Game Concierge",
        "category": "apps",
        "mode": "read_only",
        "description": "Checks installed apps and builds a safe, hardware-aware plan to run any app or game.",
        "example": "see if I can run Cyberpunk",
        "cli_hint": "sios app-plan Cyberpunk",
    },
    {
        "id": "os_checkup",
        "label": "OS Health Checkup",
        "category": "health",
        "mode": "read_only",
        "description": "Runs the unified 4-pillar plain-English OS checkup.",
        "example": "check my pc health",
        "cli_hint": "sios checkup",
    },
    {
        "id": "power_startup",
        "label": "Battery, Thermal & Startup Advisor",
        "category": "health",
        "mode": "read_only",
        "description": "Checks battery health, temperatures, and startup app speed.",
        "example": "check my battery and startup speed",
        "cli_hint": "sios power-check",
    },
    {
        "id": "privacy_receipt",
        "label": "Privacy Proof Receipt",
        "category": "privacy",
        "mode": "read_only",
        "description": "Generates a live local privacy and zero-telemetry proof receipt.",
        "example": "check my privacy receipt",
        "cli_hint": "sios --receipt",
    },
    {
        "id": "device_helper",
        "label": "Connected Devices & Peripherals",
        "category": "hardware",
        "mode": "read_only",
        "description": "Summarizes connected USB storage, displays, audio, and cameras.",
        "example": "show my connected devices",
        "cli_hint": "sios devices",
    },
    {
        "id": "live_explainer",
        "label": "Live PC Explainer",
        "category": "health",
        "mode": "read_only",
        "description": "Explains in plain English what your PC is doing right now.",
        "example": "explain what my pc is doing right now",
        "cli_hint": "sios explain",
    },
    {
        "id": "everyday_calc",
        "label": "Offline Calculator, Units & World Clock",
        "category": "everyday",
        "mode": "read_only",
        "description": "Evaluates safe math, percentages, unit conversions, and world timezones.",
        "example": "what time is it in Tokyo",
        "cli_hint": "sios calc 'what time is it in Tokyo'",
    },
    {
        "id": "quick_notes",
        "label": "Everyday Notes & Reminders",
        "category": "everyday",
        "mode": "read_only",
        "description": "Lists your local pinned and open notes and reminders.",
        "example": "show my notes",
        "cli_hint": "sios note list",
    },
    {
        "id": "clipboard_vault",
        "label": "Privacy-First Clipboard History",
        "category": "everyday",
        "mode": "read_only",
        "description": "Lists your local clipboard history (sensitive strings auto-skipped).",
        "example": "check my clipboard history",
        "cli_hint": "sios clip list",
    },
    {
        "id": "focus_status",
        "label": "Focus Shield Status",
        "category": "focus",
        "mode": "read_only",
        "description": "Shows whether a reversible Focus & Distraction Shield session is active.",
        "example": "check my focus status",
        "cli_hint": "sios focus status",
    },
    {
        "id": "duplicate_scan",
        "label": "Smart Duplicate File Scanner",
        "category": "files",
        "mode": "read_only",
        "description": "Scans allowlisted folders for duplicate files without deleting anything.",
        "example": "scan for duplicate files",
        "cli_hint": "sios dupes scan",
    },
    {
        "id": "rewind_timeline",
        "label": "Rewind Anything Timeline",
        "category": "rewind",
        "mode": "read_only",
        "description": "Lists recent reversible SiOS actions across all subsystems.",
        "example": "show my rewind timeline",
        "cli_hint": "sios rewind-hub list",
    },
    {
        "id": "phrasebook",
        "label": "Human Phrasebook",
        "category": "help",
        "mode": "read_only",
        "description": "Shows plain-English phrases you can say to control SiOS.",
        "example": "show the phrasebook",
        "cli_hint": "sios phrasebook",
    },
    {
        "id": "offline_catchup",
        "label": "Offline Catch-Up Queue",
        "category": "everyday",
        "mode": "read_only",
        "description": "Shows connectivity state and any queued offline catch-up items.",
        "example": "show my offline catch-up queue",
        "cli_hint": "sios catchup status",
    },
    {
        "id": "focus_start",
        "label": "Start Focus Session",
        "category": "focus",
        "mode": "needs_confirmation",
        "description": "Starts a reversible timed Focus Shield session after confirmation.",
        "example": "start focus mode for 25 minutes",
        "cli_hint": "sios focus start --minutes 25",
    },
    {
        "id": "storage_cleanup",
        "label": "Safe Storage Cleanup",
        "category": "files",
        "mode": "needs_confirmation",
        "description": "Previews and safely frees space in user caches/Downloads after confirmation.",
        "example": "clean up my storage",
        "cli_hint": "sios clean",
    },
    {
        "id": "batch_rename",
        "label": "Safe Batch File Renamer",
        "category": "files",
        "mode": "needs_confirmation",
        "description": "Previews and safely renames files in an allowlisted folder after confirmation.",
        "example": "batch rename files in Downloads",
        "cli_hint": "sios rename preview <folder>",
    },
    {
        "id": "file_convert",
        "label": "Everyday File Converter",
        "category": "files",
        "mode": "needs_confirmation",
        "description": "Converts allowlisted documents/images into a new copy after confirmation.",
        "example": "convert report.md to html",
        "cli_hint": "sios convert <file> --to <format>",
    },
    {
        "id": "pdf_merge",
        "label": "Offline PDF Combiner & Splitter",
        "category": "files",
        "mode": "needs_confirmation",
        "description": "Merges or splits allowlisted PDFs into a new copy after confirmation.",
        "example": "merge my PDFs",
        "cli_hint": "sios pdf merge <a.pdf> <b.pdf>",
    },
    {
        "id": "archive_extract",
        "label": "Safe Archive & Zip Helper",
        "category": "files",
        "mode": "needs_confirmation",
        "description": "Safely extracts or creates .zip/.tar archives after confirmation.",
        "example": "extract archive.zip",
        "cli_hint": "sios archive extract <archive>",
    },
)

_CAP_BY_ID: dict[str, dict[str, str]] = {c["id"]: c for c in _CAPABILITIES}

_STRONG_SPLIT_RE = re.compile(
    r"(?:\s*;\s*|\s+\+\s+|,\s*and\s+then\s+|\s+and\s+then\s+|,\s*then\s+|\s+then\s+|,\s*and\s+also\s+|\s+and\s+also\s+|,\s*also\s+|\s+also\s+)",
    re.IGNORECASE,
)

_AND_SPLIT_RE = re.compile(r"(?:,\s*and\s+|\s+and\s+)", re.IGNORECASE)

_LEADING_FILLER_RE = re.compile(
    r"^(?:please\s+|can\s+you\s+|could\s+you\s+|would\s+you\s+|go\s+ahead\s+and\s+|tell\s+me\s+|also\s+)+",
    re.IGNORECASE,
)

_MATCH_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "voice_comfort",
        re.compile(
            r"\b(?:read\s+my\s+daily\s+brief|spoken\s+(?:daily\s+)?brief|voice\s+comfort|comfort\s+profile|accessibility\s+settings|make\s+text\s+bigger|reduced\s+motion|high\s+contrast)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "mode_bridge",
        re.compile(
            r"\b(?:use\s+(?:the\s+)?(?:pc|computer|laptop)\s+manually|switch\s+to\s+(?:talk|hybrid|manual)\s+mode|back\s+to\s+(?:talk\s+mode|breath)|leave\s+me\s+alone(?:\s+for\s+now)?|do\s+you\s+see\s+what\s+i['’]?m\s+stuck\s+on|am\s+i\s+stuck|need\s+a\s+hand)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "boot_safety_sentinel",
        re.compile(
            r"\b(?:check\s+boot\s+safety|boot\s+safety\s+(?:check|sentinel)|am\s+i\s+safe\s+to\s+reboot|safe\s+to\s+reboot|self[- ]improvement\s+audit\s+(?:log|ledger)|verify\s+(?:the\s+)?(?:improvement|audit)\s+ledger)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "old_os_migration",
        re.compile(
            r"\b(?:import\s+(?:files\s+)?from\s+(?:my\s+)?old\s+os|bring\s+my\s+(?:windows|mac|macos|linux|old\s+os)\s+files\s+over|skip\s+old\s+os\s+import|old\s+os\s+(?:import|migration))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "model_knowledge_transfer",
        re.compile(
            r"\b(?:transfer\s+my\s+(?:ai|local)\s+knowledge|knowledge\s+transfer\s+bundle)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "model_lifecycle_fit",
        re.compile(
            r"\b(?:best\s+local\s+(?:model|ai)\s+for\s+my\s+(?:pc|computer|laptop)|upgrade\s+my\s+local\s+(?:ai|model)|local\s+model\s+lifecycle)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "app_goal_concierge",
        re.compile(
            r"\b(?:i\s+want\s+to\s+(?:play\s+cyberpunk|edit\s+(?:a\s+)?(?:video|photos?)|make\s+music|record\s+my\s+screen|stream\s+games|code\s+a\s+website|write\s+a\s+document)|ask\s+for\s+(?:an?\s+)?(?:app|game))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "offline_catchup_plan",
        re.compile(
            r"\b(?:offline\s+catch[- ]?up(?:\s+plan|\s+queue)?|what\s+did\s+i\s+queue\s+offline|weeks\s+offline)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "weekly_privacy_receipt",
        re.compile(
            r"\b(?:weekly\s+privacy\s+receipt|verify\s+(?:my\s+)?privacy\s+receipt)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "continuity_resume",
        re.compile(
            r"\b(?:pick\s+up\s+where\s+(?:i|we)\s+left\s+off|continue\s+where\s+i\s+left\s+off|what\s+was\s+i\s+(?:doing|working\s+on)|resume\s+my\s+(?:work|last\s+session)|what\s+(?:have\s+you\s+learned|did\s+you\s+learn)\s+about\s+me|my\s+7[- ]day\s+rhythm)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "open_anything",
        re.compile(
            r"(?:\b(?:open\s+anything|how\s+do\s+i\s+(?:run|open)\s+(?:this\s+|a\s+)?(?:dmg|exe|msi|appimage|deb|pkg)|open\s+(?:my\s+|this\s+)?(?:appimage|dmg|exe|msi|deb)|plan\s+how\s+to\s+open)\b|\b(?:open|run|launch|install|extract)\s+\S+\.(?:exe|msi|dmg|pkg|appimage|deb|rpm|flatpakref)\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "hardware_preflight",
        re.compile(
            r"\b(?:hardware\s+pre[\s-]?flight|sios\s+preflight|will\s+sios\s+work\s+on\s+my\s+(?:laptop|pc|computer|mac)|can\s+i\s+dual[\s-]?boot|dual[\s-]?boot\s+with\s+windows|check\s+my\s+hardware\s+before\s+installing|is\s+my\s+(?:pc|laptop|computer)\s+ready\s+for\s+sios|can\s+my\s+(?:laptop|pc|computer)\s+run\s+sios)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "self_repair",
        re.compile(
            r"\b(?:self[\s-]+repair|diagnose\s+my\s+sios|check\s+for\s+broken\s+settings|fix\s+permissions|recover\s+settings)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "personal_backup",
        re.compile(
            r"\b(?:list\s+my\s+backups|show\s+my\s+backups|back\s*up\s+my\s+sios|take\s+my\s+sios\s+with\s+me|verify\s+backup|restore\s+backup|personal\s+backups?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "local_ai_advisor",
        re.compile(
            r"\b(?:how\s+is\s+my\s+local\s+ai|which\s+model\s+fits\s+my\s+pc|check\s+ai\s+readiness|local\s+ai\s+readiness|model\s+readiness|knowledge\s+continuity|switch\s+ai\s+profile)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "trust_center",
        re.compile(
            r"\b(?:trust\s+proof|trust\s+center|privacy\s+proof|prove\s+my\s+privacy|offline\s+lockdown)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "personal_recipes",
        re.compile(
            r"\b(?:(?:show|list)\s+(?:my\s+)?personal\s+recipes|personal\s+recipes|plain[- ]english\s+recipes|(?:run|preview)\s+(?:personal\s+)?(?:recipe|workflow)\s+\S+|(?:show|list)\s+(?:my\s+)?workflows?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "focus_start",
        re.compile(
            r"\b(?:start|begin|enable|turn\s+on|activate)\s+(?:a\s+)?focus(?:\s+(?:mode|session|shield|timer))?\b",
            re.IGNORECASE,
        ),
    ),
    (
        "storage_cleanup",
        re.compile(
            r"\b(?:clean\s*up\s+(?:my\s+)?(?:storage|disk|downloads|pc|space)|free\s+up\s+space|empty\s+trash|clear\s+(?:my\s+)?cache|storage\s+clean(?:up)?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "batch_rename",
        re.compile(
            r"\b(?:batch\s+rename|rename\s+(?:my\s+|the\s+)?files?|clean\s+(?:my\s+)?filenames?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "file_convert",
        re.compile(
            r"\b(?:convert\s+(?:a\s+|my\s+|the\s+)?[a-z0-9_.\-/]+\.(?:md|txt|html|csv|json|png|jpg|jpeg|webp)\s+to\s+[a-z0-9]+|file\s+convert(?:er)?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "pdf_merge",
        re.compile(
            r"\b(?:(?:merge|combine|join|split)\s+(?:my\s+|the\s+|these\s+|a\s+)?pdfs?|\bpdf\s+(?:merge|combine|split))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "archive_extract",
        re.compile(
            r"\b(?:extract|unzip|untar|unpack|zip\s+up|compress)\s+(?:my\s+|the\s+|a\s+)?[a-z0-9_.\-/]+",
            re.IGNORECASE,
        ),
    ),
    (
        "command_palette",
        re.compile(
            r"\b(?:find\s+(?:an?\s+)?(?:action|command)s?|search\s+(?:for\s+)?(?:action|command)s?|open\s+(?:the\s+)?command\s+palette|command\s+palette)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "smart_home_hub",
        re.compile(
            r"\b(?:what\s+should\s+i\s+do\s+today|show\s+(?:my\s+)?today\s+hub|today\s+hub|smart\s+home\s+hub|hybrid\s+assist)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "session_continuity",
        re.compile(
            r"\b(?:where\s+(?:did\s+)?i\s+left\s+off|pick\s+up\s+where\s+i\s+left\s+off|resume\s+(?:my\s+)?session|session\s+continuity|continuity\s+brief|last\s+saved\s+moment)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "app_concierge",
        re.compile(
            r"\b(?:what\s+apps\s+are\s+ready|apps\s+ready|app\s+concierge|plan\s+app\s+\S+|(?:see\s+if\s+i\s+|check\s+if\s+i\s+)?can\s+i\s+(?:run|play|open)\s+\S+|(?:run|play)\s+(?:cyberpunk|elden\s+ring|witcher|minecraft|photoshop|blender|vlc|firefox|obs|gimp|libreoffice|\S+\.(?:exe|msi|dmg|pkg|appimage)))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "power_startup",
        re.compile(
            r"\b(?:battery|thermals?|temperatures?|cpu\s+temp|startup\s+speed|startup\s+apps?|boot\s+speed|power[\s-]*check|power\s+report|overheating)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "os_checkup",
        re.compile(
            r"\b(?:os\s+checkup|pc\s+health|system\s+health|health\s+check(?:up)?|run\s+(?:a\s+|an\s+)?checkup|checkup|check\s+(?:my\s+)?pc|how\s+is\s+my\s+pc)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "privacy_receipt",
        re.compile(
            r"\b(?:privacy\s+receipt|privacy\s+proof|privacy\s+posture|check\s+(?:my\s+)?privacy|telemetry\s+check)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "device_helper",
        re.compile(
            r"\b(?:connected\s+devices?|peripherals?|usb\s+devices?|bluetooth\s+devices?|monitors?|displays?|audio\s+devices?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "live_explainer",
        re.compile(
            r"\b(?:explain\s+(?:what\s+)?(?:my\s+)?pc|what\s+is\s+(?:my\s+pc\s+)?(?:doing|running)|running\s+right\s+now|why\s+is\s+my\s+pc\s+slow|cpu\s+usage|ram\s+usage)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "quick_notes",
        re.compile(
            r"\b(?:my\s+notes|show\s+(?:my\s+)?notes|list\s+(?:my\s+)?notes|quick\s+notes|reminders?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "clipboard_vault",
        re.compile(
            r"\b(?:clipboard(?:\s+history)?|copy\s+history|copied\s+items?|paste\s+history)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "focus_status",
        re.compile(
            r"\b(?:focus\s+status|focus\s+session|focus\s+shield|focus\s+mode|am\s+i\s+in\s+focus)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "duplicate_scan",
        re.compile(
            r"\b(?:duplicate\s+files?|scan\s+(?:for\s+)?duplicates?|find\s+duplicates?|check\s+(?:for\s+)?duplicates?|dupes)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "rewind_timeline",
        re.compile(
            r"\b(?:rewind\s+timeline|rewind\s+history|undo\s+history|what\s+can\s+i\s+undo|reversible\s+actions?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "phrasebook",
        re.compile(
            r"\b(?:phrasebook|what\s+can\s+i\s+say|example\s+commands|voice\s+phrases)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "offline_catchup",
        re.compile(
            r"\b(?:catch[\s-]*up(?:\s+queue|\s+briefing|\s+status)?|offline\s+queue|offline\s+briefing)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "everyday_calc",
        re.compile(
            r"(?:\b(?:what\s+time\s+(?:(?:is\s+it|it\s+is)\s+)?in|time\s+in\s+[a-z]|calculate|calc)\b|\d+\s*%\s*of\s*\d+|\b\d+(?:\.\d+)?\s*(?:km|mi|miles?|kg|lbs?|pounds?|c|f|cm|in|inches|m|ft|feet|gb|mb|kb|tb|liters?|gallons?)\s+(?:to|in)\s+[a-z]+|\d+\s*[+\-*/^]\s*\d+)",
            re.IGNORECASE,
        ),
    ),
)


def list_capabilities() -> dict[str, Any]:
    """Return structured metadata for every orchestratable SiOS capability."""
    items = [dict(c) for c in _CAPABILITIES]
    readonly_count = sum(1 for c in items if c["mode"] == "read_only")
    confirm_count = sum(1 for c in items if c["mode"] == "needs_confirmation")
    return {
        "ok": True,
        "count": len(items),
        "readonly_count": readonly_count,
        "confirmation_count": confirm_count,
        "max_steps": MAX_STEPS,
        "capabilities": items,
    }


def match_clause(clause: str) -> str | None:
    """Map one natural-language clause to a capability id via exact rules + semantic fallback."""
    clean = str(clause or "").strip()
    if not clean:
        return None
    for cap_id, pattern in _MATCH_RULES:
        if pattern.search(clean):
            return cap_id
    from sios.core.nlu_intent import classify_semantic_intent

    sem_id, _score = classify_semantic_intent(clean)
    if sem_id and sem_id in _CAP_BY_ID:
        return sem_id
    return None


def _split_safe_and(chunk: str) -> list[str]:
    """Split a chunk on 'and' only when both sides resolve to distinct capabilities."""
    parts = [p.strip(" ,.") for p in _AND_SPLIT_RE.split(chunk) if p.strip(" ,.")]
    if len(parts) <= 1:
        return [chunk.strip()]

    merged: list[str] = [parts[0]]
    for nxt in parts[1:]:
        left_cap = match_clause(merged[-1])
        right_cap = match_clause(nxt)
        if left_cap and right_cap and left_cap != right_cap:
            merged.append(nxt)
        else:
            merged[-1] = f"{merged[-1]} and {nxt}"
    return merged


def split_compound_request(text: str, *, max_steps: int = MAX_STEPS) -> list[str]:
    """Split a natural-language request into up to max_steps deterministic clauses."""
    raw = re.sub(r"\s+", " ", str(text or "").strip())
    if not raw:
        return []
    cap = max(1, min(int(max_steps), MAX_STEPS))
    coarse = [c.strip(" ,;.") for c in _STRONG_SPLIT_RE.split(raw) if c.strip(" ,;.")]
    clauses: list[str] = []
    for chunk in coarse:
        for sub in _split_safe_and(chunk):
            cleaned = sub.strip(" ,;.")
            if cleaned:
                clauses.append(cleaned)
            if len(clauses) >= cap:
                return clauses[:cap]
    return clauses[:cap]


def _clean_calc_query(clause: str) -> str:
    q = _LEADING_FILLER_RE.sub("", clause.strip())
    q = re.sub(r"^(?:calculate|compute|calc)\s+", "", q, flags=re.IGNORECASE).strip()
    q = re.sub(r"\bwhat\s+time\s+it\s+is\s+in\b", "what time is it in", q, flags=re.IGNORECASE)
    return q or clause.strip()


def _run_rewind_timeline_step(
    clause: str,
    base: Path | None,
    home_dir: Path | str | None,
) -> tuple[str, dict[str, Any]]:
    from sios.core.file_recovery import preview_undo_anything
    from sios.core.rewind_hub import list_rewind_timeline

    data = list_rewind_timeline(limit=15, base_dir=base)
    if re.search(r"\b(?:undo|revert|put\s+everything\s+back|how\s+it\s+was)\b", clause, flags=re.IGNORECASE):
        prev = preview_undo_anything("", home_dir=home_dir, base_dir=base)
        if prev.get("requires_confirm") and prev.get("confirm_token"):
            data = {
                **data,
                "confirm_token": prev["confirm_token"],
                "requires_confirm": True,
                "top_match": prev.get("top_match"),
                "undo_preview": prev,
            }
            return str(prev.get("summary") or data.get("summary") or "Ready to undo your last change."), data
    rc = int(data.get("reversible_count", 0) or 0)
    summary = str(data.get("summary") or f"{rc} reversible {'action' if rc == 1 else 'actions'} in Rewind Hub.")
    return summary, data


def _run_file_recovery_step(
    clause: str,
    base: Path | None,
    home_dir: Path | str | None,
) -> tuple[str, dict[str, Any]]:
    from sios.core.file_recovery import preview_file_recovery

    data = preview_file_recovery(clause, home_dir=home_dir, base_dir=base)
    return str(data.get("summary") or "Checked Trash, File Snapshots, and Rewind for recoverable items."), data


def _run_voice_comfort_step(clause: str, base: Path | None) -> tuple[str, dict[str, Any]]:
    from sios.core.voice_comfort import (
        build_spoken_brief,
        get_voice_comfort_profile,
        preview_comfort_update,
    )

    low_clause = clause.lower()
    if re.search(r"\b(?:brief|read\s+my\s+daily)\b", low_clause):
        data = build_spoken_brief(sios_home=base)
    elif re.search(r"\b(?:make\s+text\s+bigger|larger\s+text)\b", low_clause):
        data = preview_comfort_update(changes={"text_scale": "large"}, sios_home=base)
    elif re.search(r"\breduced\s+motion\b", low_clause):
        data = preview_comfort_update(changes={"reduced_motion": True}, sios_home=base)
    elif re.search(r"\bhigh\s+contrast\b", low_clause):
        data = preview_comfort_update(changes={"high_contrast": True}, sios_home=base)
    else:
        data = get_voice_comfort_profile(sios_home=base)
    return str(data.get("plain_summary") or "Voice & comfort profile ready."), data


def _run_extended_readonly_capability(
    cap_id: str,
    clause: str,
    base: Path | None,
) -> tuple[str, dict[str, Any]] | None:
    if cap_id == "command_palette":
        from sios.core.command_palette import search_palette

        q = re.sub(
            r"^.*?(?:find\s+(?:an?\s+)?(?:action|command)s?|search\s+(?:for\s+)?(?:action|command)s?|open\s+(?:the\s+)?command\s+palette|command\s+palette)\s*",
            "",
            clause,
            flags=re.IGNORECASE,
        ).strip(" ?.!\"")
        data = search_palette(query=q, limit=8, sios_home=base)
        top_titles = [str(it.get("title") or "") for it in (data.get("items") or [])[:4]]
        summary = (
            f"Found {data.get('count', 0)} matching SiOS actions: " + ", ".join(top_titles) + "."
            if top_titles
            else "No matching SiOS actions found for that query."
        )
        return summary, data

    if cap_id == "smart_home_hub":
        from sios.core.smart_home_hub import build_today_hub, suggest_hybrid_assist

        low_clause = clause.lower()
        if "hybrid assist" in low_clause:
            hint = re.sub(r"^.*?hybrid\s+assist\s*", "", clause, flags=re.IGNORECASE).strip()
            data = suggest_hybrid_assist(context_hint=hint, mode="hybrid", sios_home=base)
            summary = str(data.get("question") or "Hybrid Assist suggestion ready.")
            return summary, data
        data = build_today_hub(sios_home=base)
        summary = str(data.get("plain_brief") or data.get("greeting") or "Today Hub ready.")
        return summary, data

    if cap_id == "session_continuity":
        from sios.core.session_continuity import get_resume_brief

        data = get_resume_brief(sios_home=base)
        summary = str(data.get("plain_summary") or data.get("summary") or "Session continuity brief ready.")
        return summary, data

    if cap_id in {"boot_safety_sentinel", "self_improvement_audit_log"}:
        from sios.core.boot_safety_sentinel import (
            get_improvement_ledger,
            run_boot_safety_sentinel,
            verify_improvement_ledger,
        )

        low_clause = clause.lower()
        if "verify" in low_clause and ("ledger" in low_clause or "chain" in low_clause):
            data = verify_improvement_ledger(sios_home=base)
            summary = str(data.get("message") or "Self-improvement ledger verified.")
            return summary, data
        if "audit" in low_clause or "ledger" in low_clause:
            data = get_improvement_ledger(limit=10, sios_home=base)
            summary = str(data.get("summary") or "Self-improvement audit ledger ready.")
            return summary, data
        data = run_boot_safety_sentinel(sios_home=base)
        summary = str(data.get("summary") or "Boot & voice safety check complete.")
        return summary, data

    if cap_id == "old_os_migration":
        from sios.core.old_os_migration import get_migration_status, skip_migration

        if "skip" in clause.lower():
            data = skip_migration(sios_home=base)
            summary = str(data.get("message") or "Skipped optional old-OS import.")
            return summary, data
        data = get_migration_status(sios_home=base)
        summary = str(data.get("summary") or "Optional old-OS migration ready.")
        return summary, data

    if cap_id in {"model_lifecycle_fit", "model_knowledge_transfer"}:
        from sios.core.model_lifecycle_transfer import (
            export_knowledge_bundle,
            get_model_lifecycle_status,
        )

        low_clause = clause.lower()
        if "transfer" in low_clause and "knowledge" in low_clause:
            data = export_knowledge_bundle(sios_home=base)
            summary = str(data.get("message") or "Knowledge bundle exported.")
            return summary, data
        data = get_model_lifecycle_status(sios_home=base)
        summary = str(data.get("summary") or "Local model fit ready.")
        return summary, data

    if cap_id == "app_goal_concierge":
        from sios.core.app_goal_concierge import plan_app_goal

        data = plan_app_goal(clause, save=False, sios_home=base)
        summary = str(data.get("handoff_prompt") or data.get("message") or "App goal plan ready.")
        return summary, data

    if cap_id == "app_concierge":
        from sios.core.app_concierge import discover_installed_apps, plan_app_request

        low_clause = clause.lower()
        if any(k in low_clause for k in ("what apps are ready", "apps ready", "installed apps")):
            data = discover_installed_apps()
            summary = str(data.get("summary") or "Checked installed apps.")
            return summary, data
        data = plan_app_request(clause, sios_home=base)
        summary = str(data.get("summary") or data.get("prompt") or "App plan ready.")
        return summary, data

    if cap_id == "offline_catchup":
        from sios.core.offline_catchup import get_catchup_status

        data = get_catchup_status(base_dir=base)
        queued = int(data.get("queued_count") or 0)
        summary = str(data.get("summary") or f"Offline Catch-Up queue has {queued} {'item' if queued == 1 else 'items'} waiting.")
        return summary, data

    return None


def _run_readonly_capability(
    cap_id: str,
    clause: str,
    base: Path | None,
    home_dir: Path | str | None,
) -> tuple[str, dict[str, Any]]:
    """Lazy-import and execute one read-only capability, returning (summary, data)."""
    if cap_id == "os_checkup":
        from sios.core.os_checkup import run_os_checkup

        data = run_os_checkup(base_dir=base, home_dir=home_dir)
        summary = str(data.get("headline") or data.get("summary") or "OS checkup complete.")
        return summary, data

    if cap_id == "power_startup":
        from sios.core.power_startup import get_power_startup_report

        data = get_power_startup_report(home_dir=home_dir)
        summary = str(data.get("headline") or data.get("summary") or "Power & startup report ready.")
        return summary, data

    if cap_id == "privacy_receipt":
        from sios.core.privacy_receipt import generate_privacy_receipt

        data = generate_privacy_receipt(base_dir=base, home_dir=home_dir)
        summary = str(data.get("headline") or data.get("summary") or "Privacy receipt verified.")
        return summary, data

    if cap_id == "device_helper":
        from sios.core.device_helper import get_connected_devices_summary

        data = get_connected_devices_summary()
        summary = str(data.get("summary") or "Connected devices summary ready.")
        return summary, data

    if cap_id == "live_explainer":
        from sios.core.live_explainer import explain_pc_now

        data = explain_pc_now(base_dir=base, home_dir=home_dir)
        summary = str(data.get("headline") or data.get("summary") or "Live PC summary ready.")
        return summary, data

    if cap_id == "everyday_calc":
        from sios.core.everyday_calc import evaluate_query

        q = _clean_calc_query(clause)
        data = evaluate_query(q, save_history=False, sios_home=base)
        summary = str(
            data.get("summary")
            or data.get("result")
            or data.get("error")
            or "Calculation evaluated."
        )
        return summary, data

    if cap_id == "quick_notes":
        from sios.core.quick_notes import list_notes

        data = list_notes(sios_home=base)
        open_n = int(data.get("open_count") or 0)
        pin_n = int(data.get("pinned_count") or 0)
        summary = str(data.get("summary") or f"You have {open_n} open {'note' if open_n == 1 else 'notes'} ({pin_n} pinned).")
        return summary, data

    if cap_id == "clipboard_vault":
        from sios.core.clipboard_vault import list_clipboard_items

        data = list_clipboard_items(base_dir=base)
        cnt = int(data.get("item_count") or len(data.get("items") or []))
        paused = bool(data.get("paused"))
        state_txt = "paused" if paused else "active"
        summary = str(data.get("summary") or f"Clipboard history is {state_txt} with {cnt} {'item' if cnt == 1 else 'items'}.")
        return summary, data

    if cap_id == "focus_status":
        from sios.core.focus_shield import get_focus_status

        data = get_focus_status(sios_home=base)
        summary = str(data.get("summary") or ("Focus session active." if data.get("active") else "No focus session is active."))
        return summary, data

    if cap_id == "duplicate_scan":
        from sios.core.duplicate_finder import scan_duplicates

        data = scan_duplicates(sios_home=base, home_dir=home_dir)
        summary = str(data.get("summary") or "Duplicate file scan complete.")
        return summary, data

    if cap_id == "rewind_timeline":
        return _run_rewind_timeline_step(clause, base, home_dir)

    if cap_id == "phrasebook":
        from sios.core.phrasebook import get_phrasebook

        data = get_phrasebook(base_dir=base)
        total = int(data.get("total_phrases") or 0)
        summary = f"Human Phrasebook ready with {total} offline plain-English phrases."
        return summary, data

    if cap_id == "file_recovery":
        return _run_file_recovery_step(clause, base, home_dir)

    if cap_id == "voice_comfort":
        return _run_voice_comfort_step(clause, base)

    if cap_id == "mode_bridge":
        from sios.core.mode_bridge import evaluate_struggle_assist, get_mode_state

        low = clause.lower()
        if any(k in low for k in ("stuck", "need a hand")):
            assist = evaluate_struggle_assist(sios_home=base)
            msg = (
                f"{assist['headline']} {assist['question']}"
                if assist.get("should_offer")
                else "Everything looks calm right now — no recent snags detected."
            )
            return {"status": "executed", "summary": msg, "data": assist}
        st = get_mode_state(sios_home=base)
        return {
            "status": "executed",
            "summary": f"Current mode: {st['label']} ({st['mode']}) — {st['description']}",
            "data": st,
        }

    if cap_id == "open_anything":
        from sios.core.open_anything_concierge import list_supported_formats, plan_open_anything

        m_file = re.search(
            r"([A-Za-z0-9_./~-]+\.(?:exe|msi|dmg|pkg|appimage|deb|rpm|flatpakref|zip|7z|tar\.gz|tgz|rar|pdf|docx|xlsx|pptx|mp4|mkv|iso))\b",
            clause,
            re.IGNORECASE,
        )
        if m_file:
            data = plan_open_anything(m_file.group(1))
        elif "dmg" in clause.lower():
            data = plan_open_anything("file.dmg")
        elif "appimage" in clause.lower():
            data = plan_open_anything("app.AppImage")
        elif "exe" in clause.lower():
            data = plan_open_anything("setup.exe")
        else:
            data = list_supported_formats()
        return str(data.get("plain_summary") or "Open Anything plan ready."), data

    if cap_id == "hardware_preflight":
        from sios.core.hardware_preflight import run_hardware_preflight

        data = run_hardware_preflight()
        return str(data.get("plain_summary") or "Hardware pre-flight complete."), data

    if cap_id == "self_repair":
        from sios.core.self_repair import diagnose_self_repair, preview_safe_repairs

        if re.search(r"\b(?:preview|fix|repair|recover)\b", clause, flags=re.IGNORECASE):
            data = preview_safe_repairs(sios_home=base)
            return str(data.get("plain_summary") or data.get("summary") or "Self-repair preview ready."), data
        data = diagnose_self_repair(sios_home=base)
        return str(data.get("plain_summary") or "Self-repair diagnostic complete."), data

    if cap_id == "personal_backup":
        from sios.core.personal_backup import (
            list_backups,
            preview_restore_backup,
            verify_backup_bundle,
        )

        m_ver = re.search(r"\bverify\s+backup\s+([A-Za-z0-9._-]+)", clause, flags=re.IGNORECASE)
        if m_ver:
            data = verify_backup_bundle(m_ver.group(1), sios_home=base)
            return str(data.get("plain_summary") or data.get("message") or "Backup verified."), data
        m_res = re.search(r"\brestore\s+backup\s+([A-Za-z0-9._-]+)", clause, flags=re.IGNORECASE)
        if m_res:
            data = preview_restore_backup(m_res.group(1), sios_home=base)
            return str(data.get("summary") or data.get("message") or "Backup restore preview ready."), data
        data = list_backups(sios_home=base)
        return str(data.get("plain_summary") or "Personal backups checked."), data

    if cap_id == "local_ai_advisor":
        from sios.core.local_ai_advisor import assess_local_ai_readiness, preview_model_profile

        m_prof = re.search(
            r"\bswitch\s+ai\s+profile\s+(?:to\s+)?([a-z0-9_-]+)\b",
            clause,
            flags=re.IGNORECASE,
        )
        if m_prof:
            data = preview_model_profile(m_prof.group(1), sios_home=base)
            return str(data.get("summary") or data.get("error") or "AI profile preview ready."), data
        data = assess_local_ai_readiness(sios_home=base)
        return str(data.get("plain_summary") or "Local AI readiness checked."), data

    if cap_id == "trust_center":
        from sios.core.trust_center import build_trust_proof, preview_lockdown

        if re.search(r"\boffline\s+lockdown\b", clause, flags=re.IGNORECASE):
            want_enable = not bool(re.search(r"\b(?:disable|off|turn\s+off|stop|exit)\b", clause, flags=re.IGNORECASE))
            data = preview_lockdown(enable=want_enable, sios_home=base)
            return str(data.get("summary") or "Offline Lockdown preview ready."), data
        data = build_trust_proof(sios_home=base)
        return str(data.get("plain_summary") or "Trust proof ready."), data

    if cap_id == "personal_recipes":
        from sios.core.personal_recipes import list_recipes, preview_recipe, run_recipe

        m_rec = re.search(
            r"\b(run|preview)\s+(?:personal\s+)?(?:recipe|workflow)\s+(.+)$",
            clause,
            flags=re.IGNORECASE,
        )
        if m_rec:
            verb = m_rec.group(1).lower()
            target = m_rec.group(2).strip(" ?.!\"'")
            if verb == "preview":
                data = preview_recipe(target, sios_home=base, home_dir=home_dir)
            else:
                data = run_recipe(target, sios_home=base, home_dir=home_dir)
            summary = str(data.get("plain_summary") or data.get("message") or "Personal recipe ready.")
            return summary, data
        data = list_recipes(sios_home=base)
        names = [str(r.get("name") or "") for r in (data.get("recipes") or [])[:5]]
        rc_n = int(data.get("count", 0) or 0)
        summary = f"You have {rc_n} personal {'recipe' if rc_n == 1 else 'recipes'}: " + ", ".join(names) + "."
        return summary, data

    ext = _run_extended_readonly_capability(cap_id, clause, base)
    if ext is not None:
        return ext

    return f"Unsupported capability '{cap_id}'.", {"ok": False, "error": "unsupported_capability"}


def _confirmation_preview(cap: dict[str, str], clause: str) -> dict[str, Any]:
    hint = cap["cli_hint"]
    summary = (
        f"{cap['label']} changes local state, so nothing was modified for '{clause}'. "
        "You can review and confirm this in Breath whenever you are ready."
    )
    return {
        "clause": clause,
        "capability": cap["id"],
        "label": cap["label"],
        "mode": "needs_confirmation",
        "status": "needs_confirmation",
        "executed": False,
        "mutated": False,
        "cli_hint": hint,
        "summary": summary,
        "data": {"read_only": True, "mutated": False, "needs_confirmation": True, "cli_hint": hint},
    }


def run_orchestrated_request(
    text: str,
    *,
    execute_readonly: bool = True,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
    max_steps: int = MAX_STEPS,
) -> dict[str, Any]:
    """Plan and safely execute a natural-language (single or compound) SiOS request."""
    raw = str(text or "").strip()
    if not raw:
        return {
            "ok": False,
            "error": "empty_request",
            "message": "Please describe what you want SiOS to check or do.",
            "steps": [],
            "step_count": 0,
            "executed_count": 0,
            "confirmation_needed_count": 0,
            "unmatched_count": 0,
            "distinct_capabilities": [],
            "combined_reply": "Please describe what you want SiOS to check or do.",
        }

    base = Path(sios_home).expanduser() if sios_home is not None else None
    clauses = split_compound_request(raw, max_steps=max_steps)

    steps: list[dict[str, Any]] = []
    executed_count = 0
    confirm_count = 0
    unmatched_count = 0
    distinct_caps: list[str] = []

    for idx, clause in enumerate(clauses, start=1):
        cap_id = match_clause(clause)
        if cap_id is None:
            unmatched_count += 1
            steps.append(
                {
                    "step": idx,
                    "clause": clause,
                    "capability": None,
                    "label": "Unmatched request",
                    "mode": "unknown",
                    "status": "unmatched",
                    "executed": False,
                    "mutated": False,
                    "summary": f"Could not match '{clause}' to a local SiOS capability.",
                    "data": {},
                }
            )
            continue

        if cap_id not in distinct_caps:
            distinct_caps.append(cap_id)

        cap = _CAP_BY_ID[cap_id]
        if cap["mode"] == "needs_confirmation":
            confirm_count += 1
            item = _confirmation_preview(cap, clause)
            item["step"] = idx
            steps.append(item)
            continue

        if not execute_readonly:
            steps.append(
                {
                    "step": idx,
                    "clause": clause,
                    "capability": cap_id,
                    "label": cap["label"],
                    "mode": "read_only",
                    "status": "planned",
                    "executed": False,
                    "mutated": False,
                    "summary": f"Planned read-only step: {cap['label']}.",
                    "data": {},
                }
            )
            continue

        try:
            summary, data = _run_readonly_capability(cap_id, clause, base, home_dir)
            executed_count += 1
            steps.append(
                {
                    "step": idx,
                    "clause": clause,
                    "capability": cap_id,
                    "label": cap["label"],
                    "mode": "read_only",
                    "status": "executed",
                    "executed": True,
                    "mutated": False,
                    "summary": summary,
                    "data": data,
                }
            )
        except Exception as exc:
            from sios.core.human_errors import record_friendly_error

            friendly = record_friendly_error(
                exc,
                context=cap_id,
                source="human_orchestrator",
                sios_home=base,
            )
            actions = friendly.get("suggested_actions") or []
            next_label = str(actions[0].get("label")) if actions else "Run a quick self-check"
            steps.append(
                {
                    "step": idx,
                    "clause": clause,
                    "capability": cap_id,
                    "label": cap["label"],
                    "mode": "read_only",
                    "status": "recovered_error",
                    "executed": False,
                    "mutated": False,
                    "summary": f"{friendly['human_message']} {friendly['why_it_happened']} Next step: {next_label}.",
                    "data": {"friendly_error": friendly},
                }
            )

    lines = [f"{s['step']}. {s['label']}: {s['summary']}" for s in steps]
    combined_reply = "\n".join(lines) if lines else "No matching steps found."

    if executed_count > 0:
        try:
            from sios.core.continuity_engine import record_activity_safe

            top_cap = distinct_caps[0] if distinct_caps else "orchestrator"
            record_activity_safe(
                "action",
                raw[:100],
                intent=str(top_cap),
                input_style="text",
                sios_home=sios_home,
            )
        except Exception:
            pass

    return {
        "ok": True,
        "request": raw,
        "steps": steps,
        "step_count": len(steps),
        "executed_count": executed_count,
        "confirmation_needed_count": confirm_count,
        "unmatched_count": unmatched_count,
        "distinct_capabilities": distinct_caps,
        "mutated": False,
        "combined_reply": combined_reply,
    }
