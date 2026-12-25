"""Wi-Fi join for first-run setup via NetworkManager (nmcli).

Passwords are passed to nmcli on stdin and are never logged or stored by SiOS.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class WifiNetwork:
    ssid: str
    security: str
    signal: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"ssid": self.ssid, "security": self.security, "signal": self.signal}


@dataclass
class WifiResult:
    ok: bool
    message: str
    ssid: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "message": self.message, "ssid": self.ssid}


Runner = Callable[..., subprocess.CompletedProcess[str]]


def nmcli_available() -> bool:
    return shutil.which("nmcli") is not None


def _run(args: list[str], *, input_text: str | None = None, runner: Runner | None = None, timeout: float = 25.0) -> subprocess.CompletedProcess[str]:
    run = runner or subprocess.run
    return run(
        args,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def scan_wifi(*, runner: Runner | None = None) -> list[WifiNetwork]:
    if runner is None and not nmcli_available():
        return []
    try:
        proc = _run(["nmcli", "-t", "-f", "SSID,SECURITY,SIGNAL", "dev", "wifi", "list", "--rescan", "yes"], runner=runner)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    found: dict[str, WifiNetwork] = {}
    for line in (proc.stdout or "").splitlines():
        parts = line.split(":")
        if len(parts) < 3:
            continue
        ssid = parts[0].replace("\\:", ":").strip()
        if not ssid:
            continue
        security = parts[1].strip() or "open"
        try:
            signal = int(parts[2].strip() or "0")
        except ValueError:
            signal = 0
        prev = found.get(ssid)
        if prev is None or signal > prev.signal:
            found[ssid] = WifiNetwork(ssid=ssid, security=security, signal=signal)
    return sorted(found.values(), key=lambda n: -n.signal)


def _plain_error(stderr: str, ssid: str) -> str:
    text = (stderr or "").lower()
    if "secrets were required" in text or "password" in text or "802-11-wireless-security" in text:
        return f"The password for {ssid} was not accepted. Check it and try again."
    if "no network" in text or "not found" in text:
        return f"Could not find {ssid}. Move closer, or type the network name if it is hidden."
    if "timeout" in text:
        return f"Connecting to {ssid} took too long. Try again."
    return f"Could not connect to {ssid}. Check the password and try again."


def join_wifi(
    ssid: str,
    password: str = "",
    *,
    hidden: bool = False,
    security: str = "",
    retries: int = 2,
    runner: Runner | None = None,
) -> WifiResult:
    """Join a Wi-Fi network. The password is never included in the result."""
    ssid = (ssid or "").strip()
    if not ssid:
        return WifiResult(False, "Type the network name first.")
    if runner is None and not nmcli_available():
        return WifiResult(False, "Wi-Fi setup needs NetworkManager, which is not available on this PC.")
    sec = (security or "").upper()
    if password and sec and "WPA" not in sec and "WEP" not in sec and sec not in {"", "--"}:
        return WifiResult(False, f"{ssid} uses a security type SiOS cannot join yet.")
    # --ask reads the password from stdin, so it never appears in the process list.
    cmd = ["nmcli"]
    if password:
        cmd.append("--ask")
    cmd += ["dev", "wifi", "connect", ssid]
    if hidden:
        cmd += ["hidden", "yes"]
    last = ""
    attempts = max(1, retries)
    for _ in range(attempts):
        try:
            proc = _run(cmd, input_text=(password + "\n") if password else None, runner=runner, timeout=30.0)
        except subprocess.TimeoutExpired:
            last = f"Connecting to {ssid} took too long. Try again."
            continue
        except OSError:
            return WifiResult(False, "Wi-Fi setup could not start NetworkManager.")
        if proc.returncode == 0:
            return WifiResult(True, f"Connected to {ssid}.", ssid)
        last = _plain_error(proc.stderr or proc.stdout or "", ssid)
    # Do not echo the command, which contains the password.
    return WifiResult(False, last or f"Could not connect to {ssid}.", ssid)
