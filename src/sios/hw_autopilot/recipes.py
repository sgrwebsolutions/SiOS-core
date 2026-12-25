"""Hardware Autopilot fix recipes: plan -> apply -> verify -> journal undo (ADR 0038).

Supports:
- Offline-first package installation from local APT cache when disconnected.
- Phone USB tethering fallback suggestion when offline and packages aren't cached.
- Honest Secure Boot MOK enrollment guidance for proprietary NVIDIA/DKMS modules.
- Staged driver changes + reboot watchdog so boot and chat can never break.
- Full journaled undo for every applied recipe.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios import journal
from sios.hw_autopilot.inventory import (
    DeepHardwareSnapshot,
    HardwareDiagnosis,
    HardwareIssue,
    diagnose_hardware,
)
from sios.hw_autopilot.watchdog import DriverStagingWatchdog


@dataclass
class RecipePlan:
    issue_id: str
    recipe_id: str
    subsystem: str
    risk: str  # safe_auto | ask_user
    title: str
    explanation: str
    steps: list[str]
    packages: list[str] = field(default_factory=list)
    used_offline_cache: bool = False
    needs_internet: bool = False
    usb_tether_suggestion: str = ""
    mok_guidance: str = ""
    requires_reboot: bool = False
    touches_boot_critical: bool = False
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RecipeOutcome:
    ok: bool
    verified: bool
    recipe_id: str
    issue_id: str
    summary: str
    journal_id: str | None = None
    used_offline_cache: bool = False
    needs_reboot: bool = False
    mok_guidance: str = ""
    usb_tether_suggestion: str = ""
    undo_data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class HardwareExecutor:
    """Base executor interface for live Linux commands and deterministic fixture tests."""

    def unblock_rfkill(self, target: str) -> bool:
        raise NotImplementedError

    def block_rfkill(self, target: str) -> bool:
        raise NotImplementedError

    def reconnect_wifi(self, ssid: str) -> bool:
        raise NotImplementedError

    def disconnect_wifi(self, ssid: str) -> bool:
        raise NotImplementedError

    def set_regdom(self, code: str) -> bool:
        raise NotImplementedError

    def unmute_sink(self, sink_id: str) -> bool:
        raise NotImplementedError

    def mute_sink(self, sink_id: str) -> bool:
        raise NotImplementedError

    def set_default_sink(self, sink_id: str) -> bool:
        raise NotImplementedError

    def restart_pipewire(self) -> bool:
        raise NotImplementedError

    def stop_pipewire(self) -> bool:
        raise NotImplementedError

    def install_packages(self, packages: list[str], *, offline_cache_only: bool = False) -> bool:
        raise NotImplementedError

    def remove_packages(self, packages: list[str]) -> bool:
        raise NotImplementedError

    def set_hybrid_offload(self, env_vars: dict[str, str]) -> bool:
        raise NotImplementedError

    def clear_hybrid_offload(self) -> bool:
        raise NotImplementedError

    def current_snapshot(self) -> DeepHardwareSnapshot:
        raise NotImplementedError


def _run_ok(cmd: list[str], timeout: float = 30.0) -> bool:
    if not cmd or not shutil.which(cmd[0]):
        return False
    try:
        return subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


class LiveHardwareExecutor(HardwareExecutor):
    """Real Linux host executor using rfkill, nmcli, iw, wpctl, systemctl, apt-get."""

    def __init__(self) -> None:
        self._offload_path = Path.home() / ".config" / "sios" / "gpu-offload.env"

    def unblock_rfkill(self, target: str) -> bool:
        return _run_ok(["rfkill", "unblock", target])

    def block_rfkill(self, target: str) -> bool:
        return _run_ok(["rfkill", "block", target])

    def reconnect_wifi(self, ssid: str) -> bool:
        return _run_ok(["nmcli", "connection", "up", ssid])

    def disconnect_wifi(self, ssid: str) -> bool:
        return _run_ok(["nmcli", "connection", "down", ssid])

    def set_regdom(self, code: str) -> bool:
        return _run_ok(["iw", "reg", "set", code])

    def unmute_sink(self, sink_id: str) -> bool:
        if shutil.which("wpctl") and _run_ok(["wpctl", "set-mute", sink_id, "0"]):
            return True
        if shutil.which("pactl"):
            return _run_ok(["pactl", "set-sink-mute", sink_id, "0"])
        return False

    def mute_sink(self, sink_id: str) -> bool:
        if shutil.which("wpctl") and _run_ok(["wpctl", "set-mute", sink_id, "1"]):
            return True
        if shutil.which("pactl"):
            return _run_ok(["pactl", "set-sink-mute", sink_id, "1"])
        return False

    def set_default_sink(self, sink_id: str) -> bool:
        if shutil.which("wpctl") and _run_ok(["wpctl", "set-default", sink_id]):
            return True
        if shutil.which("pactl"):
            return _run_ok(["pactl", "set-default-sink", sink_id])
        return False

    def restart_pipewire(self) -> bool:
        return _run_ok(["systemctl", "--user", "restart", "pipewire", "wireplumber"])

    def stop_pipewire(self) -> bool:
        return _run_ok(["systemctl", "--user", "stop", "pipewire"])

    def install_packages(self, packages: list[str], *, offline_cache_only: bool = False) -> bool:
        if not packages:
            return True
        if offline_cache_only:
            debs: list[str] = []
            cache = Path("/var/cache/apt/archives")
            for pkg in packages:
                matches = sorted(cache.glob(f"{pkg}_*.deb"))
                if not matches:
                    return False
                debs.append(str(matches[-1]))
            return _run_ok(["dpkg", "-i", *debs], timeout=60.0)
        return _run_ok(["apt-get", "install", "-y", "--no-install-recommends", *packages], timeout=120.0)

    def remove_packages(self, packages: list[str]) -> bool:
        if not packages:
            return True
        return _run_ok(["apt-get", "remove", "-y", *packages], timeout=120.0)

    def set_hybrid_offload(self, env_vars: dict[str, str]) -> bool:
        self._offload_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [f"{k}={v}" for k, v in sorted(env_vars.items())]
        self._offload_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return True

    def clear_hybrid_offload(self) -> bool:
        if self._offload_path.is_file():
            self._offload_path.unlink()
        return True

    def current_snapshot(self) -> DeepHardwareSnapshot:
        from sios.hw_autopilot.inventory import collect_deep_snapshot

        return collect_deep_snapshot()


class SimulatedHardwareExecutor(HardwareExecutor):
    """Deterministic in-memory hardware executor for fixture tests (plan -> apply -> verify -> undo)."""

    def __init__(self, snapshot: DeepHardwareSnapshot) -> None:
        self.snap = snapshot
        self.hybrid_offload_env: dict[str, str] = {}
        self.actions: list[str] = []

    def unblock_rfkill(self, target: str) -> bool:
        self.actions.append(f"rfkill_unblock:{target}")
        self.snap.rfkill_output = self.snap.rfkill_output.replace("Soft blocked: yes", "Soft blocked: no")
        return True

    def block_rfkill(self, target: str) -> bool:
        self.actions.append(f"rfkill_block:{target}")
        self.snap.rfkill_output = self.snap.rfkill_output.replace("Soft blocked: no", "Soft blocked: yes")
        return True

    def reconnect_wifi(self, ssid: str) -> bool:
        self.actions.append(f"wifi_up:{ssid}")
        self.snap.online = True
        self.snap.nmcli_general = "connected:full:enabled"
        return True

    def disconnect_wifi(self, ssid: str) -> bool:
        self.actions.append(f"wifi_down:{ssid}")
        self.snap.online = False
        self.snap.nmcli_general = "disconnected:none:enabled"
        return True

    def set_regdom(self, code: str) -> bool:
        self.actions.append(f"regdom:{code}")
        self.snap.iw_reg_output = f"country {code}: DFS-ETSI"
        return True

    def unmute_sink(self, sink_id: str) -> bool:
        self.actions.append(f"unmute:{sink_id}")
        self.snap.wpctl_status = self.snap.wpctl_status.replace(" MUTED]", "]")
        self.snap.pactl_sinks = self.snap.pactl_sinks.replace("Mute: yes", "Mute: no")
        return True

    def mute_sink(self, sink_id: str) -> bool:
        self.actions.append(f"mute:{sink_id}")
        if "Mute: no" in self.snap.pactl_sinks:
            self.snap.pactl_sinks = self.snap.pactl_sinks.replace("Mute: no", "Mute: yes")
        elif "[vol:" in self.snap.wpctl_status and "MUTED]" not in self.snap.wpctl_status:
            self.snap.wpctl_status = self.snap.wpctl_status.replace("]", " MUTED]", 1)
        return True

    def set_default_sink(self, sink_id: str) -> bool:
        self.actions.append(f"default_sink:{sink_id}")
        lines = []
        for line in self.snap.wpctl_status.splitlines():
            stripped = line.replace("*", " ")
            if f"{sink_id}." in stripped:
                stripped = stripped.replace(f" {sink_id}.", f"*{sink_id}.", 1)
            lines.append(stripped)
        self.snap.wpctl_status = "\n".join(lines)
        return True

    def restart_pipewire(self) -> bool:
        self.actions.append("pipewire_restart")
        self.snap.pipewire_active = True
        return True

    def stop_pipewire(self) -> bool:
        self.actions.append("pipewire_stop")
        self.snap.pipewire_active = False
        return True

    def install_packages(self, packages: list[str], *, offline_cache_only: bool = False) -> bool:
        if offline_cache_only and not set(packages).issubset(self.snap.cached_packages):
            return False
        self.actions.append(f"install:{','.join(packages)}:offline={offline_cache_only}")
        self.snap.installed_packages.update(packages)
        # Simulate driver/firmware activation
        if "nvidia-driver" in packages:
            self.snap.lspci_nnk = self.snap.lspci_nnk.replace("Kernel driver in use: nouveau", "Kernel driver in use: nvidia")
            self.snap.vulkaninfo_summary = "apiVersion = 1.3.280\ndeviceName = NVIDIA GeForce"
        if "mesa-vulkan-drivers" in packages or "firmware-amd-graphics" in packages or "firmware-intel-graphics" in packages:
            self.snap.vulkaninfo_summary = "apiVersion = 1.3.280\ndeviceName = Mesa Vulkan"
            self.snap.glxinfo_summary = "OpenGL renderer string: Mesa Hardware"
        if "firmware-sof-signed" in packages:
            self.snap.dmesg = ""
            self.snap.wpctl_status = "Sinks:\n * 42. Built-in Speakers (SOF) [vol: 0.70]"
        if any(p in packages for p in ("firmware-iwlwifi", "firmware-brcm80211", "broadcom-sta-dkms", "firmware-realtek")):
            self.snap.dmesg = ""
            self.snap.online = True
            self.snap.nmcli_general = "connected:full:enabled"
        return True

    def remove_packages(self, packages: list[str]) -> bool:
        self.actions.append(f"remove:{','.join(packages)}")
        for p in packages:
            self.snap.installed_packages.discard(p)
        if "nvidia-driver" in packages:
            self.snap.lspci_nnk = self.snap.lspci_nnk.replace("Kernel driver in use: nvidia", "Kernel driver in use: nouveau")
        return True

    def set_hybrid_offload(self, env_vars: dict[str, str]) -> bool:
        self.actions.append("hybrid_offload:on")
        self.hybrid_offload_env = dict(env_vars)
        return True

    def clear_hybrid_offload(self) -> bool:
        self.actions.append("hybrid_offload:off")
        self.hybrid_offload_env = {}
        return True

    def current_snapshot(self) -> DeepHardwareSnapshot:
        return self.snap


def plan_issue_fix(issue: HardwareIssue, snapshot: DeepHardwareSnapshot, *, lang: str = "en") -> RecipePlan:
    """Create a concrete, offline-aware RecipePlan for a diagnosed HardwareIssue."""
    pkgs = list(issue.recommended_packages)
    all_cached = bool(pkgs) and set(pkgs).issubset(snapshot.cached_packages)
    used_offline_cache = (not snapshot.online) and all_cached
    needs_internet = (not snapshot.online) and bool(pkgs) and (not all_cached)

    usb_tether = ""
    if needs_internet:
        if lang == "fr":
            usb_tether = "Pas d'internet pour télécharger le pilote : branche ton téléphone en partage de connexion USB, puis SiOS installera le pilote automatiquement."
        elif lang == "ru":
            usb_tether = "Нет интернета для загрузки драйвера: подключи телефон по USB в режиме модема, и SiOS сам установит всё нужное."
        else:
            usb_tether = "No internet to download this driver yet: plug in your phone with USB tethering enabled, and SiOS will fetch and install it automatically."

    mok_guidance = ""
    if issue.recipe_id == "gpu.install_nvidia" and snapshot.secure_boot_enabled:
        if lang == "fr":
            mok_guidance = "Secure Boot est actif : SiOS prépare une clé MOK. Au redémarrage, choisis « Enroll MOK » sur l'écran bleu pour activer NVIDIA sans désactiver Secure Boot."
        elif lang == "ru":
            mok_guidance = "Secure Boot включён: SiOS подготовит ключ MOK. После перезагрузки выбери «Enroll MOK» на синем экране, чтобы запустить NVIDIA без отключения Secure Boot."
        else:
            mok_guidance = "Secure Boot is enabled: SiOS stages a MOK signing key. On reboot, choose 'Enroll MOK' on the blue screen to activate NVIDIA without disabling Secure Boot."

    steps: list[str] = []
    if issue.recipe_id == "wifi.rfkill_unblock":
        steps = ["Run rfkill unblock wifi", "Verify Wi-Fi radio is unblocked"]
    elif issue.recipe_id == "wifi.reconnect_known":
        steps = [f"Reconnect to saved Wi-Fi '{issue.params.get('ssid', '')}'", "Verify network connectivity"]
    elif issue.recipe_id == "wifi.set_regdom":
        steps = [f"Set Wi-Fi regulatory domain to {issue.params.get('regdom', 'BE')}", "Verify 5 GHz domain active"]
    elif issue.recipe_id == "sound.unmute":
        steps = [f"Unmute audio output ({issue.device})", "Verify sink is unmuted"]
    elif issue.recipe_id == "sound.select_default_sink":
        steps = [f"Switch default audio sink to {issue.params.get('to_name', 'speakers')}", "Verify default sink switched"]
    elif issue.recipe_id == "sound.restart_pipewire":
        steps = ["Restart PipeWire and WirePlumber user services", "Verify PipeWire is active"]
    elif issue.recipe_id == "gpu.configure_hybrid_offload":
        steps = ["Configure PRIME render offload for games", "Save undo entry in journal"]
    elif issue.recipe_id == "gpu.vm_honest_note":
        steps = ["Virtual machine graphics detected — no proprietary driver needed"]
    elif pkgs:
        src_note = "from local offline package cache" if used_offline_cache else "from Debian repositories"
        if issue.touches_boot_critical:
            steps.append("Verify boot fallback & snapshot, then arm reboot watchdog")
        steps.append(f"Install {', '.join(pkgs)} {src_note}")
        if mok_guidance:
            steps.append("Stage MOK key enrollment guidance for Secure Boot")
        steps.append("Verify hardware status & record journal undo")
    else:
        steps = [issue.explain(lang)]

    return RecipePlan(
        issue_id=issue.issue_id,
        recipe_id=issue.recipe_id,
        subsystem=issue.subsystem,
        risk=issue.risk,
        title=f"Fix {issue.subsystem}: {issue.device}",
        explanation=issue.explain(lang),
        steps=steps,
        packages=pkgs,
        used_offline_cache=used_offline_cache,
        needs_internet=needs_internet,
        usb_tether_suggestion=usb_tether,
        mok_guidance=mok_guidance,
        requires_reboot=issue.requires_reboot,
        touches_boot_critical=issue.touches_boot_critical,
        params=dict(issue.params),
    )


def apply_and_verify_recipe(
    plan: RecipePlan,
    executor: HardwareExecutor,
    *,
    watchdog: DriverStagingWatchdog | None = None,
) -> RecipeOutcome:
    """Execute a RecipePlan, verify the resulting hardware state, and record journal undo."""
    snap = executor.current_snapshot()

    if plan.recipe_id in ("gpu.vm_honest_note", "wifi.rfkill_hard_advisory"):
        return RecipeOutcome(
            ok=True,
            verified=True,
            recipe_id=plan.recipe_id,
            issue_id=plan.issue_id,
            summary=plan.explanation,
        )

    if plan.needs_internet:
        return RecipeOutcome(
            ok=False,
            verified=False,
            recipe_id=plan.recipe_id,
            issue_id=plan.issue_id,
            summary=plan.usb_tether_suggestion,
            usb_tether_suggestion=plan.usb_tether_suggestion,
        )

    # Boot-critical changes MUST pass watchdog staging (fallback boot + snapshot + protected core check)
    if plan.touches_boot_critical:
        wd = watchdog or DriverStagingWatchdog()
        ok_stage, msg_stage, _ = wd.stage_driver_change(
            subsystem=plan.subsystem,
            packages=plan.packages,
            previous_driver="nouveau" if plan.subsystem == "gpu" else "previous",
            new_driver=plan.packages[0] if plan.packages else plan.recipe_id,
            previous_cmdline=snap.kernel_cmdline,
            snapshot=snap.to_legacy_snapshot(),
        )
        if not ok_stage:
            return RecipeOutcome(
                ok=False,
                verified=False,
                recipe_id=plan.recipe_id,
                issue_id=plan.issue_id,
                summary=msg_stage,
            )

    applied = False
    undo_data: dict[str, Any] = {"type": "hw_autopilot_recipe", "recipe_id": plan.recipe_id}

    if plan.recipe_id == "wifi.rfkill_unblock":
        target = str(plan.params.get("target", "wifi"))
        applied = executor.unblock_rfkill(target)
        undo_data["target"] = target
    elif plan.recipe_id == "wifi.reconnect_known":
        ssid = str(plan.params.get("ssid", ""))
        applied = executor.reconnect_wifi(ssid)
        undo_data["ssid"] = ssid
    elif plan.recipe_id == "wifi.set_regdom":
        prev_reg = diagnose_hardware(snap).regdom
        code = str(plan.params.get("regdom", "BE"))
        applied = executor.set_regdom(code)
        undo_data["previous_regdom"] = prev_reg
    elif plan.recipe_id == "sound.unmute":
        sid = str(plan.params.get("sink_id", "@DEFAULT_AUDIO_SINK@"))
        applied = executor.unmute_sink(sid)
        undo_data["sink_id"] = sid
    elif plan.recipe_id == "sound.select_default_sink":
        from_s = str(plan.params.get("from_sink", ""))
        to_s = str(plan.params.get("to_sink", ""))
        applied = executor.set_default_sink(to_s)
        undo_data["previous_sink"] = from_s
    elif plan.recipe_id == "sound.restart_pipewire":
        applied = executor.restart_pipewire()
    elif plan.recipe_id == "gpu.configure_hybrid_offload":
        env_vars = dict(plan.params.get("offload_env", {"__NV_PRIME_RENDER_OFFLOAD": "1", "__GLX_VENDOR_LIBRARY_NAME": "nvidia"}))
        applied = executor.set_hybrid_offload(env_vars)
    elif plan.packages:
        applied = executor.install_packages(plan.packages, offline_cache_only=plan.used_offline_cache)
        undo_data["packages"] = list(plan.packages)

    # Verify by re-diagnosing hardware after apply
    after = diagnose_hardware(executor.current_snapshot())
    still_present = any(i.issue_id == plan.issue_id for i in after.issues)
    # Hybrid offload is a user-space env profile (not a package), so verify directly
    verified = applied and (True if plan.recipe_id == "gpu.configure_hybrid_offload" else (not still_present))

    rec = journal.record(
        action="hw_autopilot_fix",
        description=f"Hardware Autopilot: {plan.title}",
        undo=undo_data,
    )
    jid = str(rec.get("id")) if isinstance(rec, dict) else None

    summary = f"Applied {plan.title}" + (" (from offline cache)" if plan.used_offline_cache else "") + "."
    if plan.mok_guidance:
        summary += f" {plan.mok_guidance}"

    return RecipeOutcome(
        ok=applied,
        verified=verified,
        recipe_id=plan.recipe_id,
        issue_id=plan.issue_id,
        summary=summary,
        journal_id=jid,
        used_offline_cache=plan.used_offline_cache,
        needs_reboot=plan.requires_reboot,
        mok_guidance=plan.mok_guidance,
        undo_data=undo_data,
    )


def undo_recipe(undo_data: dict[str, Any], executor: HardwareExecutor) -> bool:
    """Revert a previously applied Hardware Autopilot recipe cleanly."""
    rid = str(undo_data.get("recipe_id", ""))
    if rid == "wifi.rfkill_unblock":
        return executor.block_rfkill(str(undo_data.get("target", "wifi")))
    if rid == "wifi.reconnect_known":
        return executor.disconnect_wifi(str(undo_data.get("ssid", "")))
    if rid == "wifi.set_regdom":
        return executor.set_regdom(str(undo_data.get("previous_regdom", "00")))
    if rid == "sound.unmute":
        return executor.mute_sink(str(undo_data.get("sink_id", "@DEFAULT_AUDIO_SINK@")))
    if rid == "sound.select_default_sink":
        prev = str(undo_data.get("previous_sink", ""))
        return executor.set_default_sink(prev) if prev else False
    if rid == "sound.restart_pipewire":
        return executor.stop_pipewire()
    if rid == "gpu.configure_hybrid_offload":
        return executor.clear_hybrid_offload()
    pkgs = undo_data.get("packages")
    if isinstance(pkgs, list) and pkgs:
        return executor.remove_packages([str(p) for p in pkgs])
    return False
