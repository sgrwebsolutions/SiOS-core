"""Screen-aware 'Need a hand?' observer and intent inferrer (ADR 0026).

Reads the focused window title, app_id, and AT-SPI accessibility labels under
labwc/Wayland (wlr-foreign-toplevel via lswt/wlrctl) with an X11 fallback.

Strict privacy guarantees:
- 100% local, strictly in-memory rolling window (default: max 20 items, 120 s).
- Never persisted to disk, never sent to Ants or any network endpoint.
- Password/sensitive titles & AT-SPI password roles are scrubbed immediately.
- Instant off switch (enabled=False) and full suppression during games/calls/fullscreen.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from sios.helper.detector import SuppressionContext

_SENSITIVE_RE = re.compile(
    r"(password|passphrase|pin code|2fa|otp|secret|private key|credit card|bank|incognito|inprivate)",
    re.I,
)


@dataclass
class FocusedWindow:
    title: str
    app_id: str = ""
    a11y_labels: list[str] = field(default_factory=list)
    backend: str = "none"  # wlr-foreign-toplevel | x11 | at-spi | mock | none
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ScreenOffer:
    pill_text: str  # Always "Need a hand?"
    intent_phrase: str
    confirm_question: str  # "<intent_phrase>, is this what you wanted to do?"
    goal_prompt: str
    plan_steps: list[str]
    source_app_id: str = ""
    undoable: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _scrub_text(text: str) -> str:
    if not text:
        return ""
    if _SENSITIVE_RE.search(text):
        return "[redacted]"
    return text.strip()[:200]


def _run_quick(cmd: list[str], timeout: float = 2.0) -> tuple[int, str]:
    if not shutil.which(cmd[0]):
        return 127, ""
    try:
        p = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""


def read_focused_window_wayland() -> FocusedWindow | None:
    """Read focused toplevel under labwc/Wayland using wlr-foreign-toplevel tools (lswt/wlrctl)."""
    if not os.environ.get("WAYLAND_DISPLAY"):
        return None
    # Try lswt (prints focused toplevels via wlr-foreign-toplevel-management)
    rc, out = _run_quick(["lswt", "-c", "a,t,s"])
    if rc == 0 and out:
        for line in out.splitlines():
            parts = [p.strip() for p in line.split("\t")]
            if len(parts) >= 3 and "activated" in parts[2].lower():
                return FocusedWindow(
                    app_id=_scrub_text(parts[0]),
                    title=_scrub_text(parts[1]),
                    backend="wlr-foreign-toplevel",
                )
    # Try wlrctl toplevel list
    rc2, out2 = _run_quick(["wlrctl", "toplevel", "list", "state:focused"])
    if rc2 == 0 and out2:
        first = out2.splitlines()[0]
        if ":" in first:
            app_id, title = first.split(":", 1)
            return FocusedWindow(
                app_id=_scrub_text(app_id),
                title=_scrub_text(title),
                backend="wlr-foreign-toplevel",
            )
    return None


def read_focused_window_x11() -> FocusedWindow | None:
    """X11 fallback using xdotool + xprop."""
    if not os.environ.get("DISPLAY"):
        return None
    rc, wid = _run_quick(["xdotool", "getactivewindow"])
    if rc != 0 or not wid:
        return None
    _, title = _run_quick(["xdotool", "getwindowname", wid])
    _, wm_class = _run_quick(["xprop", "-id", wid, "WM_CLASS"])
    app_id = ""
    if "=" in wm_class:
        tokens = re.findall(r'"([^"]+)"', wm_class.split("=", 1)[1])
        if tokens:
            app_id = tokens[-1]
    return FocusedWindow(
        title=_scrub_text(title),
        app_id=_scrub_text(app_id),
        backend="x11",
    )


def read_atspi_labels(max_labels: int = 15) -> list[str]:
    """Read short non-sensitive labels from the focused window via AT-SPI when pyatspi is available."""
    try:
        import pyatspi  # type: ignore
    except ImportError:
        return []
    labels: list[str] = []
    try:
        desktop = pyatspi.Registry.getDesktop(0)
        for app in desktop:
            if app is None:
                continue
            for win in app:
                if win is None:
                    continue
                try:
                    state = win.getState()
                    if not state.contains(pyatspi.STATE_ACTIVE):
                        continue
                except Exception:
                    continue
                stack = [win]
                while stack and len(labels) < max_labels:
                    node = stack.pop()
                    try:
                        role = node.getRoleName()
                        if "password" in role.lower():
                            continue
                        name = _scrub_text(getattr(node, "name", "") or "")
                        if name and name != "[redacted]" and name not in labels:
                            labels.append(name)
                        for i in range(min(node.childCount, 20)):
                            child = node.getChildAtIndex(i)
                            if child is not None:
                                stack.append(child)
                    except Exception:
                        continue
                if labels:
                    return labels
    except Exception:
        return []
    return labels


class ScreenObserver:
    """Privacy-first local screen observer with an in-memory rolling window and off switch."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        max_items: int = 20,
        max_age_s: float = 120.0,
        provider: Callable[[], FocusedWindow | None] | None = None,
    ) -> None:
        self.enabled = enabled
        self.max_items = max_items
        self.max_age_s = max_age_s
        self._provider = provider
        self._window: deque[FocusedWindow] = deque(maxlen=max_items)

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        if not self.enabled:
            self._window.clear()

    def _prune(self, now: float) -> None:
        while self._window and (now - self._window[0].timestamp) > self.max_age_s:
            self._window.popleft()

    def history(self, now: float | None = None) -> list[FocusedWindow]:
        if not self.enabled:
            return []
        self._prune(now if now is not None else time.time())
        return list(self._window)

    def sample(self) -> FocusedWindow | None:
        if not self.enabled:
            return None
        win = self._provider() if self._provider else (read_focused_window_wayland() or read_focused_window_x11())
        if win is None:
            return None
        # Scrub any sensitive content before placing in rolling window
        scrubbed = FocusedWindow(
            title=_scrub_text(win.title),
            app_id=_scrub_text(win.app_id),
            a11y_labels=[_scrub_text(l) for l in win.a11y_labels if _scrub_text(l) and _scrub_text(l) != "[redacted]"][:15],
            backend=win.backend,
            timestamp=win.timestamp,
        )
        if not scrubbed.a11y_labels and self._provider is None:
            scrubbed.a11y_labels = read_atspi_labels()
        self._prune(scrubbed.timestamp)
        self._window.append(scrubbed)
        return scrubbed

    def evaluate(
        self,
        *,
        suppression: SuppressionContext | None = None,
    ) -> ScreenOffer | None:
        if not self.enabled:
            return None
        if suppression and suppression.blocked_reason() is not None:
            return None
        win = self.sample()
        if win is None:
            return None
        return infer_screen_assistance(win, self.history(win.timestamp), suppression=suppression, enabled=self.enabled)


