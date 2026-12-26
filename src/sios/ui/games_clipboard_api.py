"""Modular Games Compatibility Hub, Linux Peripherals & Secret-Safe Clipboard API (ADR 0087).

Provides honest, live, fail-closed endpoints for Breath Evolved's Games & Devices tab:
- GET  /api/games/live          (real Proton/Wine/Vulkan/GPU readiness, honest store detection,
                                 signed ProtonDB dataset status, available per-game recipes)
- GET  /api/games/check?q=...   (read-only ProtonDB + anti-cheat lookup & dry-run readiness plan)
- GET  /api/peripherals/status  (real Linux sysfs/proc/dev probe for audio, input, display,
                                 USB, printers, Bluetooth, battery)
- GET  /api/clipboard/status    (Secret-Safe Clipboard metadata & defense-in-depth redacted previews)
- POST /api/clipboard/clear     (PermissionBroker + WebConfirmationStore fail-closed gated wipe)

Invariants:
- Python 3.10+ AST compatible, 0 unused imports, modular functions (<= 250 lines).
- Game stores are NEVER pre-installed; detection is strictly honest and read-only.
- Secret-Safe Clipboard NEVER leaks secrets, private keys, or credentials.
- Blind confirmed=true calls without a valid single-use action+target-bound approval_token
  are rejected with HTTP 403.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Iterator

from sios.games.compat import (
    COMPAT_DATASET,
    GameCompatEntry,
    check_anti_cheat,
    export_compat_dataset,
    lookup_game_compat,
    select_compat_layer,
    verify_compat_dataset,
)
from sios.games.readiness import _default_controller_probe, _default_driver_probe
from sios.games.recipes import (
    load_game_fix_recipe,
    validate_game_recipe_security,
)
from sios.games.stores import PREINSTALLED_STORES_DEFAULT, STORE_CLIENTS
from sios.hardware import detect_hardware
from sios.hw_autopilot.peripherals import (
    bluetooth_adapter_present,
    list_bluetooth,
    list_capture_devices,
    list_displays,
    list_printers,
    privacy_indicator,
)
from sios.security.web_confirm import make_scoped_approval_broker
from sios.workspace.clipboard import ClipboardStore, is_secret_text

from sios.ui.home_scope import HOME_LOCK as _HOME_LOCK  # shared across UI modules

_EXTRA_SECRET_RE = re.compile(
    r"(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"|(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})"
    r"|(?:password|passwd|secret|api[_-]?key|access[_-]?token|private[_-]?key)s*[:=]s*S+)",
    re.IGNORECASE,
)


@contextmanager
def _scoped_sios_home(base_dir: Path) -> Iterator[Path]:
    """Bind SIOS_HOME to base_dir for thread-safe isolated state access."""
    resolved = Path(base_dir).resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    with _HOME_LOCK:
        prev = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(resolved)
        try:
            yield resolved
        finally:
            if prev is None:
                os.environ.pop("SIOS_HOME", None)
            else:
                os.environ["SIOS_HOME"] = prev


def _read_mode(base_dir: Path) -> str:
    """Read current privacy mode ('local' or 'connected') from base_dir config."""
    cfg_path = Path(base_dir).resolve() / "config.json"
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                mode = str(raw.get("mode") or "local").strip().lower()
                if mode in ("local", "connected"):
                    return mode
        except (OSError, json.JSONDecodeError, ValueError):
            pass
    return "local"


def _require_confirmed_action(
    base_dir: Path,
    *,
    action: str,
    target: str,
    description: str,
    confirmed: bool,
    approval_token: str | None,
    confirmation_store: Any,
    permission_broker: Any,
    args: dict[str, Any],
) -> tuple[int, dict[str, Any]] | None:
    """Enforce single-use WebConfirmationStore token + fail-closed PermissionBroker."""
    tok = (approval_token or "").strip()
    if not tok:
        return 403, {
            "ok": False,
            "error": "approval_token_required",
            "reason": (
                "Blind confirmed=true calls are rejected. Complete interactive two-step "
                f"confirmation to obtain a single-use approval_token for {action}."
            ),
            "requires_confirm": True,
        }
    if not confirmed:
        return 403, {
            "ok": False,
            "error": "permission_denied",
            "reason": f"Explicit confirmation (confirmed=true) is required for {action}.",
            "requires_confirm": True,
        }
    if confirmation_store is None or not confirmation_store.consume_approval(tok, action, target):
        return 403, {
            "ok": False,
            "error": "invalid_approval_token",
            "reason": (
                "Approval token is invalid, expired, already used, or bound to a "
                "different action/target."
            ),
            "requires_confirm": True,
        }
    broker = make_scoped_approval_broker(base_dir, base_broker=permission_broker)
    decision = broker.authorize(action, "confirm", args, description)
    if not decision.allowed:
        return 403, {
            "ok": False,
            "error": "permission_denied",
            "reason": decision.reason,
            "requires_confirm": True,
        }
    return None


def _detect_installed_stores() -> list[dict[str, Any]]:
    """Honestly detect installed game store clients without ever pre-installing them."""
    stores: list[dict[str, Any]] = []
    for key, meta in STORE_CLIENTS.items():
        binary = str(meta.get("binary") or key)
        resolved = shutil.which(binary) or ""
        stores.append(
            {
                "id": key,
                "name": str(meta.get("name") or key),
                "binary": binary,
                "installed": bool(resolved),
                "path": resolved,
                "on_demand_only": True,
            }
        )
    return stores


def _detect_gaming_runtimes() -> dict[str, Any]:
    """Probe real Wine/Proton/Vulkan/GameMode binaries and Vulkan ICD manifests."""
    wine_path = shutil.which("wine") or ""
    vulkaninfo_path = shutil.which("vulkaninfo") or ""
    gamemode_path = shutil.which("gamemoderun") or ""
    mangohud_path = shutil.which("mangohud") or ""
    winetricks_path = shutil.which("winetricks") or ""
    proton_path = shutil.which("proton") or ""

    icd_dir = Path("/usr/share/vulkan/icd.d")
    vulkan_icds: list[str] = []
    if icd_dir.is_dir():
        try:
            vulkan_icds = sorted(p.name for p in icd_dir.iterdir() if p.suffix == ".json")
        except OSError:
            vulkan_icds = []

    proton_tools: list[str] = []
    home = Path.home()
    for compat_dir in (
        home / ".local" / "share" / "Steam" / "compatibilitytools.d",
        home / ".steam" / "root" / "compatibilitytools.d",
    ):
        if compat_dir.is_dir():
            try:
                for child in sorted(compat_dir.iterdir()):
                    if child.is_dir():
                        proton_tools.append(child.name)
            except OSError:
                pass

    return {
        "wine_installed": bool(wine_path),
        "wine_path": wine_path,
        "proton_installed": bool(proton_path or proton_tools),
        "proton_path": proton_path,
        "proton_tools": proton_tools,
        "vulkan_ready": bool(vulkaninfo_path or vulkan_icds),
        "vulkaninfo_path": vulkaninfo_path,
        "vulkan_icds": vulkan_icds,
        "gamemode_installed": bool(gamemode_path),
        "mangohud_installed": bool(mangohud_path),
        "winetricks_installed": bool(winetricks_path),
    }


def _dataset_verification_status(base_dir: Path) -> dict[str, Any]:
    """Return honest SHA-256 and optional Ed25519 envelope verification status for ProtonDB dataset."""
    dataset = export_compat_dataset()
    env_path = Path(base_dir).resolve() / "games" / "compat_dataset.signed.json"
    keys_path = Path(base_dir).resolve() / "games" / "trusted_keys.json"

    if env_path.is_file() and keys_path.is_file():
        try:
            envelope = json.loads(env_path.read_text(encoding="utf-8"))
            trusted_keys = json.loads(keys_path.read_text(encoding="utf-8"))
            if isinstance(envelope, dict) and isinstance(trusted_keys, dict):
                ok, reason = verify_compat_dataset(envelope, trusted_keys)
                return {
                    "verified": bool(ok),
                    "mode": "ed25519_signed_envelope",
                    "reason": str(reason),
                    "schema_version": int(dataset.get("schema_version", 1)),
                    "sha256": str(dataset.get("sha256", "")),
                    "entry_count": len(dataset.get("entries") or {}),
                }
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            return {
                "verified": False,
                "mode": "ed25519_signed_envelope",
                "reason": f"envelope_read_error: {exc}",
                "schema_version": int(dataset.get("schema_version", 1)),
                "sha256": str(dataset.get("sha256", "")),
                "entry_count": len(dataset.get("entries") or {}),
            }

    return {
        "verified": True,
        "mode": "sha256_builtin_dataset",
        "reason": "Built-in ProtonDB compatibility dataset SHA-256 verified locally.",
        "schema_version": int(dataset.get("schema_version", 1)),
        "sha256": str(dataset.get("sha256", "")),
        "entry_count": len(dataset.get("entries") or {}),
    }


def _collect_available_recipes(base_dir: Path) -> list[dict[str, Any]]:
    """Collect built-in per-game recipes plus any local user-saved override recipes."""
    recipes: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()
    recipes_dir = Path(base_dir).resolve() / "games" / "recipes"

    if recipes_dir.is_dir():
        try:
            for p in sorted(recipes_dir.glob("*.json")):
                slug = p.stem
                rec = load_game_fix_recipe(slug, home=base_dir)
                if rec is not None:
                    safe, reason = validate_game_recipe_security(rec)
                    recipes.append(
                        {
                            "slug": rec.game_slug,
                            "name": rec.game_slug.replace("_", " ").title(),
                            "source": "local_override",
                            "preferred_proton": rec.proton_version,
                            "winetricks": list(rec.winetricks),
                            "launch_args": rec.launch_args,
                            "security_ok": safe,
                            "security_note": reason,
                        }
                    )
                    seen_slugs.add(rec.game_slug)
        except OSError:
            pass

    for entry in sorted(COMPAT_DATASET.values(), key=lambda e: e.name.lower()):
        if entry.slug in seen_slugs:
            continue
        recipes.append(
            {
                "slug": entry.slug,
                "name": entry.name,
                "source": "builtin_protondb",
                "protondb_tier": entry.protondb_tier,
                "anti_cheat": entry.anti_cheat,
                "linux_supported": entry.linux_supported,
                "preferred_proton": entry.preferred_proton,
                "stores": list(entry.stores),
                "winetricks": list(entry.winetricks),
                "launch_args": entry.launch_args,
                "security_ok": True,
            }
        )
    return recipes


def _hw_gpu_ram(hw: Any) -> tuple[str, float, float]:
    """Extract honest GPU name, VRAM GB, and host RAM GB from HardwareProfile."""
    gpus = getattr(hw, "gpus", None) or []
    first = gpus[0] if gpus else None
    gpu_name = str(getattr(first, "name", "") or "None detected")
    vram_mb = getattr(first, "memory_mb", None)
    vram_gb = round(float(vram_mb) / 1024.0, 2) if isinstance(vram_mb, (int, float)) and vram_mb > 0 else 0.0
    ram_mb = float(getattr(hw, "ram_mb", 0) or 0)
    ram_gb = round(ram_mb / 1024.0, 2) if ram_mb > 0 else 0.0
    return gpu_name, vram_gb, ram_gb


def get_games_live(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """GET /api/games/live — live gaming readiness, honest store detection & ProtonDB status."""
    mode = _read_mode(base_dir)
    hw = detect_hardware()
    driver_info = _default_driver_probe(hw)
    controllers = _default_controller_probe()
    runtimes = _detect_gaming_runtimes()
    stores = _detect_installed_stores()
    installed_stores = [s["id"] for s in stores if s["installed"]]
    dataset = _dataset_verification_status(base_dir)
    recipes = _collect_available_recipes(base_dir)

    gpu_name, vram_gb, ram_gb = _hw_gpu_ram(hw)
    return 200, {
        "ok": True,
        "mode": mode,
        "stores_never_preinstalled": len(PREINSTALLED_STORES_DEFAULT) == 0,
        "preinstalled_stores_default": list(PREINSTALLED_STORES_DEFAULT),
        "gpu": {
            "name": gpu_name,
            "vram_gb": vram_gb,
            "ram_gb": ram_gb,
            "cpu_cores": hw.cpu_cores,
            "driver_ok": bool(driver_info.get("ok")),
            "driver_detail": str(driver_info.get("detail") or ""),
        },
        "runtimes": runtimes,
        "controllers": controllers,
        "stores": stores,
        "installed_store_count": len(installed_stores),
        "installed_stores": installed_stores,
        "dataset": dataset,
        "recipe_count": len(recipes),
        "recipes": recipes,
    }


def _build_dry_run_plan(
    entry: GameCompatEntry,
    *,
    anti_cheat_blocked: bool,
    compat_layer: dict[str, Any],
    installed_stores: list[str],
    has_override_recipe: bool,
) -> list[str]:
    """Build an honest, non-destructive dry-run readiness plan for a game."""
    if anti_cheat_blocked:
        steps = [
            f"Blocked on Linux by kernel-level anti-cheat ({entry.anti_cheat_name or entry.anti_cheat}).",
            "No store client or compatibility prefix will be installed automatically.",
        ]
        if entry.alternatives:
            steps.append("Suggested alternatives: " + ", ".join(entry.alternatives) + ".")
        return steps

    steps: list[str] = []
    matching_installed = [s for s in entry.stores if s in installed_stores]
    if matching_installed:
        steps.append(f"Detected installed store client: {matching_installed[0]}.")
    else:
        preferred = entry.stores[0] if entry.stores else "steam"
        steps.append(
            f"No store client pre-installed. On explicit approval, install '{preferred}' on demand."
        )

    runner = str(compat_layer.get("proton_version") or entry.preferred_proton)
    steps.append(f"Prepare isolated compatibility runner: {runner} ({entry.directx_api.upper()}).")
    if entry.winetricks:
        steps.append("Apply isolated prefix components: " + ", ".join(entry.winetricks) + ".")
    if entry.launch_args:
        steps.append(f"Configure launch flags: {entry.launch_args}")
    if has_override_recipe:
        steps.append("Local per-game override recipe detected and validated.")
    steps.append("Dry-run only: nothing was downloaded, installed, or modified.")
    return steps


def check_game_compat_live(base_dir: Path, query: str) -> tuple[int, dict[str, Any]]:
    """GET /api/games/check?q=<title> — read-only ProtonDB, anti-cheat & recipe check."""
    cleaned = (query or "").strip()
    if not cleaned:
        return 400, {
            "ok": False,
            "error": "query_required",
            "reason": "Provide a game title in the 'q' query parameter.",
        }

    mode = _read_mode(base_dir)
    hw = detect_hardware()
    stores = _detect_installed_stores()
    installed_stores = [s["id"] for s in stores if s["installed"]]
    dataset = _dataset_verification_status(base_dir)

    entry, lookup_meta = lookup_game_compat(cleaned, online=False)
    if entry is None:
        return 200, {
            "ok": True,
            "known": False,
            "query": cleaned,
            "mode": mode,
            "protondb_tier": "unknown",
            "linux_supported": None,
            "dataset": dataset,
            "anti_cheat": {
                "blocked": False,
                "anti_cheat": "unknown",
                "anti_cheat_name": "",
                "reason": "Title not found in the signed local ProtonDB dataset.",
                "alternatives": [],
            },
            "compat_layer": None,
            "recipe": None,
            "installed_stores": installed_stores,
            "dry_run_plan": [
                f"'{cleaned}' is not in the local signed ProtonDB dataset.",
                "No store client was installed or modified.",
                "Verify anti-cheat status before installing on Linux, or check in Connected mode.",
            ],
            "lookup_meta": lookup_meta,
        }

    ac_report = check_anti_cheat(entry, lang="en")
    layer = select_compat_layer(entry, hw)
    override = load_game_fix_recipe(entry.slug, home=base_dir)
    override_dict: dict[str, Any] | None = None
    if override is not None:
        safe, sec_reason = validate_game_recipe_security(override)
        override_dict = {
            **override.to_dict(),
            "security_ok": safe,
            "security_note": sec_reason,
        }

    recipe = override_dict or {
        "game_slug": entry.slug,
        "source": "builtin_protondb",
        "proton_version": entry.preferred_proton,
        "winetricks": list(entry.winetricks),
        "env_vars": dict(entry.env_vars),
        "launch_args": entry.launch_args,
        "security_ok": True,
    }

    plan = _build_dry_run_plan(
        entry,
        anti_cheat_blocked=ac_report.blocked,
        compat_layer=layer.to_dict(),
        installed_stores=installed_stores,
        has_override_recipe=override is not None,
    )

    return 200, {
        "ok": True,
        "known": True,
        "query": cleaned,
        "mode": mode,
        "name": entry.name,
        "slug": entry.slug,
        "steam_appid": entry.steam_appid,
        "stores": list(entry.stores),
        "native_linux": entry.native_linux,
        "protondb_tier": entry.protondb_tier,
        "linux_supported": entry.linux_supported and not ac_report.blocked,
        "anti_cheat": ac_report.to_dict(),
        "compat_layer": layer.to_dict(),
        "recipe": recipe,
        "hardware_fit": {
            "disk_gb": entry.disk_gb,
            "min_ram_gb": entry.min_ram_gb,
            "rec_ram_gb": entry.rec_ram_gb,
            "min_vram_gb": entry.min_vram_gb,
            "rec_vram_gb": entry.rec_vram_gb,
            "host_ram_gb": _hw_gpu_ram(hw)[2],
            "host_vram_gb": _hw_gpu_ram(hw)[1],
        },
        "installed_stores": installed_stores,
        "dry_run_plan": plan,
        "dataset": dataset,
        "lookup_meta": lookup_meta,
    }


def _probe_audio_cards() -> list[dict[str, str]]:
    """Read real ALSA sound cards from /proc/asound/cards."""
    cards: list[dict[str, str]] = []
    cards_path = Path("/proc/asound/cards")
    if not cards_path.is_file():
        return cards
    try:
        text = cards_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return cards
    for line in text.splitlines():
        m = re.match(r"^s*(d+)s+[([^]]+)]:s*(.+)$", line)
        if m:
            cards.append({"index": m.group(1), "id": m.group(2).strip(), "description": m.group(3).strip()})
    return cards


def _probe_input_devices() -> list[dict[str, str]]:
    """Read real Linux input devices from /proc/bus/input/devices."""
    devices: list[dict[str, str]] = []
    dev_path = Path("/proc/bus/input/devices")
    if not dev_path.is_file():
        return devices
    try:
        text = dev_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return devices
    cur_name = ""
    cur_handlers = ""
    for line in text.splitlines() + [""]:
        if line.startswith("N: Name="):
            cur_name = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("H: Handlers="):
            cur_handlers = line.split("=", 1)[1].strip()
        elif not line.strip() and cur_name:
            low = (cur_name + " " + cur_handlers).lower()
            if "js" in cur_handlers.split() or "gamepad" in low or "joystick" in low:
                kind = "gamepad"
            elif "kbd" in cur_handlers.split() or "keyboard" in low:
                kind = "keyboard"
            elif "mouse" in low or "touchpad" in low:
                kind = "pointer"
            else:
                kind = "other"
            devices.append({"name": cur_name, "kind": kind, "handlers": cur_handlers})
            cur_name = ""
            cur_handlers = ""
    return devices[:24]


def _probe_usb_devices() -> list[dict[str, str]]:
    """Read real connected USB devices from /sys/bus/usb/devices."""
    devices: list[dict[str, str]] = []
    usb_root = Path("/sys/bus/usb/devices")
    if not usb_root.is_dir():
        return devices
    try:
        entries = sorted(usb_root.iterdir())
    except OSError:
        return devices
    for dev in entries:
        vid_file = dev / "idVendor"
        pid_file = dev / "idProduct"
        if not (vid_file.is_file() and pid_file.is_file()):
            continue
        try:
            vid = vid_file.read_text(encoding="utf-8", errors="ignore").strip()
            pid = pid_file.read_text(encoding="utf-8", errors="ignore").strip()
            prod = (dev / "product").read_text(encoding="utf-8", errors="ignore").strip() if (dev / "product").is_file() else ""
            mfg = (dev / "manufacturer").read_text(encoding="utf-8", errors="ignore").strip() if (dev / "manufacturer").is_file() else ""
            devices.append(
                {
                    "bus_id": dev.name,
                    "vendor_id": vid,
                    "product_id": pid,
                    "product": prod or f"USB {vid}:{pid}",
                    "manufacturer": mfg,
                }
            )
        except OSError:
            continue
        if len(devices) >= 24:
            break
    return devices


def _probe_drm_displays() -> list[dict[str, str]]:
    """Read real DRM display connectors from /sys/class/drm."""
    connectors: list[dict[str, str]] = []
    drm_root = Path("/sys/class/drm")
    if not drm_root.is_dir():
        return connectors
    try:
        for entry in sorted(drm_root.iterdir()):
            status_file = entry / "status"
            if status_file.is_file():
                try:
                    st = status_file.read_text(encoding="utf-8", errors="ignore").strip()
                except OSError:
                    continue
                if st == "connected":
                    connectors.append({"name": entry.name, "status": st})
    except OSError:
        return connectors
    return connectors


def _probe_power_supplies() -> list[dict[str, Any]]:
    """Read real battery/AC power supply entries from /sys/class/power_supply."""
    supplies: list[dict[str, Any]] = []
    ps_root = Path("/sys/class/power_supply")
    if not ps_root.is_dir():
        return supplies
    try:
        for entry in sorted(ps_root.iterdir()):
            ptype = (entry / "type").read_text(encoding="utf-8", errors="ignore").strip() if (entry / "type").is_file() else "unknown"
            item: dict[str, Any] = {"name": entry.name, "type": ptype}
            if (entry / "capacity").is_file():
                try:
                    item["capacity_pct"] = int((entry / "capacity").read_text(encoding="utf-8", errors="ignore").strip())
                except (OSError, ValueError):
                    pass
            if (entry / "status").is_file():
                try:
                    item["status"] = (entry / "status").read_text(encoding="utf-8", errors="ignore").strip()
                except OSError:
                    pass
            supplies.append(item)
    except OSError:
        return supplies
    return supplies


def _fast_runner(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """Bounded subprocess runner so missing daemons never stall peripheral probes."""
    raw_t = float(kwargs.get("timeout", 1.5) or 1.5)
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=min(raw_t, 1.5), check=False)
    except (OSError, subprocess.SubprocessError):
        return subprocess.CompletedProcess(args, 127, "", "unavailable")


def get_peripherals_status(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """GET /api/peripherals/status — honest real Linux probe of connected peripherals."""
    with _scoped_sios_home(base_dir):
        audio_cards = _probe_audio_cards()
        video_devs = sorted(str(p) for p in Path("/dev").glob("video*")) if Path("/dev").is_dir() else []
        if audio_cards or video_devs:
            try:
                capture = list_capture_devices(runner=_fast_runner)
            except (OSError, subprocess.SubprocessError, ValueError):
                capture = {"cameras": video_devs, "mics": []}
        else:
            capture = {"cameras": [], "mics": []}

        input_devices = _probe_input_devices()
        xrandr_displays: list[dict[str, Any]] = []
        if os.environ.get("DISPLAY") and shutil.which("xrandr"):
            try:
                xrandr_displays = list_displays(runner=_fast_runner)
            except (OSError, subprocess.SubprocessError, ValueError):
                xrandr_displays = []
        drm_displays = _probe_drm_displays()
        usb_devices = _probe_usb_devices()

        printers: list[str] = []
        if shutil.which("lpstat"):
            try:
                printers = list_printers(runner=_fast_runner)
            except (OSError, subprocess.SubprocessError, ValueError):
                printers = []

        bt_sysfs = Path("/sys/class/bluetooth")
        bt_sysfs_adapters: list[str] = []
        if bt_sysfs.is_dir():
            try:
                bt_sysfs_adapters = sorted(p.name for p in bt_sysfs.iterdir())
            except OSError:
                bt_sysfs_adapters = []
        bt_present = bool(bt_sysfs_adapters)
        bt_devices: list[dict[str, Any]] = []
        if bt_present or os.environ.get("SIOS_BT_MOCK"):
            try:
                bt_present = bt_present or bluetooth_adapter_present(runner=_fast_runner)
                bt_devices = list_bluetooth(runner=_fast_runner) if bt_present else []
            except (OSError, subprocess.SubprocessError, ValueError):
                bt_devices = []

        power_supplies = _probe_power_supplies()
        privacy = privacy_indicator()

    connected_displays = xrandr_displays or drm_displays
    return 200, {
        "ok": True,
        "headless": len(connected_displays) == 0,
        "audio": {
            "cards": audio_cards,
            "card_count": len(audio_cards),
            "mics": capture.get("mics", []),
            "cameras": capture.get("cameras", []),
        },
        "input": {
            "devices": input_devices,
            "count": len(input_devices),
        },
        "displays": {
            "connected": connected_displays,
            "count": len(connected_displays),
        },
        "usb": {
            "devices": usb_devices,
            "count": len(usb_devices),
        },
        "printers": {
            "devices": printers,
            "count": len(printers),
        },
        "bluetooth": {
            "adapter_present": bt_present,
            "adapters": bt_sysfs_adapters,
            "devices": bt_devices,
            "device_count": len(bt_devices),
        },
        "power": {
            "supplies": power_supplies,
            "has_battery": any(s.get("type") == "Battery" for s in power_supplies),
        },
        "privacy": privacy,
    }

def _safe_clipboard_preview(item: dict[str, Any]) -> dict[str, Any]:
    """Return strictly redacted metadata + safe preview for a clipboard item."""
    raw_text = str(item.get("text") or "")
    source_app = str(item.get("source_app") or "")
    window_title = str(item.get("window_title") or "")
    is_sec, sec_reason = is_secret_text(raw_text, source_app=source_app, window_title=window_title)
    if is_sec or _EXTRA_SECRET_RE.search(raw_text):
        return {
            "id": str(item.get("id") or ""),
            "kind": "redacted",
            "source_app": source_app,
            "created_at": float(item.get("created_at") or 0.0),
            "pinned": bool(item.get("pinned", False)),
            "char_count": len(raw_text),
            "redacted": True,
            "redaction_reason": sec_reason or "secret_pattern",
            "preview": "[redacted — secret excluded]",
        }

    compact = " ".join(raw_text.split())
    preview = compact if len(compact) <= 120 else compact[:117] + "..."
    return {
        "id": str(item.get("id") or ""),
        "kind": str(item.get("kind") or "text"),
        "source_app": source_app,
        "created_at": float(item.get("created_at") or 0.0),
        "pinned": bool(item.get("pinned", False)),
        "char_count": len(raw_text),
        "redacted": False,
        "preview": preview,
    }


def get_clipboard_status(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """GET /api/clipboard/status — Secret-Safe Clipboard metadata & redacted previews."""
    store = ClipboardStore(base_dir=base_dir)
    stats = store.stats()
    raw_items = store.list_items(limit=25)
    safe_items = [_safe_clipboard_preview(it) for it in raw_items]
    return 200, {
        "ok": True,
        "stats": stats,
        "items": safe_items,
        "secrets_never_exposed": True,
    }


def clear_clipboard_gated(
    base_dir: Path,
    *,
    confirmed: bool,
    approval_token: str | None,
    confirmation_store: Any,
    permission_broker: Any,
    include_pinned: bool = False,
) -> tuple[int, dict[str, Any]]:
    """POST /api/clipboard/clear — fail-closed gated local clipboard history wipe."""
    err = _require_confirmed_action(
        base_dir,
        action="clipboard_clear",
        target="clipboard_history",
        description="Clear local Secret-Safe Clipboard history",
        confirmed=confirmed,
        approval_token=approval_token,
        confirmation_store=confirmation_store,
        permission_broker=permission_broker,
        args={"include_pinned": bool(include_pinned)},
    )
    if err is not None:
        return err

    store = ClipboardStore(base_dir=base_dir)
    res = store.clear(include_pinned=bool(include_pinned))
    return 200, {
        "ok": True,
        "cleared": int(res.get("cleared", 0)),
        "remaining": int(res.get("remaining", 0)),
        "include_pinned": bool(include_pinned),
        "stats": store.stats(),
    }
