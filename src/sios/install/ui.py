"""Simple one-question installer UI (text now, structured for GUI reuse later)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Callable

ONE_QUESTION = "How would you like to install SiOS?"


@dataclass
class InstallerChoice:
    key: str
    id: str  # "alongside" | "replace"
    label: str
    description: str


@dataclass
class InstallerScreen:
    title: str
    question: str
    choices: list[InstallerChoice]
    replace_warning: str
    default_choice: None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_installer_screen() -> InstallerScreen:
    return InstallerScreen(
        title="Welcome to SiOS",
        question=ONE_QUESTION,
        choices=[
            InstallerChoice(
                key="1",
                id="alongside",
                label="Install alongside your current system",
                description=(
                    "Keeps your current OS and all your files. "
                    "When your PC turns on, you'll see a simple menu: SiOS, or Your old OS."
                ),
            ),
            InstallerChoice(
                key="2",
                id="replace",
                label="Replace everything with SiOS only",
                description="Uses the whole disk for SiOS. Your current OS and files on this disk will be erased.",
            ),
        ],
        replace_warning=(
            "Warning: this will erase everything on the target disk and cannot be undone. "
            "Type YES to continue, or anything else to cancel."
        ),
    )


def format_screen(screen: InstallerScreen) -> str:
    lines = [
        screen.title,
        "=" * len(screen.title),
        "",
        screen.question,
        "",
    ]
    for c in screen.choices:
        lines.append(f"  [{c.key}] {c.label}")
        lines.append(f"      {c.description}")
    return "\n".join(lines)


def run_text_installer(
    *,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> tuple[str | None, bool]:
    """Ask the single install question and return (mode, confirm_replace)."""
    screen = build_installer_screen()
    output_fn(format_screen(screen))
    raw = input_fn("\nChoose 1 or 2: ").strip().lower()
    if raw in {"1", "alongside", "dual", "dual-boot"}:
        return "alongside", False
    if raw in {"2", "replace"}:
        output_fn("\n" + screen.replace_warning)
        confirm = input_fn("Confirm erase (type YES): ").strip()
        if confirm == "YES":
            return "replace", True
        output_fn("Cancelled. Nothing was changed.")
        return None, False
    output_fn("No valid choice made. Nothing was changed.")
    return None, False


def format_plain_plan_preview(plan: Any, prechecks: dict[str, Any] | None = None) -> str:
    """Format a SmartPlan in plain words for the installer preview."""
    from sios.install.planner import format_plan_plain_words
    return format_plan_plain_words(plan, prechecks=prechecks)
