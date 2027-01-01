"""Screen-aware 'Need a hand?' observer and intent inferrer (ADR 0026 + ADR 0037).

Reads the focused window title, app_id, and AT-SPI accessibility labels under
labwc/Wayland (wlr-foreign-toplevel via lswt/wlrctl) with an X11 fallback.
Optional OCR fallback is strictly opt-in (off by default) and runs in-memory only.

Strict privacy guarantees:
- 100% local, strictly in-memory rolling window (default: max 20 items, 120 s).
- Never persisted to disk, never sent to Ants or any network endpoint.
- Password/sensitive titles, AT-SPI password roles, and OCR lines are scrubbed immediately.
- Instant off switch (enabled=False) and full suppression during games/calls/fullscreen/typing/DND.
"""

from __future__ import annotations

import os
import re
import shutil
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
    backend: str = "none"  # wlr-foreign-toplevel | x11 | at-spi | ocr-opt-in | mock | none
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ScreenOffer:
    pill_text: str  # Always "Need a hand?" for ScreenOffer backward compat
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
    import subprocess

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
        rc, wid = _run_quick(["xdotool", "getwindowfocus"])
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


def _read_atspi_labels_pyatspi(max_labels: int) -> list[str] | None:
    try:
        import pyatspi  # type: ignore
    except ImportError:
        return None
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


def _read_atspi_labels_gi(max_labels: int) -> list[str]:
    """Read labels of the active window through the GObject AT-SPI bindings (gir1.2-atspi-2.0)."""
    try:
        import gi  # type: ignore

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi  # type: ignore
    except Exception:
        return []
    labels: list[str] = []
    try:
        Atspi.init()
        desktop = Atspi.get_desktop(0)
        windows: list[Any] = []
        for i in range(desktop.get_child_count()):
            app = desktop.get_child_at_index(i)
            if app is None:
                continue
            for j in range(app.get_child_count()):
                win = app.get_child_at_index(j)
                if win is not None:
                    windows.append(win)
        active = []
        for win in windows:
            try:
                if win.get_state_set().contains(Atspi.StateType.ACTIVE):
                    active.append(win)
            except Exception:
                continue
        # Without a window manager nothing is marked ACTIVE: fall back to the
        # window that currently holds keyboard focus, else a single visible window.
        if not active:
            for win in windows:
                try:
                    if win.get_state_set().contains(Atspi.StateType.FOCUSED):
                        active.append(win)
                except Exception:
                    continue
        if not active and len(windows) == 1:
            active = windows
        for win in active:
            stack = [win]
            visited = 0
            while stack and len(labels) < max_labels and visited < 400:
                node = stack.pop()
                visited += 1
                try:
                    role = node.get_role_name() or ""
                    if "password" in role.lower():
                        continue
                    name = _scrub_text(node.get_name() or "")
                    if name and name != "[redacted]" and name not in labels:
                        labels.append(name)
                    count = node.get_child_count()
                    for k in range(min(count, 40) - 1, -1, -1):
                        child = node.get_child_at_index(k)
                        if child is not None:
                            stack.append(child)
                except Exception:
                    continue
            if labels:
                return labels
    except Exception:
        return []
    return labels


def read_atspi_labels(max_labels: int = 15) -> list[str]:
    """Read short non-sensitive labels from the focused window via AT-SPI.

    Uses pyatspi when installed, otherwise the GObject introspection bindings
    (gi.repository.Atspi). Returns [] when neither is available.
    """
    labels = _read_atspi_labels_pyatspi(max_labels)
    if labels is None:
        labels = _read_atspi_labels_gi(max_labels)
    return labels[:max_labels]


