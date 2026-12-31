"""Crash-safe SiOS graphical session supervisor with safe-graphics auto-offer and TTY chat fallback."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping


@dataclass
class SessionDecision:
    mode: str  # "ui_exited_clean" | "fallback_tty_chat"
    crashes: int
    reason: str
    safe_graphics_armed: bool = False


def is_safe_graphics_requested(
    *,
    proc_cmdline_path: Path = Path("/proc/cmdline"),
    env: Mapping[str, str] | None = None,
    sios_home: Path | str | None = None,
) -> tuple[bool, str]:
    """Check whether safe graphics (software rendering + minimal session) should be used."""
    env_map = env if env is not None else os.environ
    if str(env_map.get("SIOS_SAFE_GRAPHICS") or "").strip() == "1":
        return (True, "env")
    try:
        cmdline = proc_cmdline_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        cmdline = ""
    tokens = cmdline.split()
    if "sios.safe_graphics=1" in tokens or "nomodeset" in tokens:
        return (True, "kernel_cmdline")
    try:
        from sios.core.boot_safety_sentinel import should_offer_safe_graphics

        if should_offer_safe_graphics(sios_home=sios_home):
            return (True, "boot_safety_sentinel")
    except Exception:
        pass
    return (False, "normal")


def apply_safe_graphics_env(env: dict[str, str]) -> dict[str, str]:
    """Force software rendering and a minimal session for safe-graphics mode."""
    updated = dict(env)
    updated["WLR_RENDERER"] = "pixman"
    updated["WLR_NO_HARDWARE_CURSORS"] = "1"
    updated["GSK_RENDERER"] = "cairo"
    updated["LIBGL_ALWAYS_SOFTWARE"] = "1"
    updated["SIOS_SAFE_GRAPHICS"] = "1"
    updated["SIOS_MINIMAL_SESSION"] = "1"
    return updated


def run_session_supervisor(
    launch_ui: Callable[[], int],
    launch_fallback: Callable[[], int],
    *,
    max_crashes: int = 3,
    window_s: float = 60.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    on_failure: Callable[[int], bool] | None = None,
    on_clean_exit: Callable[[], None] | None = None,
) -> SessionDecision:
    """Run the graphical UI, auto-restarting on crash; drop to plain TTY chat if it keeps crashing."""
    crash_times: list[float] = []
    safe_armed = False
    while True:
        rc = int(launch_ui())
        if rc == 0:
            if on_clean_exit is not None:
                on_clean_exit()
            return SessionDecision(
                mode="ui_exited_clean",
                crashes=len(crash_times),
                reason="clean_exit",
                safe_graphics_armed=safe_armed,
            )

        now = clock()
        crash_times = [t for t in crash_times if (now - t) <= window_s]
        crash_times.append(now)
        if on_failure is not None:
            try:
                if on_failure(len(crash_times)):
                    safe_armed = True
            except Exception:
                pass

        if len(crash_times) >= max_crashes:
            launch_fallback()
            return SessionDecision(
                mode="fallback_tty_chat",
                crashes=len(crash_times),
                reason=f"ui_crashed_{len(crash_times)}_times_in_{int(window_s)}s",
                safe_graphics_armed=safe_armed,
            )
        sleep(0.5)


def ensure_labwc_config(config_dir: Path | None = None) -> Path:
    """Write a minimal labwc rc.xml binding Super+Space to 'sios ui --summon' if absent."""
    from sios.ui.command_overlay import build_labwc_rc_xml

    target_dir = config_dir if config_dir is not None else (Path.home() / ".config" / "labwc")
    target_dir.mkdir(parents=True, exist_ok=True)
    rc_path = target_dir / "rc.xml"
    if not rc_path.is_file():
        try:
            from sios.voice.config import load_voice_settings

            vcfg = load_voice_settings()
            rc_xml = build_labwc_rc_xml(
                global_htt_enabled=vcfg.global_hold_to_talk_enabled,
                global_htt_key=vcfg.global_hold_to_talk_key,
            )
        except Exception:
            rc_xml = build_labwc_rc_xml()
        rc_path.write_text(rc_xml, encoding="utf-8")
    return rc_path


def default_ui_command() -> list[str]:
    """Build the labwc + sios ui launch command for a Wayland session."""
    if shutil.which("labwc"):
        return ["labwc", "-s", "sios ui"]
    return ["sios", "ui"]


def prepare_live_session_env() -> dict[str, str]:
    """Compute session environment and ensure labwc config, then exit (0 MiB idle Python RAM)."""
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    os.makedirs(env["XDG_RUNTIME_DIR"], mode=0o700, exist_ok=True)
    env.setdefault("GTK_A11Y", "none")
    env.setdefault("SIOS_UI_STATE_FILE", "/tmp/sios-ui-screen")
    try:
        ensure_labwc_config()
    except OSError:
        pass

    safe_req, _safe_reason = is_safe_graphics_requested(env=env)
    has_hw_gl = os.path.exists("/dev/dri/renderD128") and os.path.isdir("/usr/lib/x86_64-linux-gnu/dri")
    if safe_req:
        env = apply_safe_graphics_env(env)
    elif not has_hw_gl:
        env.setdefault("WLR_RENDERER", "pixman")
        env.setdefault("WLR_NO_HARDWARE_CURSORS", "1")
        env.setdefault("GSK_RENDERER", "cairo")
    return env


def print_session_env_exports() -> int:
    """Print shell-safe export lines for scripts/sios-session and exit immediately."""
    import shlex

    env = prepare_live_session_env()
    try:
        # Detached, low-priority windows_support readiness (ADR 0199); never blocks login.
        import subprocess
        import sys as _sys

        subprocess.Popen(
            [_sys.executable, "-m", "sios.opener.wine_ready"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, close_fds=True,
        )
    except Exception:
        pass
    keys = (
        "XDG_RUNTIME_DIR",
        "GTK_A11Y",
        "SIOS_UI_STATE_FILE",
        "WLR_RENDERER",
        "WLR_NO_HARDWARE_CURSORS",
        "GSK_RENDERER",
        "LIBGL_ALWAYS_SOFTWARE",
        "SIOS_SAFE_GRAPHICS",
        "SIOS_MINIMAL_SESSION",
    )
    for k in keys:
        v = env.get(k)
        if v is not None:
            print(f"export {k}={shlex.quote(str(v))}")
    return 0


def run_live_session() -> int:
    """Entry point used by /usr/local/bin/sios-session on tty1."""
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    os.makedirs(env["XDG_RUNTIME_DIR"], mode=0o700, exist_ok=True)
    env.setdefault("GTK_A11Y", "none")
    env.setdefault("SIOS_UI_STATE_FILE", "/tmp/sios-ui-screen")
    try:
        ensure_labwc_config()
    except OSError:
        pass

    safe_req, _safe_reason = is_safe_graphics_requested(env=env)
    has_hw_gl = os.path.exists("/dev/dri/renderD128") and os.path.isdir("/usr/lib/x86_64-linux-gnu/dri")
    if safe_req:
        env = apply_safe_graphics_env(env)
    elif not has_hw_gl:
        env.setdefault("WLR_RENDERER", "pixman")
        env.setdefault("WLR_NO_HARDWARE_CURSORS", "1")
        env.setdefault("GSK_RENDERER", "cairo")

    def _on_failure(count: int) -> bool:
        from sios.core.boot_safety_sentinel import record_session_start_failure

        res = record_session_start_failure(reason=f"graphical_session_crash_{count}")
        return bool(res.get("safe_graphics_recommended"))

    def _on_clean_exit() -> None:
        from sios.core.boot_safety_sentinel import record_session_start_success

        record_session_start_success()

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

    decision = run_session_supervisor(
        _launch_ui,
        _launch_fallback,
        on_failure=_on_failure,
        on_clean_exit=_on_clean_exit,
    )
    return 0 if decision.mode == "ui_exited_clean" else 0


if __name__ == "__main__":
    import sys

    if "--prepare-session" in sys.argv[1:]:
        raise SystemExit(print_session_env_exports())
    raise SystemExit(run_live_session())
