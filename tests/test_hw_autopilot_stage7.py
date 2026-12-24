"""Unit tests for Stage 7 Milestone 3: Hardware Autopilot (ADR 0025)."""

from __future__ import annotations

import unittest

from sios.hw_autopilot.planner import build_driver_plan, check_boot_safety
from sios.hw_autopilot.probe import HardwareSnapshot, detect_driver_gaps


NVIDIA_DESKTOP_LSPCI = """
01:00.0 VGA compatible controller [0300]: NVIDIA Corporation GA106 [GeForce RTX 3060] [10de:2504] (rev a1)
	Subsystem: Micro-Star International Co., Ltd. [MSI] Device [1462:397d]
	Kernel driver in use: nouveau
	Kernel modules: nvidiafb, nouveau
03:00.0 Network controller [0280]: Intel Corporation Wi-Fi 6 AX200 [8086:2723] (rev 1a)
	Kernel modules: iwlwifi
"""

INTEL_LAPTOP_LSPCI = """
00:02.0 VGA compatible controller [0300]: Intel Corporation TigerLake-LP GT2 [Iris Xe Graphics] [8086:9a49] (rev 01)
	Kernel driver in use: i915
00:1f.3 Multimedia audio controller [0401]: Intel Corporation Tiger Lake-LP Smart Sound Technology Audio Controller [8086:a0c8] (rev 20)
	Kernel modules: snd_hda_intel, snd_sof_pci_intel_tgl
"""

INTEL_LAPTOP_DMESG = """
[    4.120110] iwlwifi 0000:00:14.3: Direct firmware load for iwlwifi-QuZ-a0-hr-b0-77.ucode failed with error -2
[    4.850201] sof-audio-pci-intel-tgl 0000:00:1f.3: Direct firmware load for intel/sof/sof-tgl.ri failed with error -2
"""

OFFICE_AMD_LSPCI = """
03:00.0 VGA compatible controller [0300]: Advanced Micro Devices, Inc. [AMD/ATI] Navi 22 [Radeon RX 6700 XT] [1002:73df] (rev c1)
	Kernel driver in use: amdgpu
05:00.0 Network controller [0280]: Realtek Semiconductor Co., Ltd. RTL8852BE PCIe 802.11ax Wireless Network Controller [10ec:b852]
	Kernel modules: rtw89_8852be
"""

OFFICE_LSUSB = """
Bus 001 Device 004: ID 03f0:5617 HP, Inc LaserJet M110w Printer
Bus 001 Device 005: ID 04b8:014a Seiko Epson Corp. Perfection V39 Scanner
"""


class HardwareAutopilotTests(unittest.TestCase):
    def test_nvidia_desktop_detects_nouveau_and_wifi_with_boot_snapshot_guard(self) -> None:
        snap = HardwareSnapshot(lspci_nnk=NVIDIA_DESKTOP_LSPCI, installed_packages=set())
        findings = detect_driver_gaps(snap)
        pkgs = {p for f in findings for p in f.recommended_packages}
        self.assertIn("nvidia-driver", pkgs)
        self.assertIn("firmware-iwlwifi", pkgs)

        plan = build_driver_plan(findings, snap)
        self.assertEqual(plan.blockers, [])
        step_ids = [s.id for s in plan.steps]
        self.assertIn("hw.enable-nonfree", step_ids)
        self.assertIn("hw.pre-driver-snapshot", step_ids)
        nv_step = [s for s in plan.steps if "nvidia-driver" in s.params.get("packages", [])][0]
        self.assertTrue(nv_step.requires_confirmation)
        self.assertTrue(nv_step.requires_reboot)

    def test_boot_critical_driver_refused_without_fallback_and_snapshot(self) -> None:
        snap = HardwareSnapshot(
            lspci_nnk=NVIDIA_DESKTOP_LSPCI,
            installed_packages=set(),
            boot_fallback_ready=False,
            snapshot_capable=False,
        )
        safety = check_boot_safety(snap)
        self.assertFalse(safety.safe_to_modify_boot)
        plan = build_driver_plan(detect_driver_gaps(snap), snap)
        self.assertTrue(plan.blockers)
        # Non-boot-critical wifi firmware still allowed, NVIDIA driver skipped!
        planned_pkgs = {p for s in plan.steps for p in s.params.get("packages", [])}
        self.assertNotIn("nvidia-driver", planned_pkgs)
        self.assertIn("firmware-iwlwifi", planned_pkgs)

    def test_intel_laptop_dmesg_catches_sof_audio_and_iwlwifi(self) -> None:
        snap = HardwareSnapshot(
            lspci_nnk=INTEL_LAPTOP_LSPCI,
            dmesg=INTEL_LAPTOP_DMESG,
            installed_packages={"mesa-vulkan-drivers", "firmware-intel-graphics"},
        )
        findings = detect_driver_gaps(snap)
        pkgs = {p for f in findings for p in f.recommended_packages}
        self.assertIn("firmware-sof-signed", pkgs)
        self.assertIn("firmware-iwlwifi", pkgs)

    def test_amd_realtek_printer_scanner_fixture(self) -> None:
        snap = HardwareSnapshot(
            lspci_nnk=OFFICE_AMD_LSPCI,
            lsusb=OFFICE_LSUSB,
            lpinfo="network ipp://HP-LaserJet.local:631/ipp/print\n",
            scanimage="device 'airscan:e0:Epson' is a eSCL scanner\n",
            installed_packages=set(),
        )
        findings = detect_driver_gaps(snap)
        cats = {f.category for f in findings}
        self.assertTrue({"gpu", "wifi", "printer", "scanner"}.issubset(cats))
        pkgs = {p for f in findings for p in f.recommended_packages}
        self.assertIn("firmware-amd-graphics", pkgs)
        self.assertIn("firmware-realtek", pkgs)
        self.assertIn("cups", pkgs)
        self.assertIn("foomatic-db", pkgs)
        self.assertIn("sane-airscan", pkgs)

    def test_already_configured_machine_produces_empty_plan(self) -> None:
        snap = HardwareSnapshot(
            lspci_nnk=INTEL_LAPTOP_LSPCI,
            installed_packages={"mesa-vulkan-drivers", "firmware-intel-graphics", "firmware-sof-signed"},
        )
        findings = detect_driver_gaps(snap)
        self.assertEqual(findings, [])
        plan = build_driver_plan(findings, snap)
        self.assertEqual(plan.steps, [])
        self.assertTrue(plan.already_satisfied)


if __name__ == "__main__":
    unittest.main()