def infer_screen_assistance(
    window: FocusedWindow,
    history: list[FocusedWindow] | None = None,
    *,
    suppression: SuppressionContext | None = None,
    enabled: bool = True,
) -> ScreenOffer | None:
    """Infer what the user is trying to do from the focused window + AT-SPI tree."""
    if not enabled:
        return None
    if suppression and suppression.blocked_reason() is not None:
        return None
    if window.title == "[redacted]":
        return None

    blob = " ".join([window.app_id, window.title, *window.a11y_labels]).lower()

    # 1. Windows .exe / .msi / Wine error dialog
    m_exe = re.search(r"([\w.-]+\.(?:exe|msi))", blob, re.I)
    if ("wine" in blob or m_exe) and any(k in blob for k in ("error", "missing", "dll", "failed", "cannot", "crash")):
        app_name = m_exe.group(1) if m_exe else "this Windows app"
        intent = f"Run {app_name} properly on SiOS"
        return ScreenOffer(
            pill_text="Need a hand?",
            intent_phrase=intent,
            confirm_question=f"{intent}, is this what you wanted to do?",
            goal_prompt=f"open {app_name}",
            plan_steps=[
                f"Check if {app_name} has a native Linux version first",
                f"Set up a clean isolated Wine prefix and detect missing runtime DLLs for {app_name}",
                f"Launch {app_name} with full undo support",
            ],
            source_app_id=window.app_id,
        )

    # 2. Sound / Audio struggle
    if any(k in blob for k in ("pavucontrol", "sound settings", "audio settings", "volume control")) and any(
        k in blob for k in ("muted", "no output", "dummy output", "failed", "hdmi", "no sound")
    ):
        intent = "Fix your sound output"
        return ScreenOffer(
            pill_text="Need a hand?",
            intent_phrase=intent,
            confirm_question=f"{intent}, is this what you wanted to do?",
            goal_prompt="fix my sound",
            plan_steps=[
                "Check audio firmware and PipeWire/PulseAudio service",
                "Select the right output device and unmute at comfortable volume",
                "Verify audio playback works",
            ],
            source_app_id=window.app_id,
        )

    # 3. Printer setup / printing error
    if any(k in blob for k in ("printer", "cups", "print settings")) and any(
        k in blob for k in ("no printer", "not found", "driver", "failed", "stopped", "offline")
    ):
        intent = "Set up your printer"
        return ScreenOffer(
            pill_text="Need a hand?",
            intent_phrase=intent,
            confirm_question=f"{intent}, is this what you wanted to do?",
            goal_prompt="fix my printer",
            plan_steps=[
                "Install driverless IPP Everywhere + Foomatic printer support",
                "Start the CUPS printing service and discover local/network printers",
            ],
            source_app_id=window.app_id,
        )

    # 4. File manager / archive error on .dmg, .AppImage, .apk, .deb, .rpm
    m_pkg = re.search(r"([\w.-]+\.(?:dmg|appimage|apk|deb|rpm|jar|flatpakref))", blob, re.I)
    if m_pkg and any(k in blob for k in ("cannot open", "error", "unknown", "no application", "permission denied", "fuse")):
        fname = m_pkg.group(1)
        intent = f"Open {fname}"
        return ScreenOffer(
            pill_text="Need a hand?",
            intent_phrase=intent,
            confirm_question=f"{intent}, is this what you wanted to do?",
            goal_prompt=f"open {fname}",
            plan_steps=[
                f"Inspect {fname} and choose the safest Linux-native or compatibility handler",
                f"Run or install {fname} automatically with journal undo",
            ],
            source_app_id=window.app_id,
        )

    # 5. Terminal command failure
    if any(k in window.app_id.lower() for k in ("foot", "alacritty", "terminal", "xterm", "kitty", "wezterm")) and any(
        k in blob for k in ("command not found", "permission denied", "no such file", "unable to locate package")
    ):
        intent = "Fix that failed command or install the missing tool"
        return ScreenOffer(
            pill_text="Need a hand?",
            intent_phrase=intent,
            confirm_question=f"{intent}, is this what you wanted to do?",
            goal_prompt="fix failed terminal command",
            plan_steps=[
                "Identify the missing package or permission issue",
                "Install the required tool cleanly under the undo journal",
            ],
            source_app_id=window.app_id,
        )

    # 6. Repeated wandering across settings windows in rolling history
    if history and len(history) >= 4:
        settings_titles = {
            h.title for h in history if any(k in (h.app_id + " " + h.title).lower() for k in ("settings", "control", "config", "driver"))
        }
        if len(settings_titles) >= 3:
            intent = "Find the right setting or install a missing driver"
            return ScreenOffer(
                pill_text="Need a hand?",
                intent_phrase=intent,
                confirm_question=f"{intent}, is this what you wanted to do?",
                goal_prompt="scan hardware drivers and settings",
                plan_steps=[
                    "Scan for missing hardware drivers or misconfigured audio/network/printer settings",
                    "Offer a one-click reversible fix",
                ],
                source_app_id=window.app_id,
            )

    return None
