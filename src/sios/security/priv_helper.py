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

ALLOWED_OPS = frozenset(
    {
        "apt-update",
        "apt-install",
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
