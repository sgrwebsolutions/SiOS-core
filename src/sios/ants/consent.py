"""First-boot Hive consent screen (CLI now, structured for a GUI later).

No dark patterns: equal-weight choices, nothing preselected, a real scrubbed
example packet on demand, and "decide later" asks at most once after 7 days.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Callable

from sios.ants import settings
from sios.ants.packet import make_packet
from sios.ants.scrub import scrub_value
from sios.ants.signing import Signer


@dataclass
class ConsentChoice:
    key: str
    id: str
    label: str
    description: str


@dataclass
class ConsentScreen:
    version: str
    title: str
    body: str
    footer: str
    choices: list[ConsentChoice]
    default_choice: None = None  # Never preselect a choice.

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_screen() -> ConsentScreen:
    return ConsentScreen(
        version=settings.CONSENT_VERSION,
        title="Join the Ants? 🐜",
        body=(
            "Every SiOS learns from the others, like ants building one colony.\n"
            "Only tested fixes are shared, never your files, chats or anything personal.\n"
            "Every fix is checked by many computers before anyone uses it, which we call proof of verification."
        ),
        footer="You can change this anytime (sios ants level full | receive | off).",
        choices=[
            ConsentChoice("1", "full", "🐜 Full ant", "Receive tested fixes, check others' fixes, and share yours."),
            ConsentChoice("2", "receive", "🍯 Just receive", "Get tested fixes only; share and publish nothing."),
            ConsentChoice("3", "off", "🔒 Off", "Stay completely private and offline."),
            ConsentChoice("4", "later", "   Decide later", "Keep it off for now; ask once more in a week, then never again."),
            ConsentChoice("s", "inspect", "   See exactly what's shared", "Inspect a real scrubbed example packet before deciding."),
        ],
    )


def example_packet() -> dict[str, Any]:
    """A real, scrubbed example packet so users can see what leaves their computer."""
    sample_body = {
        "kind": "skill",
        "title": "Tidy display names faster",
        "files": {
            "src/sios/lab/workload.py": (
                "def normalize_name(name: str) -> str:\n"
                "    return ' '.join(part.capitalize() for part in name.split())\n"
            )
        },
        "scores": {"workload_before": 0.45, "workload_after": 0.98, "scoreboard_before": 1.0, "scoreboard_after": 1.0},
        "failures": [],
    }
    clean_body, _ = scrub_value(sample_body)
    return make_packet(Signer.generate(), "improvement", settings.hardware_class(), clean_body)


def format_example_packet(packet: dict[str, Any] | None = None) -> str:
    p = packet or example_packet()
    lines = [
        "Example of what a Full ant shares (never your files, chats, name or IP):",
        f"  Type:           {p['type']} ({p['body'].get('kind', '')})",
        f"  Hardware class: {p['tier']} (coarse bucket only: weak / mid / strong)",
        f"  Date:           {p['time']} (day only, no exact clock time)",
        f"  Anonymous id:   {p['author_id']} (random signing key, not linked to you)",
        f"  Title:          {p['body'].get('title', '')}",
        f"  Files touched:  {', '.join((p['body'].get('files') or {}).keys())}",
        "  Raw JSON:",
        json.dumps(p, indent=2, sort_keys=True, ensure_ascii=False),
    ]
    return "\n".join(lines)


def render_screen(screen: ConsentScreen | None = None) -> str:
    sc = screen or build_screen()
    lines = [sc.title, "", sc.body, ""]
    for c in sc.choices:
        lines.append(f"  [{c.key}] {c.label:<16} — {c.description}")
    lines.extend(["", sc.footer])
    return "\n".join(lines)


def apply_choice(choice: str, *, now: datetime | None = None) -> tuple[bool, str]:
    """Apply a user choice ('1'|'full', '2'|'receive', '3'|'off', '4'|'later')."""
    key = (choice or "").strip().lower()
    mapping = {
        "1": "full",
        "full": "full",
        "full bee": "full",
        "full ant": "full",
        "2": "receive",
        "receive": "receive",
        "just receive": "receive",
        "3": "off",
        "off": "off",
        "4": "later",
        "later": "later",
        "decide later": "later",
    }
    action = mapping.get(key)
    if action is None:
        return False, "Please pick 1 (Full ant), 2 (Just receive), 3 (Off), 4 (Decide later), or s (See what's shared)."
    if action == "later":
        return True, settings.record_decide_later(now=now)
    return settings.set_level(action, confirm=True, now=now)


def run_interactive(
    *,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print,
    now: datetime | None = None,
) -> str:
    """Run the interactive consent prompt. Nothing is preselected."""
    print_fn(render_screen())
    while True:
        try:
            raw = input_fn("Choose [1 / 2 / 3 / 4 / s]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            msg = settings.record_decide_later(now=now)
            print_fn(msg)
            return msg
        if raw in {"s", "see", "example", "preview"}:
            print_fn("")
            print_fn(format_example_packet())
            print_fn("")
            continue
        ok, msg = apply_choice(raw, now=now)
        print_fn(msg)
        if ok:
            return msg
