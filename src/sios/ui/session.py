"""Crash-safe SiOS graphical session supervisor with guaranteed TTY chat fallback."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


@dataclass
class SessionDecision:
    mode: str  # "ui_exited_clean" | "fallback_tty_chat"
    crashes: int
    reason: str


def run_session_supervisor(
    launch_ui: Callable[[], int],
    launch_fallback: Callable[[], int],
    *,
    max_crashes: int = 3,
    window_s: float = 60.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> SessionDecision:
    """Run the graphical UI, auto-restarting on crash; drop to plain TTY chat if it keeps crashing."""
    crash_times: list[float] = []
    while True:
        rc = int(launch_ui())
        if rc == 0:
            return SessionDecision(mode="ui_exited_clean", crashes=len(crash_times), reason="clean_exit")

        now = clock()
        crash_times = [t for t in crash_times if (now - t) <= window_s]
        crash_times.append(now)

        if len(crash_times) >= max_crashes:
            launch_fallback()
            return SessionDecision(
                mode="fallback_tty_chat",
                crashes=len(crash_times),
                reason=f"ui_crashed_{len(crash_times)}_times_in_{int(window_s)}s",
            )
        sleep(0.5)


def ensure_labwc_config(config_dir: Path | None = None) -> Path:
    """Write a minimal labwc rc.xml binding Super+Space to 'sios ui --summon' if absent."""
    from sios.ui.command_overlay import build_labwc_rc_xml

    target_dir = config_dir if config_dir is not None else (Path.home() / ".config" / "labwc")
    target_dir.mkdir(parents=True, exist_ok=True)
    rc_path = target_dir / "rc.xml"
    if not rc_path.is_file():
        rc_path.write_text(build_labwc_rc_xml(), encoding="utf-8")
    return rc_path


def default_ui_command() -> list[str]:
    """Build the labwc + sios ui launch command for a Wayland session."""
    if shutil.which("labwc"):
        return ["labwc", "-s", "sios ui"]
    return ["sios", "ui"]


def run_live_session() -> int:
    """Entry point used by /usr/local/bin/sios-session on tty1."""
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    os.makedirs(env["XDG_RUNTIME_DIR"], mode=0o700, exist_ok=True)
    # Software fallback safe defaults for GPU-less / weak PCs (overridden if DRM GPU exists)
    env.setdefault("GTK_A11Y", "none")
    env.setdefault("SIOS_UI_STATE_FILE", "/tmp/sios-ui-screen")
    try:
        ensure_labwc_config()
    except OSError:
        pass
    has_hw_gl = os.path.exists("/dev/dri/renderD128") and os.path.isdir("/usr/lib/x86_64-linux-gnu/dri")
    if not has_hw_gl:
        env.setdefault("WLR_RENDERER", "pixman")
        env.setdefault("WLR_NO_HARDWARE_CURSORS", "1")
        env.setdefault("GSK_RENDERER", "cairo")

    def _launch_ui() -> int:
        cmd = default_ui_command()
        try:
            return subprocess.run(cmd, env=env).returncode
        except OSError:
            return 127

    def _launch_fallback() -> int:
        print("\n[SiOS] Graphical interface unavailable — switching to safe SiOS chat.\n", flush=True)
        try:
            return subprocess.run(["sios", "chat"], env=env).returncode
        except OSError:
            return 1

    decision = run_session_supervisor(_launch_ui, _launch_fallback)
    return 0 if decision.mode == "ui_exited_clean" else 0
