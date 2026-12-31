"""Allowlisted privilege helper client for /usr/local/libexec/sios-priv-helper."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

PRIV_HELPER_PATH = Path("/usr/local/libexec/sios-priv-helper")

# Operations that MUST require the user's account password (never NOPASSWD / sudo -n).
PASSWORD_REQUIRED_OPS = frozenset(
    {
        "install-disk",
        "set-sios-password",
        "apt-install",
        "kidnet-clear",
        "kidnet-apply",
    }
)

# Curated allowlist for one-time first-run permission ("Let SiOS install and set up apps for me", ADR 0187).
# Non-allowlisted packages ALWAYS fall back to password-required apt-install.
APP_INSTALL_ALLOWLIST = frozenset(
    {
        "wine",
        "wine64",
        "wine32",
        "wine32:i386",
        "vlc",
        "gimp",
        "inkscape",
        "libreoffice",
        "firefox-esr",
        "chromium",
        "audacity",
        "obs-studio",
        "blender",
        "kdenlive",
        "krita",
        "thunderbird",
        "evince",
        "file-roller",
        "p7zip-full",
        "unrar-free",
        "ffmpeg",
        "imagemagick",
        "fuse",
        "libfuse2",
        "squashfs-tools",
        "flatpak",
        "mpv",
        "shotwell",
        "rhythmbox",
        "simple-scan",
        "transmission-gtk",
        "htop",
        "wmctrl",
        "xdotool",
        "xclip",
        "wl-clipboard",
        "grim",
        "slurp",
        "scrot",
        "flameshot",
    }
)

APP_INSTALL_REVOKED_SENTINEL = "app_install_permission_revoked"

ALLOWED_OPS = frozenset(
    {
        "apt-update",
        "apt-install",
        "app-install",
        "apt-remove",
        "apt-purge",
        "apt-autoremove",
        "dpkg-add-arch",
        "dpkg-remove-arch",
        "apt-sources-write",
        "steam-debconf",
        "flatpak-remote-add",
        "flatpak-install",
        "flatpak-uninstall",
        "systemctl-enable",
        "systemctl-disable",
        "useradd-family",
        "family-prep-home",
        "family-chmod-home",
        "family-seat-start",
        "family-seat-call",
        "family-seat-signal",
        "guest-start",
        "guest-end",
        "guest-check-leftovers",
        "kidnet-clear",
        "kidnet-apply",
        "init-sios-password",
        "set-sios-password",
        "timedatectl-set",
        "nmcli-status",
        "backlight-set",
        "install-disk",
    }
)


def has_priv_helper() -> bool:
    return PRIV_HELPER_PATH.is_file() and os.access(PRIV_HELPER_PATH, os.X_OK)


def _build_helper_cmd(op: str, *args: str) -> list[str]:
    if op not in ALLOWED_OPS:
        raise ValueError(f"Unallowlisted privileged operation: {op}")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return [str(PRIV_HELPER_PATH), op, *args]
    if op in PASSWORD_REQUIRED_OPS:
        if shutil.which("pkexec"):
            return ["pkexec", str(PRIV_HELPER_PATH), op, *args]
        return ["sudo", str(PRIV_HELPER_PATH), op, *args]
    return ["sudo", "-n", str(PRIV_HELPER_PATH), op, *args]


def run_priv_helper(
    op: str,
    *args: str,
    input_text: str | None = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    cmd = _build_helper_cmd(op, *args)
    return subprocess.run(
        cmd,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def popen_priv_helper(
    op: str,
    *args: str,
    stdout: int | None = subprocess.DEVNULL,
    stderr: int | None = subprocess.PIPE,
    start_new_session: bool = True,
) -> subprocess.Popen[bytes]:
    cmd = _build_helper_cmd(op, *args)
    return subprocess.Popen(
        cmd,
        stdout=stdout,
        stderr=stderr,
        start_new_session=start_new_session,
    )


def run_priv_helper_interactive(
    op: str,
    *args: str,
) -> int:
    """Run an allowlisted privileged helper command interactively (attaching TTY for password prompt)."""
    cmd = _build_helper_cmd(op, *args)
    proc = subprocess.run(cmd, check=False)
    return int(proc.returncode)


def run_priv_helper_with_password(
    op: str,
    *args: str,
    password: str,
    timeout: int = 900,
) -> subprocess.CompletedProcess[str]:
    """Run a password-required privileged helper op via sudo -S with password on stdin."""
    if op not in ALLOWED_OPS:
        raise ValueError(f"Unallowlisted privileged operation: {op}")
    if op not in PASSWORD_REQUIRED_OPS:
        raise ValueError(f"Operation {op!r} does not use password stdin flow")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        cmd = [str(PRIV_HELPER_PATH), op, *args]
        stdin_text = None
    else:
        cmd = ["sudo", "-S", "-k", str(PRIV_HELPER_PATH), op, *args]
        stdin_text = f"{password}\n"
    return subprocess.run(
        cmd,
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def is_allowlisted_app_package(pkg: str) -> bool:
    """Return True if *pkg* is in the curated app-install allowlist (fail-closed)."""
    return (pkg or "").strip().lower() in APP_INSTALL_ALLOWLIST


def _app_install_sentinel_path(base_dir: Path | None = None) -> Path:
    if base_dir is not None:
        return Path(base_dir) / APP_INSTALL_REVOKED_SENTINEL
    from sios.paths import sios_home

    return sios_home() / APP_INSTALL_REVOKED_SENTINEL


def is_app_install_permission_granted(base_dir: Path | None = None) -> bool:
    """Return True if 'Let SiOS install and set up apps for me' is enabled (default True)."""
    sentinel = _app_install_sentinel_path(base_dir)
    if sentinel.exists():
        return False
    try:
        if base_dir is not None:
            cfg_path = Path(base_dir) / "config.json"
            if cfg_path.is_file():
                import json

                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and "allow_auto_app_installs" in data:
                    return bool(data["allow_auto_app_installs"])
            return True
        from sios.config import load_config

        return bool(load_config().get("allow_auto_app_installs", True))
    except Exception:
        return False


def set_app_install_permission(granted: bool, base_dir: Path | None = None) -> dict[str, object]:
    """Enable or revoke 'Let SiOS install and set up apps for me' (Control Center & first-run)."""
    allow = bool(granted)
    sentinel = _app_install_sentinel_path(base_dir)
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    if allow:
        try:
            sentinel.unlink()
        except FileNotFoundError:
            pass
    else:
        sentinel.write_text("revoked\n", encoding="utf-8")
    if base_dir is not None:
        import json
        from sios.core.atomic import write_atomic_json

        cfg_path = Path(base_dir) / "config.json"
        data: dict[str, object] = {}
        if cfg_path.is_file():
            try:
                loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, json.JSONDecodeError):
                data = {}
        data["allow_auto_app_installs"] = allow
        write_atomic_json(cfg_path, data)
    else:
        from sios.config import update_config

        update_config(allow_auto_app_installs=allow)
    return {"ok": True, "allow_auto_app_installs": allow}
