"""Out-of-band native GTK4 approval dialog for sensitive SiOS actions (ADR 0133).

Security invariants:
- Completely outside the browser / HTTP layer so no local script scraping
  127.0.0.1 can self-approve destructive actions.
- Uses a native GTK4 modal window (gi.repository.Gtk 4.0) in an isolated
  subprocess (no shell=True, no eval/exec, no sudo).
- Safe interactive TTY fallback ONLY when running directly on an interactive
  terminal without a graphical display.
- Strictly FAIL-CLOSED when neither an interactive GTK4 dialog nor an
  interactive human TTY is available.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import dataclass
from typing import Any

DEFAULT_DIALOG_TIMEOUT_SECONDS = 90.0


@dataclass(frozen=True)
class ApprovalDecision:
    approved: bool
    method: str
    reason: str


class ApprovalVerifier:
    """Protocol / base verifier for out-of-band human confirmation."""

    def verify(
        self,
        *,
        action: str,
        target: str,
        summary: str,
        challenge_id: str = "",
    ) -> ApprovalDecision:
        raise NotImplementedError


class StaticApprovalVerifier(ApprovalVerifier):
    """Deterministic verifier seam for automated tests (never used as production default)."""

    def __init__(self, *, approved: bool = False, reason: str = "") -> None:
        self.approved = bool(approved)
        self.reason = reason or ("approved by test verifier" if self.approved else "denied by test verifier")
        self.calls: list[dict[str, str]] = []

    def verify(
        self,
        *,
        action: str,
        target: str,
        summary: str,
        challenge_id: str = "",
    ) -> ApprovalDecision:
        self.calls.append(
            {
                "action": action,
                "target": target,
                "summary": summary,
                "challenge_id": challenge_id,
            }
        )
        return ApprovalDecision(
            approved=self.approved,
            method="static_test",
            reason=self.reason,
        )


def has_graphical_display() -> bool:
    """Return True if a Wayland or X11 display is configured."""
    return bool(os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"))


def has_gtk4() -> bool:
    """Return True if PyGObject GTK 4.0 bindings can be loaded."""
    try:
        import gi  # type: ignore[import-not-found]

        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk  # type: ignore[import-not-found] # noqa: F401

        return True
    except Exception:
        return False


def _is_interactive_tty() -> bool:
    try:
        return bool(
            sys.stdin is not None
            and sys.stdout is not None
            and sys.stdin.isatty()
            and sys.stdout.isatty()
        )
    except Exception:
        return False


def _prompt_tty(action: str, target: str, summary: str) -> ApprovalDecision:
    try:
        sys.stdout.write(
            "\n[SiOS Security Confirmation]\n"
            f"  Action : {action}\n"
            f"  Target : {target}\n"
            f"  Summary: {summary}\n"
            "Type APPROVE to confirm (anything else cancels): "
        )
        sys.stdout.flush()
        line = sys.stdin.readline()
    except OSError as exc:
        return ApprovalDecision(False, "tty_error", f"TTY confirmation failed: {exc}")
    if (line or "").strip() == "APPROVE":
        return ApprovalDecision(True, "tty", "Approved interactively on controlling TTY.")
    return ApprovalDecision(False, "tty_denied", "Canceled on controlling TTY.")


def run_gtk4_modal_dialog(*, action: str, target: str, summary: str) -> int:
    """Display a real modal GTK4 confirmation window. Returns 0 on Approve, 1 on Cancel/close."""
    import gi  # type: ignore[import-not-found]

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk  # type: ignore[import-not-found]

    result = {"approved": False}

    def _on_activate(app: Any) -> None:
        win = Gtk.ApplicationWindow(application=app)
        win.set_title("SiOS Security Confirmation")
        win.set_default_size(460, 230)
        win.set_resizable(False)
        win.set_modal(True)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(18)
        box.set_margin_bottom(18)
        box.set_margin_start(18)
        box.set_margin_end(18)

        title = Gtk.Label(label="Confirm sensitive SiOS action")
        title.set_xalign(0.0)
        title.set_wrap(True)
        box.append(title)

        details = Gtk.Label(
            label=(
                f"Action: {action}\n"
                f"Target: {target}\n\n"
                f"{summary or 'This action changes local SiOS state.'}"
            )
        )
        details.set_xalign(0.0)
        details.set_wrap(True)
        box.append(details)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        btn_row.set_halign(Gtk.Align.END)

        cancel_btn = Gtk.Button(label="Cancel")
        approve_btn = Gtk.Button(label="Approve")
        approve_btn.add_css_class("destructive-action")

        def _on_cancel(_btn: Any) -> None:
            result["approved"] = False
            win.close()

        def _on_approve(_btn: Any) -> None:
            result["approved"] = True
            win.close()

        cancel_btn.connect("clicked", _on_cancel)
        approve_btn.connect("clicked", _on_approve)

        btn_row.append(cancel_btn)
        btn_row.append(approve_btn)
        box.append(btn_row)

        win.set_child(box)
        win.set_default_widget(cancel_btn)
        win.present()

    app = Gtk.Application(application_id="org.sios.ApprovalDialog")
    app.connect("activate", _on_activate)
    app.run([])
    return 0 if result["approved"] else 1


class NativeApprovalVerifier(ApprovalVerifier):
    """Out-of-band native GTK4 verifier with interactive TTY fallback and fail-closed default."""

    def __init__(
        self,
        *,
        timeout_seconds: float = DEFAULT_DIALOG_TIMEOUT_SECONDS,
        allow_tty_fallback: bool = True,
    ) -> None:
        self.timeout_seconds = max(5.0, float(timeout_seconds))
        self.allow_tty_fallback = bool(allow_tty_fallback)

    def _run_gtk4_subprocess(self, action: str, target: str, summary: str) -> ApprovalDecision:
        cmd = [
            sys.executable,
            "-m",
            "sios.ui.approval_dialog",
            "--action",
            action,
            "--target",
            target,
            "--summary",
            summary,
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return ApprovalDecision(False, "gtk4_timeout", "Native GTK4 approval dialog timed out (fail-closed).")
        except OSError as exc:
            return ApprovalDecision(False, "gtk4_error", f"Could not launch native GTK4 approval dialog: {exc}")
        if proc.returncode == 0:
            return ApprovalDecision(True, "gtk4", "Approved via native GTK4 dialog.")
        return ApprovalDecision(False, "gtk4_denied", "Canceled or closed in native GTK4 dialog.")

    def verify(
        self,
        *,
        action: str,
        target: str,
        summary: str,
        challenge_id: str = "",
    ) -> ApprovalDecision:
        del challenge_id
        if has_graphical_display() and has_gtk4():
            return self._run_gtk4_subprocess(action, target, summary)
        if self.allow_tty_fallback and _is_interactive_tty():
            return _prompt_tty(action, target, summary)
        return ApprovalDecision(
            approved=False,
            method="fail_closed",
            reason="Out-of-band human confirmation unavailable (no interactive GTK4 dialog or TTY); failing closed.",
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SiOS Native GTK4 Security Confirmation Dialog")
    parser.add_argument("--action", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--summary", default="")
    args = parser.parse_args(argv)
    if not has_graphical_display() or not has_gtk4():
        sys.stderr.write("GTK4 graphical display unavailable; failing closed.\n")
        return 1
    return run_gtk4_modal_dialog(
        action=str(args.action),
        target=str(args.target),
        summary=str(args.summary),
    )


if __name__ == "__main__":
    raise SystemExit(main())