def read_ocr_labels(
    *,
    enabled: bool = False,
    image_bytes: bytes | None = None,
    max_labels: int = 10,
) -> list[str]:
    import subprocess

    """Opt-in, strictly in-memory OCR fallback (off by default, never writes to disk)."""
    if not enabled or not image_bytes:
        return []
    if not shutil.which("tesseract"):
        return []
    try:
        proc = subprocess.run(
            ["tesseract", "stdin", "stdout", "--psm", "6"],
            input=image_bytes,
            capture_output=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode != 0:
            return []
        text = proc.stdout.decode("utf-8", errors="ignore")
    except (OSError, subprocess.TimeoutExpired):
        return []
    labels: list[str] = []
    for raw in text.splitlines():
        cleaned = _scrub_text(raw)
        if cleaned and cleaned != "[redacted]" and cleaned not in labels:
            labels.append(cleaned)
            if len(labels) >= max_labels:
                break
    return labels


class ScreenObserver:
    """Privacy-first local screen observer with an in-memory rolling window and off switch."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        ocr_fallback_enabled: bool = False,
        max_items: int = 20,
        max_age_s: float = 120.0,
        provider: Callable[[], FocusedWindow | None] | None = None,
    ) -> None:
        self.enabled = enabled
        self.ocr_fallback_enabled = ocr_fallback_enabled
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

    blob = f"{window.app_id} {window.title} {' '.join(window.a11y_labels)}".lower()

    # 1. Wine / Windows executable error dialog
    if ("wine" in blob or ".exe" in blob or ".msi" in blob) and any(
        k in blob for k in ("error", "failed", "missing dll", "cannot", "unable", "crash")
    ):
        m = re.search(r"([\w.-]+\.(?:exe|msi))", f"{window.title} {' '.join(window.a11y_labels)}", re.I)
        target = m.group(1) if m else "this Windows app"
        phrase = f"Open {target} cleanly in an isolated SiOS compatibility prefix"
        return ScreenOffer(
            pill_text="Need a hand?",
            intent_phrase=phrase,
            confirm_question=f"{phrase}, is this what you wanted to do?",
            goal_prompt=f"open {target}",
            plan_steps=[
                f"Inspect {target} and detect any missing Windows runtime/DLLs",
                "Create a clean per-app compatibility prefix (no Wine config needed)",
                f"Launch {target} with one-click undo",
            ],
            source_app_id=window.app_id,
        )

    # 2. Sound settings with Dummy Output / Muted
    if any(k in blob for k in ("sound", "audio", "pavucontrol", "volume")) and any(
        k in blob for k in ("dummy output", "muted", "no output", "not working")
    ):
        phrase = "Fix your audio output and unmute sound"
        return ScreenOffer(
            pill_text="Need a hand?",
            intent_phrase=phrase,
            confirm_question=f"{phrase}, is this what you wanted to do?",
            goal_prompt="fix my sound",
            plan_steps=[
                "Inspect active audio sinks and unmute default output",
                "Switch away from Dummy Output if a real device is available",
                "Verify sound playback with undo saved",
            ],
            source_app_id=window.app_id,
        )

    # 3. Display scaling / resolution settings
    if any(k in blob for k in ("display", "monitor", "screen", "resolution", "scale", "hidpi")) and any(
        k in blob for k in ("scale", "100%", "125%", "150%", "resolution", "too small", "zoom")
    ):
        phrase = "Adjust display scaling so text and apps are easier to read"
        return ScreenOffer(
            pill_text="Need a hand?",
            intent_phrase=phrase,
            confirm_question=f"{phrase}, is this what you wanted to do?",
            goal_prompt="change display scale to 125%",
            plan_steps=[
                "Detect current display scale",
                "Apply comfortable HiDPI scaling (e.g. 125%)",
                "Keep one-click undo if you prefer the previous size",
            ],
            source_app_id=window.app_id,
        )

    # 4. Bluetooth headphones / pairing struggle
    if "bluetooth" in blob and any(
        k in blob for k in ("headphone", "earbud", "airpod", "pair", "failed", "not connected", "connecting")
    ):
        phrase = "Turn on Bluetooth and connect your headphones"
        return ScreenOffer(
            pill_text="Need a hand?",
            intent_phrase=phrase,
            confirm_question=f"{phrase}, is this what you wanted to do?",
            goal_prompt="connect bluetooth headphones",
            plan_steps=[
                "Power on Bluetooth adapter",
                "Scan and pair/connect your headphones",
                "Route audio output to the headphones with undo saved",
            ],
            source_app_id=window.app_id,
        )

    # 5. Default browser settings
    if any(k in blob for k in ("default app", "default browser", "web browser", "preferred applications")):
        phrase = "Change your default web browser"
        return ScreenOffer(
            pill_text="Need a hand?",
            intent_phrase=phrase,
            confirm_question=f"{phrase}, is this what you wanted to do?",
            goal_prompt="change default browser",
            plan_steps=[
                "Check installed web browsers",
                "Set your chosen browser as the system default",
                "Save an undo entry so you can switch back anytime",
            ],
            source_app_id=window.app_id,
        )

    # 6. File manager empty search / looking for downloaded file
    if any(k in blob for k in ("downloads", "files", "file manager")) and any(
        k in blob for k in ("no files found", "no results", "0 items", "search")
    ):
        phrase = "Find your recently downloaded file"
        return ScreenOffer(
            pill_text="Need a hand?",
            intent_phrase=phrase,
            confirm_question=f"{phrase}, is this what you wanted to do?",
            goal_prompt="find my downloaded file",
            plan_steps=[
                "Search Downloads and user folders for recent files",
                "Show the matching file and offer to open it directly",
            ],
            source_app_id=window.app_id,
        )

    # 7. Network / Wi-Fi error
    if any(k in blob for k in ("wi-fi", "wifi", "network", "nm-connection")) and any(
        k in blob for k in ("disconnected", "failed", "no internet", "cannot connect")
    ):
        phrase = "Reconnect your Wi-Fi and check internet access"
        return ScreenOffer(
            pill_text="Need a hand?",
            intent_phrase=phrase,
            confirm_question=f"{phrase}, is this what you wanted to do?",
            goal_prompt="fix my wifi connection",
            plan_steps=[
                "Enable Wi-Fi radio and check available networks",
                "Reconnect to your saved network with undo logged",
            ],
            source_app_id=window.app_id,
        )

    # 8. Repeated settings wandering across distinct settings windows in rolling history
    if history and len(history) >= 4:
        settings_wins = [w for w in history if "settings" in w.title.lower() or "control" in w.app_id.lower()]
        distinct_titles = {w.title.lower() for w in settings_wins}
        if len(distinct_titles) >= 3:
            phrase = "Find and change the system setting you're looking for"
            return ScreenOffer(
                pill_text="Need a hand?",
                intent_phrase=phrase,
                confirm_question=f"{phrase}, is this what you wanted to do?",
                goal_prompt="help me change a system setting",
                plan_steps=[
                    "Tell me the setting in plain words",
                    "Apply it safely with one-click undo",
                ],
                source_app_id=window.app_id,
            )

    return None
