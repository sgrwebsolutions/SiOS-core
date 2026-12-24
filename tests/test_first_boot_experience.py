"""Automated tests for the complete SiOS First-Boot Experience (ADR 0033)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from sios.ants.settings import get_level as get_ants_level
from sios.config import load_config
from sios.first_boot import (
    ANTS_HONEST_SUMMARY,
    FIRST_BOOT_SCAN_BEATS,
    FirstBootFlow,
    FirstBootStep,
    HardwareScanResult,
    run_first_boot_cli,
    run_hardware_scan,
    should_run_first_boot,
)
from sios.hardware import HardwareProfile
from sios.install.checks import (
    check_ext4_state,
    detect_old_os_boot,
    parse_dumpe2fs_block_size,
    parse_os_prober,
    parse_resize2fs_min_blocks,
)
from sios.install.grub import generate_grub_cfg, generate_grub_theme_txt, parse_menu_entries
from sios.install.planner import GIB, PartitionInfo, build_smart_plan, format_plan_plain_words
from sios.install.ui import build_installer_screen, format_plain_plan_preview
from sios.ui.state import UIController, UIScreen
from sios.voice.config import load_voice_settings


class TestInstallerSmartPartitionAndGrub(unittest.TestCase):
    def test_installer_asks_exactly_one_question_with_two_choices(self) -> None:
        screen = build_installer_screen()
        self.assertEqual([c.id for c in screen.choices], ["alongside", "replace"])
        self.assertIn("YES", screen.replace_warning)

    def test_ext4_state_parsing_clean_and_dirty(self) -> None:
        dump_clean = (
            "Filesystem state:         clean\n"
            "Block count:              524288\n"
            "Free blocks:              498004\n"
            "Block size:               4096\n"
        )
        meta = parse_dumpe2fs_block_size(dump_clean)
        self.assertEqual(meta["block_size"], 4096)
        self.assertEqual(meta["block_count"], 524288)
        self.assertEqual(parse_resize2fs_min_blocks("Estimated minimum size of the filesystem: 26333"), 26333)

        ok = check_ext4_state(
            "/dev/sda2",
            dumpe2fs_output=dump_clean,
            resize2fs_output="Estimated minimum size of the filesystem: 26333",
        )
        self.assertEqual(ok.status, "ok")
        self.assertIsInstance(ok.details["min_bytes"], int)
        self.assertGreater(ok.details["min_bytes"], 26333 * 4096)

        dump_dirty = dump_clean.replace("clean", "not clean")
        blocked = check_ext4_state("/dev/sda2", dumpe2fs_output=dump_dirty)
        self.assertEqual(blocked.status, "block")
        self.assertIn("fsck", (blocked.fix or "").lower())

    def test_alongside_plan_shrinks_ext4_and_never_deletes_partitions(self) -> None:
        parts = [
            PartitionInfo("/dev/nvme0n1p1", 1, 1 * 1024**2, 512 * 1024**2, "vfat", "ESP", is_esp=True),
            PartitionInfo("/dev/nvme0n1p2", 2, 513 * 1024**2, 240 * GIB, "ext4", "Ubuntu", used_bytes=40 * GIB),
        ]
        plan = build_smart_plan("alongside", "/dev/nvme0n1", 250 * GIB, parts)
        self.assertTrue(plan.ok)
        self.assertEqual(plan.deleted_partitions, [])
        self.assertTrue(plan.reuse_esp)
        self.assertEqual(plan.boot_menu, ["SiOS", "Your old OS"])
        self.assertEqual(plan.shrink_partition["fstype"], "ext4")
        self.assertTrue(any("resize2fs" in s for s in plan.steps))

        plain = format_plain_plan_preview(plan)
        self.assertIn("none of your files will be deleted", plain)
        self.assertIn("'SiOS' and 'Your old OS'", plain)
        self.assertIn("Dry-run only", plain)

    def test_apfs_returns_honest_guidance(self) -> None:
        parts = [
            PartitionInfo("/dev/sda1", 1, 1 * 1024**2, 512 * 1024**2, "vfat", "EFI", is_esp=True),
            PartitionInfo("/dev/sda2", 2, 513 * 1024**2, 240 * GIB, "apfs", "Macintosh HD", used_bytes=100 * GIB),
        ]
        plan = build_smart_plan("alongside", "/dev/sda", 250 * GIB, parts)
        self.assertFalse(plan.ok)
        self.assertIn("APFS", plan.error or "")
        self.assertIn("Disk Utility", plan.error or "")

    def test_plain_words_shows_bitlocker_blocker_guidance(self) -> None:
        parts = [PartitionInfo("/dev/sda1", 1, 1 * 1024**2, 200 * GIB, "ntfs", "Windows", used_bytes=50 * GIB)]
        plan = build_smart_plan("alongside", "/dev/sda", 200 * GIB, parts)
        prechecks = {
            "blocked": True,
            "items": [
                {
                    "name": "bitlocker",
                    "status": "block",
                    "message": "BitLocker encryption detected on /dev/sda1.",
                    "fix": "Turn off BitLocker in Windows Settings or confirm you have your recovery key.",
                }
            ],
        }
        plain = format_plan_plain_words(plan, prechecks=prechecks)
        self.assertIn("BitLocker", plain)
        self.assertIn("How to fix:", plain)
        self.assertIn("Nothing on your disk was touched.", plain)

    def test_os_prober_and_old_os_boot_detection(self) -> None:
        probed = parse_os_prober("/dev/sda1@/EFI/Microsoft/Boot/bootmgfw.efi:Windows Boot Manager:Windows:efi\n")
        self.assertEqual(len(probed), 1)
        self.assertEqual(probed[0]["kind"], "windows")

        info = detect_old_os_boot(None, os_prober_output="/dev/nvme0n1p2:Ubuntu 24.04 LTS:Ubuntu:linux\n")
        self.assertEqual(info["name"], "Ubuntu 24.04 LTS")
        self.assertEqual(info["kind"], "linux")

    def test_grub_cfg_theme_and_linux_direct_old_os_entries(self) -> None:
        cfg_dual = generate_grub_cfg(
            root_uuid="SIOS-UUID",
            dual_boot=True,
            esp_uuid=None,
            old_os_efi_path=None,
            old_os_linux_uuid="OLD-LINUX-UUID",
            theme_path="/@/boot/grub/themes/sios/theme.txt",
        )
        self.assertEqual(parse_menu_entries(cfg_dual), ["SiOS", "Your old OS"])
        self.assertIn("OLD-LINUX-UUID", cfg_dual)
        self.assertIn("set theme=/@/boot/grub/themes/sios/theme.txt", cfg_dual)
        self.assertIn('title-text: "SiOS"', generate_grub_theme_txt())

        cfg_replace = generate_grub_cfg(root_uuid="SIOS-UUID", dual_boot=False, serial_console=True)
        self.assertEqual(parse_menu_entries(cfg_replace), ["SiOS"])
        self.assertIn("serial --speed=115200", cfg_replace)


class TestFirstBootExperience(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sios-test-fb-")
        self._orig_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = self._tmp.name

    def tearDown(self) -> None:
        if self._orig_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._orig_home
        self._tmp.cleanup()

    def test_hardware_scan_produces_friendly_summary_not_technical_dump(self) -> None:
        hw = HardwareProfile(
            hostname="test-pc",
            os_name="Linux",
            os_version="13",
            kernel="6.12",
            arch="x86_64",
            cpu_model="Test CPU",
            cpu_cores=8,
            cpu_threads=16,
            ram_mb=16384,
            ram_available_mb=12000,
            gpus=[],
            storage_total_gb=256.0,
            storage_free_gb=120.0,
        )
        scan = run_hardware_scan(
            hw=hw,
            audio_probe=lambda: (True, ["speakers"]),
            mic_probe=lambda: (True, ["USB Mic"]),
            net_probe=lambda: (True, ["eth0"]),
            run_autopilot=False,
        )
        self.assertIn(scan.comfort_tier, ("standard", "performance"))
        self.assertTrue(scan.audio_available)
        self.assertTrue(scan.mic_available)
        self.assertTrue(scan.network_online)
        self.assertEqual(scan.friendly_beats, list(FIRST_BOOT_SCAN_BEATS))
        self.assertIn("8 cores", scan.friendly_summary)
        self.assertIn("Sound & mic ready", scan.friendly_summary)
        self.assertNotIn("lspci", scan.friendly_summary.lower())

    def test_alongside_flow_offers_import_once_and_persists_choices(self) -> None:
        self.assertTrue(should_run_first_boot())
        receipt = Path(self._tmp.name) / "install-receipt.json"
        receipt.write_text(json.dumps({"mode": "alongside", "old_os_label": "Windows"}), encoding="utf-8")

        flow = FirstBootFlow(receipt_path=receipt)
        self.assertEqual(flow.step, FirstBootStep.SCAN)
        self.assertTrue(flow.needs_import_step)

        flow.perform_scan(run_autopilot=False)
        self.assertEqual(flow.finish_scan(), FirstBootStep.LANGUAGE)
        self.assertEqual(flow.choose_language("fr"), FirstBootStep.VOICE)
        self.assertEqual(flow.choose_voice("female"), FirstBootStep.MODE)
        self.assertEqual(flow.choose_mode("local"), FirstBootStep.ANTS)
        self.assertEqual(flow.choose_ants(False), FirstBootStep.IMPORT)
        self.assertEqual(flow.choose_import("not_now"), FirstBootStep.READY)

        res = flow.apply()
        self.assertTrue(res["ok"])
        self.assertTrue(res["import_offered"])
        self.assertEqual(res["ready_prompt"], "What do you want to do today?")

        # Persisted settings verified
        self.assertFalse(should_run_first_boot())
        cfg = load_config()
        self.assertTrue(cfg["first_boot_onboarding_done"])
        self.assertEqual(cfg["language"], "fr")
        self.assertEqual(cfg["mode"], "local")
        self.assertEqual(get_ants_level(), "off")
        vs = load_voice_settings()
        self.assertEqual(vs.gender, "female")
        self.assertEqual(vs.stt_language, "fr")
        self.assertTrue(vs.enabled)

        # Second time: import offer must NOT nag again!
        flow2 = FirstBootFlow(receipt_path=receipt)
        self.assertFalse(flow2.needs_import_step)

    def test_replace_flow_skips_import_and_ants_off_by_default(self) -> None:
        receipt = Path(self._tmp.name) / "install-receipt.json"
        receipt.write_text(json.dumps({"mode": "replace", "old_os_label": ""}), encoding="utf-8")

        res = run_first_boot_cli(
            defaults=True,
            receipt_path=receipt,
            output_fn=lambda _s: None,
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res["import_offered"])
        self.assertEqual(res["choices"]["ants_level"], "off")
        self.assertEqual(res["choices"]["voice"], "male")
        self.assertEqual(res["choices"]["mode"], "local")
        self.assertEqual(get_ants_level(), "off")
        self.assertIn("OFF by default", ANTS_HONEST_SUMMARY)

    def test_ui_controller_first_boot_transitions_to_home(self) -> None:
        ctrl = UIController()
        flow = FirstBootFlow(old_os_label="Windows")
        ctrl.start_first_boot(flow)
        self.assertEqual(ctrl.screen, UIScreen.FIRST_BOOT)
        self.assertIs(ctrl.first_boot_flow, flow)
        ctrl.finish_first_boot()
        self.assertEqual(ctrl.screen, UIScreen.HOME)
        self.assertIsNone(ctrl.first_boot_flow)
        self.assertEqual(ctrl.prompt_placeholder, "What do you want to do today?")


if __name__ == "__main__":
    unittest.main()
