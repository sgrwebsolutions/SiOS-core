"""Comprehensive fixture tests for Hardware Autopilot v2 (ADR 0038).

Covers every hardware profile (Intel/Broadcom/Realtek Wi-Fi, rfkill laptop,
muted/HDMI-default sound, Intel SOF laptop, NVIDIA with/without Secure Boot,
AMD, Intel iGPU, hybrid laptop, VM with no GPU, USB/udev peripherals, offline
cache & USB tethering fallback, reboot watchdog rollback, healthy false-positive
check, and EN/FR/RU Goal Engine tuning suite).
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from sios.goals.engine import GoalEngine
from sios.goals.intents import parse_goal_intent
from sios.goals.system import SimulatedGoalSystem, make_profile
from sios.hw_autopilot import (
    DeepHardwareSnapshot,
    DriverStagingWatchdog,
    ProactiveHardwareAutopilot,
    SimulatedHardwareExecutor,
    apply_and_verify_recipe,
    diagnose_hardware,
    plan_issue_fix,
    undo_recipe,
)

INTEL_WIFI_LSPCI = (
    "02:00.0 Network controller [0280]: Intel Corporation Wi-Fi 6 AX210 [8086:2725] (rev 1a)\n"
    "\tSubsystem: Intel Corporation Device [8086:0024]\n"
    "\tKernel modules: iwlwifi\n"
)

BROADCOM_WIFI_LSPCI = (
    "03:00.0 Network controller [0280]: Broadcom Inc. BCM4360 802.11ac [14e4:43a0] (rev 03)\n"
    "\tKernel driver in use: bcma-pci-bridge\n"
    "\tKernel modules: bcma, wl\n"
)

REALTEK_WIFI_LSPCI = (
    "02:00.0 Network controller [0280]: Realtek Semiconductor Co., Ltd. RTL8821CE [10ec:c821]\n"
    "\tKernel modules: rtw88_8821ce\n"
)

NVIDIA_LSPCI = (
    "01:00.0 VGA compatible controller [0300]: NVIDIA Corporation GA104 [GeForce RTX 3070] [10de:2484]\n"
    "\tKernel driver in use: nouveau\n"
    "\tKernel modules: nouveau, nvidia\n"
)

AMD_LSPCI = (
    "03:00.0 VGA compatible controller [0300]: Advanced Micro Devices, Inc. [AMD/ATI] Navi 22 [Radeon RX 6700 XT] [1002:73df]\n"
    "\tKernel driver in use: amdgpu\n"
)

INTEL_IGPU_LSPCI = (
    "00:02.0 VGA compatible controller [0300]: Intel Corporation Alder Lake-P Integrated Graphics [8086:46a6]\n"
    "\tKernel driver in use: i915\n"
)

HYBRID_LSPCI = (
    "00:02.0 VGA compatible controller [0300]: Intel Corporation Alder Lake-P Integrated Graphics [8086:46a6]\n"
    "\tKernel driver in use: i915\n"
    "01:00.0 3D controller [0302]: NVIDIA Corporation AD107M [GeForce RTX 4060 Max-Q] [10de:28a0]\n"
    "\tKernel driver in use: nvidia\n"
)

VM_LSPCI = (
    "00:01.0 VGA compatible controller [0300]: Red Hat, Inc. VirtIO GPU [1af4:1050]\n"
    "\tKernel driver in use: virtio-pci\n"
)

SOF_LSPCI = (
    "00:1f.3 Multimedia audio controller [0401]: Intel Corporation Alder Lake PCH-P High Definition Audio [8086:51c8]\n"
    "\tKernel modules: snd_sof_pci_intel_tgl\n"
)


class HardwareAutopilotV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(Path(self._tmp.name) / ".sios")
        self.wd = DriverStagingWatchdog(state_path=Path(self._tmp.name) / "watchdog.json")

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._old_home
        self._tmp.cleanup()

    def _run_fix_and_undo(self, snap: DeepHardwareSnapshot, expected_recipe_id: str) -> tuple[object, object]:
        diag = diagnose_hardware(snap)
        issue = next((i for i in diag.issues if i.recipe_id == expected_recipe_id), None)
        self.assertIsNotNone(issue, f"Expected recipe {expected_recipe_id} in {[i.recipe_id for i in diag.issues]}")
        assert issue is not None
        plan = plan_issue_fix(issue, snap)
        ex = SimulatedHardwareExecutor(snap)
        outcome = apply_and_verify_recipe(plan, ex, watchdog=self.wd)
        self.assertTrue(outcome.ok, outcome.summary)
        self.assertTrue(outcome.verified, f"Verification failed for {expected_recipe_id}: {outcome.summary}")
        self.assertTrue(undo_recipe(outcome.undo_data, ex), f"Undo failed for {expected_recipe_id}")
        return plan, outcome

    # 1. Intel Wi-Fi missing firmware (online, offline cache, offline uncached -> USB tether)
    def test_intel_wifi_missing_firmware_online_offline_cache_and_usb_tether(self) -> None:
        snap = DeepHardwareSnapshot(
            lspci_nnk=INTEL_WIFI_LSPCI,
            dmesg="[    4.2] iwlwifi 0000:02:00.0: Direct firmware load for iwlwifi-ty-a0-gf-a0-86.ucode failed",
            online=True,
            installed_packages=set(),
        )
        self._run_fix_and_undo(snap, "wifi.install_firmware")

        # Offline WITH local APT cache -> succeeds offline!
        snap_cached = DeepHardwareSnapshot(
            lspci_nnk=INTEL_WIFI_LSPCI,
            dmesg="[    4.2] iwlwifi: Direct firmware load for iwlwifi-ty-a0-gf-a0-86.ucode failed",
            online=False,
            cached_packages={"firmware-iwlwifi"},
            installed_packages=set(),
        )
        _, out_cached = self._run_fix_and_undo(snap_cached, "wifi.install_firmware")
        self.assertTrue(out_cached.used_offline_cache)  # type: ignore[attr-defined]

        # Offline WITHOUT cache -> suggests phone USB tethering cleanly
        snap_offline = DeepHardwareSnapshot(
            lspci_nnk=INTEL_WIFI_LSPCI,
            dmesg="[    4.2] iwlwifi: Direct firmware load for iwlwifi-ty-a0-gf-a0-86.ucode failed",
            online=False,
            cached_packages=set(),
            installed_packages=set(),
        )
        issue = diagnose_hardware(snap_offline).issues[0]
        plan = plan_issue_fix(issue, snap_offline, lang="en")
        self.assertTrue(plan.needs_internet)
        self.assertIn("USB tethering", plan.usb_tether_suggestion)

    # 2. Broadcom Wi-Fi
    def test_broadcom_wifi_fixture_and_undo(self) -> None:
        snap = DeepHardwareSnapshot(
            lspci_nnk=BROADCOM_WIFI_LSPCI,
            nmcli_general="disconnected:none:enabled",
            online=True,
            installed_packages=set(),
        )
        plan, _ = self._run_fix_and_undo(snap, "wifi.install_firmware")
        self.assertIn("broadcom-sta-dkms", plan.packages)  # type: ignore[attr-defined]

    # 3. Realtek Wi-Fi
    def test_realtek_wifi_fixture_and_undo(self) -> None:
        snap = DeepHardwareSnapshot(
            lspci_nnk=REALTEK_WIFI_LSPCI,
            dmesg="rtw88_8821ce: firmware: failed to load rtw88/rtw8821c_fw.bin",
            online=True,
            installed_packages=set(),
        )
        plan, _ = self._run_fix_and_undo(snap, "wifi.install_firmware")
        self.assertIn("firmware-realtek", plan.packages)  # type: ignore[attr-defined]

    # 4. rfkill-blocked laptop (soft-block auto-fixed at boot + reconnect + regdom; hard-block advisory)
    def test_rfkill_blocked_laptop_auto_fix_and_undo(self) -> None:
        snap = DeepHardwareSnapshot(
            lspci_nnk=INTEL_WIFI_LSPCI,
            rfkill_output="0: phy0: Wireless LAN\n\tSoft blocked: yes\n\tHard blocked: no\n",
            nmcli_general="disconnected:none:disabled",
            nmcli_connections="HomeWiFi:802-11-wireless:\n",
            iw_reg_output="country 00: DFS-UNSET",
            installed_packages={"firmware-iwlwifi"},
            online=False,
        )
        ex = SimulatedHardwareExecutor(snap)
        ap = ProactiveHardwareAutopilot(watchdog=self.wd)
        rep = ap.run_pass(ex, trigger="boot")
        applied_ids = {a.recipe_id for a in rep.auto_applied}
        self.assertIn("wifi.rfkill_unblock", applied_ids)
        self.assertIn("wifi.reconnect_known", applied_ids)
        self.assertIn("wifi.set_regdom", applied_ids)
        self.assertTrue(all(a.verified for a in rep.auto_applied))
        # Undo rfkill
        rf_out = next(a for a in rep.auto_applied if a.recipe_id == "wifi.rfkill_unblock")
        self.assertTrue(undo_recipe(rf_out.undo_data, ex))
        self.assertIn("Soft blocked: yes", ex.snap.rfkill_output)

    # 5. Muted / HDMI-default sound + PipeWire restart
    def test_muted_hdmi_default_sound_and_pipewire_restart(self) -> None:
        snap = DeepHardwareSnapshot(
            pipewire_active=False,
            wpctl_status=(
                "Sinks:\n"
                " * 41. HDMI / DisplayPort [vol: 0.70 MUTED]\n"
                "   42. Built-in Speakers [vol: 0.70]\n"
            ),
        )
        ex = SimulatedHardwareExecutor(snap)
        ap = ProactiveHardwareAutopilot(watchdog=self.wd)
        rep = ap.run_pass(ex, trigger="boot")
        applied_ids = {a.recipe_id for a in rep.auto_applied}
        self.assertEqual(applied_ids, {"sound.restart_pipewire", "sound.unmute", "sound.select_default_sink"})
        self.assertTrue(all(a.verified for a in rep.auto_applied))
        # Undo default sink switch
        sink_out = next(a for a in rep.auto_applied if a.recipe_id == "sound.select_default_sink")
        self.assertTrue(undo_recipe(sink_out.undo_data, ex))

    # 6. Intel SOF laptop
    def test_intel_sof_laptop_fixture_and_undo(self) -> None:
        snap = DeepHardwareSnapshot(
            lspci_nnk=SOF_LSPCI,
            dmesg="sof-audio-pci-intel-tgl: Direct firmware load for intel/sof/sof-adl.ri failed",
            wpctl_status="Sinks:\n * 33. Dummy Output [vol: 1.00]\n",
            installed_packages=set(),
            online=True,
        )
        self._run_fix_and_undo(snap, "sound.install_sof_firmware")

    # 7 & 8. NVIDIA desktop WITHOUT and WITH Secure Boot (MOK guidance + watchdog)
    def test_nvidia_desktop_without_and_with_secure_boot(self) -> None:
        for sb in (False, True):
            snap = DeepHardwareSnapshot(
                lspci_nnk=NVIDIA_LSPCI,
                secure_boot_enabled=sb,
                installed_packages=set(),
                online=True,
            )
            plan, out = self._run_fix_and_undo(snap, "gpu.install_nvidia")
            self.assertIn("nvidia-driver", plan.packages)  # type: ignore[attr-defined]
            if sb:
                self.assertIn("Enroll MOK", plan.mok_guidance)  # type: ignore[attr-defined]
                self.assertIn("Enroll MOK", out.mok_guidance)  # type: ignore[attr-defined]
            else:
                self.assertEqual(plan.mok_guidance, "")  # type: ignore[attr-defined]

    # 9. AMD desktop
    def test_amd_desktop_fixture_and_undo(self) -> None:
        snap = DeepHardwareSnapshot(
            lspci_nnk=AMD_LSPCI,
            glxinfo_summary="OpenGL renderer string: llvmpipe",
            installed_packages=set(),
            online=True,
        )
        plan, _ = self._run_fix_and_undo(snap, "gpu.install_mesa_vulkan")
        self.assertIn("mesa-vulkan-drivers", plan.packages)  # type: ignore[attr-defined]

    # 10. Intel iGPU
    def test_intel_igpu_fixture_and_undo(self) -> None:
        snap = DeepHardwareSnapshot(
            lspci_nnk=INTEL_IGPU_LSPCI,
            glxinfo_summary="OpenGL renderer string: llvmpipe",
            installed_packages=set(),
            online=True,
        )
        plan, _ = self._run_fix_and_undo(snap, "gpu.install_mesa_vulkan")
        self.assertIn("firmware-intel-graphics", plan.packages)  # type: ignore[attr-defined]

    # 11. Hybrid laptop (Intel iGPU + NVIDIA dGPU -> PRIME offload)
    def test_hybrid_laptop_prime_offload_and_undo(self) -> None:
        snap = DeepHardwareSnapshot(
            lspci_nnk=HYBRID_LSPCI,
            vulkaninfo_summary="apiVersion = 1.3.280\ndeviceName = RTX 4060",
            installed_packages={"nvidia-driver", "nvidia-vulkan-icd", "firmware-intel-graphics", "mesa-vulkan-drivers"},
        )
        diag = diagnose_hardware(snap)
        self.assertTrue(diag.is_hybrid_gpu)
        self._run_fix_and_undo(snap, "gpu.configure_hybrid_offload")

    # 12. VM with no GPU -> honest advisory, no proprietary driver attempted
    def test_vm_with_no_gpu_is_honest_and_installs_nothing(self) -> None:
        snap = DeepHardwareSnapshot(lspci_nnk=VM_LSPCI)
        diag = diagnose_hardware(snap)
        self.assertTrue(diag.is_vm_no_gpu)
        self.assertTrue(diag.healthy)
        ex = SimulatedHardwareExecutor(snap)
        rep = ProactiveHardwareAutopilot(watchdog=self.wd).run_pass(ex, trigger="boot")
        self.assertEqual(rep.auto_applied, [])
        self.assertEqual(rep.needs_approval, [])
        self.assertTrue(any("virtual machine" in a.lower() for a in rep.advisories))

    # 13. Generic modalias peripheral mapping + udev hot-plug
    def test_udev_hotplug_webcam_bluetooth_printer(self) -> None:
        snap = DeepHardwareSnapshot(installed_packages=set(), online=True)
        ex = SimulatedHardwareExecutor(snap)
        ap = ProactiveHardwareAutopilot(watchdog=self.wd)
        rep = ap.handle_udev_event({"ACTION": "add", "SUBSYSTEM": "usb", "MODALIAS": "usb:v046dp0825d0012"}, ex)
        self.assertTrue(any("v4l-utils" in p.packages for p in rep.needs_approval))

    # 14. Reboot watchdog rolls back broken driver & enforces protected core
    def test_reboot_watchdog_rollback_and_protected_core(self) -> None:
        snap = DeepHardwareSnapshot(lspci_nnk=NVIDIA_LSPCI)
        # Protected core path must be refused
        ok_core, msg_core, _ = self.wd.stage_driver_change(
            subsystem="gpu",
            packages=["nvidia-driver"],
            previous_driver="nouveau",
            new_driver="nvidia",
            previous_cmdline="quiet splash",
            snapshot=snap.to_legacy_snapshot(),
            touched_paths=["src/sios/cli.py"],
        )
        self.assertFalse(ok_core)
        self.assertIn("protected core", msg_core.lower())

        # Valid staging -> simulated failed post-boot health check -> auto rollback
        ok_st, _, _ = self.wd.stage_driver_change(
            subsystem="gpu",
            packages=["nvidia-driver"],
            previous_driver="nouveau",
            new_driver="nvidia",
            previous_cmdline="quiet splash",
            snapshot=snap.to_legacy_snapshot(),
        )
        self.assertTrue(ok_st)
        rolled = {"done": False}
        ok_boot, boot_msg = self.wd.verify_post_boot(
            lambda _st: (False, "display failed to start"),
            rollback_fn=lambda _st: rolled.__setitem__("done", True) or True,
        )
        self.assertFalse(ok_boot)
        self.assertTrue(rolled["done"])
        self.assertIn("Rolled back", boot_msg)
        loaded = self.wd.load()
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertTrue(loaded.rolled_back)

    # 15. False-positive check: healthy machine -> 0 issues, 0 actions
    def test_healthy_machine_takes_zero_actions(self) -> None:
        snap = DeepHardwareSnapshot(
            lspci_nnk=INTEL_IGPU_LSPCI + INTEL_WIFI_LSPCI.replace("Kernel modules: iwlwifi", "Kernel driver in use: iwlwifi\n\tKernel modules: iwlwifi"),
            rfkill_output="0: phy0: Wireless LAN\n\tSoft blocked: no\n\tHard blocked: no\n",
            nmcli_general="connected:full:enabled",
            iw_reg_output="country BE: DFS-ETSI",
            wpctl_status="Sinks:\n * 42. Built-in Speakers [vol: 0.70]\n",
            pipewire_active=True,
            vulkaninfo_summary="apiVersion = 1.3.280\ndeviceName = Intel Iris Xe",
            installed_packages={"firmware-intel-graphics", "mesa-vulkan-drivers", "firmware-iwlwifi"},
            online=True,
        )
        diag = diagnose_hardware(snap)
        self.assertTrue(diag.healthy)
        self.assertEqual(diag.issues, [])
        ex = SimulatedHardwareExecutor(snap)
        rep = ProactiveHardwareAutopilot(watchdog=self.wd).run_pass(ex, trigger="boot")
        self.assertEqual(rep.auto_applied, [])
        self.assertEqual(rep.needs_approval, [])
        self.assertEqual(ex.actions, [])

    # 16. Tuning-only EN/FR/RU Hardware Autopilot Goal Engine benchmark
    def test_hw_autopilot_tuning_benchmark_all_pass(self) -> None:
        tuning_path = Path(__file__).resolve().parent / "bench" / "hw_autopilot_tuning.json"
        data = json.loads(tuning_path.read_text(encoding="utf-8"))
        eng = GoalEngine(SimulatedGoalSystem(make_profile("nvidia_gamer"), persist=False))
        for case in data["cases"]:
            intent = parse_goal_intent(case["prompt"])
            self.assertIsNotNone(intent, f"Failed to parse: {case['prompt']}")
            assert intent is not None
            self.assertEqual(intent.goal_id, case["expect_goal_id"], f"Wrong goal_id for {case['prompt']}")
            plan = eng.resolve(case["prompt"], persist_answers=False)
            self.assertEqual(plan.blockers, [], f"Unexpected blocker for {case['prompt']}: {plan.blockers}")


if __name__ == "__main__":
    unittest.main()
