"""First-boot Wi-Fi picker & graphical 'Install SiOS' wizard API (ADR 0099).

Endpoints wired into Breath Evolved under existing X-SiOS-Token + Origin/Host checks:
- GET  /api/setup/wifi/scan       scan nearby Wi-Fi networks via nmcli (safe fallback offline)
- POST /api/setup/wifi/connect    connect to a Wi-Fi SSID via nmcli (safe list args, no shell)
- GET  /api/setup/install/status  detect live ISO, candidate disks, and two-choice options
- POST /api/setup/install/plan    dry-run two-choice partition plan (never touches disk)
- POST /api/setup/install/run     live-ISO-only authenticated disk install via sios-priv-helper

Security invariants:
- No shell=True, no direct sudo calls in this module (uses sios.security.priv_helper).
- Real installation is strictly refused (HTTP 403) outside the live ISO.
- Real installation requires confirmed=True + single-use WebConfirmationStore token
  bound to action "live_install_disk" + user account password (never logged or returned).
- Python 3.10 AST compatible, every function <= 250 lines.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

LIVE_ISO_MARKER = Path("/etc/sios-live-iso")
LIVE_MEDIUM_DIR = Path("/run/live/medium")
INSTALL_CONFIRM_ACTION = "live_install_disk"

_DISK_PATH_RE = re.compile(r"^/dev/(sd[a-z]+|vd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

INSTALL_CHOICES: tuple[dict[str, str], ...] = (
    {
        "id": "alongside",
        "label": "Alongside your current OS",
        "summary": "Keep your current OS and files. SiOS creates its own space and sets up dual-boot.",
        "destructive": "false",
    },
    {
        "id": "replace",
        "label": "Replace everything with SiOS only",
        "summary": "Erase the selected disk and install SiOS cleanly with Btrfs snapshots.",
        "destructive": "true",
    },
)


def is_live_iso(
    *,
    marker_path: Path | None = None,
    live_medium_path: Path | None = None,
) -> bool:
    """Return True only when running inside the live SiOS ISO environment."""
    env_override = os.environ.get("SIOS_TEST_LIVE_ISO")
    if env_override is not None:
        return env_override.strip() == "1"
    marker = marker_path or LIVE_ISO_MARKER
    medium = live_medium_path or LIVE_MEDIUM_DIR
    return marker.is_file() or medium.is_dir()


def _valid_ssid(raw: Any) -> str:
    ssid = str(raw or "").strip()
    if not ssid or len(ssid) > 64:
        return ""
    if ssid.startswith("-") or _CTRL_CHARS_RE.search(ssid):
        return ""
    return ssid


def _valid_disk_path(raw: Any) -> str:
    disk = str(raw or "").strip()
    if not _DISK_PATH_RE.match(disk):
        return ""
    return disk


def _parse_nmcli_wifi(stdout: str) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for line in (stdout or "").splitlines():
        parts = line.split(":")
        if len(parts) < 4:
            continue
        ssid = parts[0].strip()
        if not ssid:
            continue
        try:
            signal = max(0, min(100, int(parts[1].strip() or "0")))
        except ValueError:
            signal = 0
        security = parts[2].strip() or "Open"
        active = parts[3].strip().lower() in ("yes", "*")
        existing = seen.get(ssid)
        if existing is None or signal > existing["signal"] or active:
            seen[ssid] = {
                "ssid": ssid,
                "signal": signal,
                "security": security,
                "active": active,
                "secured": security.lower() not in ("", "--", "open", "none"),
            }
    return sorted(seen.values(), key=lambda item: (not item["active"], -item["signal"], item["ssid"].lower()))


def scan_wifi_networks(
    *,
    nmcli_path: str | None = None,
    runner: Any = None,
) -> tuple[int, dict[str, Any]]:
    """GET /api/setup/wifi/scan — list nearby Wi-Fi networks safely."""
    binary = nmcli_path if nmcli_path is not None else shutil.which("nmcli")
    if not binary:
        return 200, {
            "ok": True,
            "nmcli_available": False,
            "simulated": True,
            "networks": [],
            "note": "No Wi-Fi hardware / nmcli unavailable (preview mode).",
        }
    run_fn = runner or subprocess.run
    try:
        proc = run_fn(
            [binary, "-t", "-f", "SSID,SIGNAL,SECURITY,ACTIVE", "dev", "wifi", "list"],
            capture_output=True,
            text=True,
            timeout=12,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 200, {
            "ok": True,
            "nmcli_available": True,
            "simulated": True,
            "networks": [],
            "note": f"Wi-Fi scan unavailable: {type(exc).__name__}",
        }
    if proc.returncode != 0:
        return 200, {
            "ok": True,
            "nmcli_available": True,
            "simulated": True,
            "networks": [],
            "note": "No Wi-Fi device ready right now.",
        }
    networks = _parse_nmcli_wifi(proc.stdout or "")
    return 200, {
        "ok": True,
        "nmcli_available": True,
        "simulated": False,
        "networks": networks,
        "note": f"Found {len(networks)} Wi-Fi network(s)." if networks else "No Wi-Fi networks in range.",
    }


def connect_wifi_network(
    data: dict[str, Any],
    *,
    nmcli_path: str | None = None,
    runner: Any = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/setup/wifi/connect — connect to a Wi-Fi SSID safely without shell."""
    if not isinstance(data, dict):
        return 400, {"ok": False, "error": "invalid_payload"}
    ssid = _valid_ssid(data.get("ssid"))
    if not ssid:
        return 400, {"ok": False, "error": "invalid_ssid", "message": "Enter a valid Wi-Fi network name."}
    password = str(data.get("password") or "")
    if _CTRL_CHARS_RE.search(password) or len(password) > 128:
        return 400, {"ok": False, "error": "invalid_password", "message": "Wi-Fi password contains unsupported characters."}

    binary = nmcli_path if nmcli_path is not None else shutil.which("nmcli")
    if not binary:
        return 200, {
            "ok": True,
            "connected": False,
            "simulated": True,
            "ssid": ssid,
            "message": f"Wi-Fi hardware / nmcli unavailable — preview only for '{ssid}'.",
        }
    cmd = [binary, "dev", "wifi", "connect", ssid]
    if password:
        cmd.extend(["password", password])
    run_fn = runner or subprocess.run
    try:
        proc = run_fn(cmd, capture_output=True, text=True, timeout=25, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return 500, {
            "ok": False,
            "connected": False,
            "ssid": ssid,
            "error": "wifi_connect_failed",
            "message": f"Could not reach NetworkManager ({type(exc).__name__}).",
        }
    if proc.returncode == 0:
        return 200, {
            "ok": True,
            "connected": True,
            "simulated": False,
            "ssid": ssid,
            "message": f"Connected to {ssid}.",
        }
    err_hint = (proc.stderr or proc.stdout or "").strip().splitlines()
    safe_reason = err_hint[-1][:140] if err_hint else "Connection failed."
    return 400, {
        "ok": False,
        "connected": False,
        "simulated": False,
        "ssid": ssid,
        "error": "wifi_connect_failed",
        "message": f"Could not connect to {ssid}: {safe_reason}",
    }


def detect_candidate_disks(*, runner: Any = None) -> list[dict[str, Any]]:
    """Safely enumerate candidate block disks via lsblk JSON (never fails hard)."""
    binary = shutil.which("lsblk")
    if not binary:
        return []
    run_fn = runner or subprocess.run
    try:
        proc = run_fn(
            [binary, "-J", "-b", "-o", "NAME,PATH,SIZE,MODEL,TYPE,RM"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            return []
        parsed = json.loads(proc.stdout or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return []

    disks: list[dict[str, Any]] = []
    for dev in parsed.get("blockdevices") or []:
        if not isinstance(dev, dict):
            continue
        if str(dev.get("type") or "") != "disk":
            continue
        path = str(dev.get("path") or f"/dev/{dev.get('name', '')}").strip()
        if not _valid_disk_path(path):
            continue
        try:
            size_bytes = int(dev.get("size") or 0)
        except (TypeError, ValueError):
            size_bytes = 0
        size_gb = round(size_bytes / (1024 ** 3), 1) if size_bytes > 0 else 0.0
        model = str(dev.get("model") or "Disk").strip()
        disks.append({
            "path": path,
            "name": str(dev.get("name") or Path(path).name),
            "size_bytes": size_bytes,
            "size_gb": size_gb,
            "model": model,
            "removable": bool(dev.get("rm")),
            "label": f"{path} — {model} ({size_gb} GB)" if size_gb else f"{path} — {model}",
        })
    return disks


def get_install_status(
    *,
    live_iso: bool | None = None,
    runner: Any = None,
) -> tuple[int, dict[str, Any]]:
    """GET /api/setup/install/status — report live ISO state, disks, and two choices."""
    from sios.security.priv_helper import has_priv_helper

    in_live = is_live_iso() if live_iso is None else bool(live_iso)
    helper_ok = has_priv_helper()
    disks = detect_candidate_disks(runner=runner)
    return 200, {
        "ok": True,
        "live_iso": in_live,
        "priv_helper_available": helper_ok,
        "can_install_real": bool(in_live and helper_ok),
        "disks": disks,
        "choices": [dict(c) for c in INSTALL_CHOICES],
        "note": (
            "Running from the live SiOS ISO — you can preview a plan or install SiOS to a disk."
            if in_live
            else "Already running on an installed system — dry-run plan preview only; disk installation is disabled."
        ),
    }


def plan_install(data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """POST /api/setup/install/plan — build a plain-English dry-run plan (never writes disk)."""
    if not isinstance(data, dict):
        return 400, {"ok": False, "error": "invalid_payload"}
    choice = str(data.get("choice") or "").strip().lower()
    if choice not in ("alongside", "replace"):
        return 400, {
            "ok": False,
            "error": "invalid_choice",
            "message": "Choose either 'alongside' or 'replace'.",
        }
    target_disk = str(data.get("target_disk") or "/dev/sda").strip()
    if not _valid_disk_path(target_disk):
        return 400, {
            "ok": False,
            "error": "invalid_target_disk",
            "message": "Select a valid disk path such as /dev/sda, /dev/vda, or /dev/nvme0n1.",
        }

    choice_label = (
        "Alongside your current OS"
        if choice == "alongside"
        else "Replace everything with SiOS only"
    )
    steps: list[str]
    summary: str
    try:
        from sios.install.executor import execute_install

        res = execute_install(
            mode=choice,
            target_disk=target_disk,
            real=False,
            understand=False,
            confirm_replace=(choice == "replace"),
        )
        steps = [str(s) for s in (res.steps_completed or [])]
        summary = str(res.message or "")
    except Exception:
        steps = []
        summary = ""

    if not steps:
        if choice == "alongside":
            steps = [
                f"Inspect {target_disk} partition table without modifying existing OS partitions.",
                "Shrink available free space and create a Btrfs partition for SiOS (@, @home, @snapshots).",
                "Install SiOS system files and configure GRUB dual-boot menu.",
            ]
        else:
            steps = [
                f"Create a fresh GPT partition table on {target_disk} (erases existing partitions on that disk).",
                "Create EFI System Partition + Btrfs root with @, @home, and @snapshots subvolumes.",
                "Copy SiOS system files, preserve /home/sios ownership, and install GRUB bootloader.",
            ]
    if not summary:
        summary = f"Dry-run plan ready for '{choice_label}' on {target_disk}. No disk changes were made."

    return 200, {
        "ok": True,
        "dry_run": True,
        "choice": choice,
        "choice_label": choice_label,
        "target_disk": target_disk,
        "summary": summary,
        "steps": steps,
        "requires_replace_confirm": choice == "replace",
    }


def run_live_install(
    data: dict[str, Any],
    *,
    approval_token: str = "",
    confirmation_store: Any = None,
    live_iso: bool | None = None,
    helper_runner: Any = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/setup/install/run — live-ISO-only authenticated disk install."""
    in_live = is_live_iso() if live_iso is None else bool(live_iso)
    if not in_live:
        return 403, {
            "ok": False,
            "error": "live_iso_required",
            "message": "Disk installation is only allowed when booted from the live SiOS ISO.",
        }
    if not isinstance(data, dict):
        return 400, {"ok": False, "error": "invalid_payload"}

    choice = str(data.get("choice") or "").strip().lower()
    if choice not in ("alongside", "replace"):
        return 400, {"ok": False, "error": "invalid_choice", "message": "Choose 'alongside' or 'replace'."}
    target_disk = _valid_disk_path(data.get("target_disk"))
    if not target_disk:
        return 400, {"ok": False, "error": "invalid_target_disk", "message": "Invalid target disk path."}
    if choice == "replace" and not bool(data.get("confirm_replace")):
        return 400, {
            "ok": False,
            "error": "replace_confirmation_required",
            "message": "Replacing the entire disk requires explicit replace confirmation.",
        }
    if not bool(data.get("confirmed")):
        return 403, {
            "ok": False,
            "error": "confirmation_required",
            "message": "Explicit two-step confirmation is required before modifying any disk.",
        }

    target_key = f"{choice}:{target_disk}"
    if confirmation_store is None or not approval_token:
        return 403, {
            "ok": False,
            "error": "approval_token_required",
            "message": "Complete the two-step confirmation modal before installing.",
        }
    if not confirmation_store.consume_approval(
        approval_token,
        action=INSTALL_CONFIRM_ACTION,
        target=target_key,
    ):
        return 403, {
            "ok": False,
            "error": "invalid_approval_token",
            "message": "Invalid or expired confirmation token.",
        }

    password = str(data.get("password") or "")
    if not password or _CTRL_CHARS_RE.search(password):
        return 400, {
            "ok": False,
            "error": "password_required",
            "message": "Enter your account password to authorize disk installation.",
        }

    helper_args = [
        "--choice", choice,
        "--target-disk", target_disk,
        "--real",
        "--i-understand-this-will-modify-disks",
    ]
    if choice == "replace":
        helper_args.append("--confirm-replace")

    if helper_runner is not None:
        proc = helper_runner("install-disk", *helper_args, password=password)
    else:
        from sios.security.priv_helper import has_priv_helper, run_priv_helper_with_password

        if not has_priv_helper():
            return 503, {
                "ok": False,
                "error": "priv_helper_unavailable",
                "message": "sios-priv-helper is not installed on this system.",
            }
        proc = run_priv_helper_with_password("install-disk", *helper_args, password=password)

    if int(getattr(proc, "returncode", 1)) == 0:
        return 200, {
            "ok": True,
            "choice": choice,
            "target_disk": target_disk,
            "message": f"SiOS installed to {target_disk}. Remove the USB/ISO and reboot to start SiOS.",
        }
    err_lines = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip().splitlines()
    safe_err = err_lines[-1][:160] if err_lines else "Installation failed."
    # Never echo password even if a tool printed something unexpected
    if password and password in safe_err:
        safe_err = "Authentication or installation failed."
    return 500, {
        "ok": False,
        "choice": choice,
        "target_disk": target_disk,
        "error": "install_failed",
        "message": safe_err,
    }
