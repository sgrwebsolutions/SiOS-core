import unittest

from sios.installer import (
    CHOICE_DUAL,
    CHOICE_REPLACE,
    Disk,
    build_plan,
    detect_operating_systems,
    execute_plan,
    parse_lsblk,
)


SAMPLE_LSBLK = {
    "blockdevices": [
        {
            "name": "sda",
            "size": "256G",
            "type": "disk",
            "fstype": None,
            "mountpoint": None,
            "label": None,
            "children": [
                {
                    "name": "sda1",
                    "size": "512M",
                    "type": "part",
                    "fstype": "vfat",
                    "mountpoint": "/boot/efi",
                    "label": "EFI",
                },
                {
                    "name": "sda2",
                    "size": "200G",
                    "type": "part",
                    "fstype": "ntfs",
                    "mountpoint": None,
                    "label": "Windows",
                },
            ],
        }
    ]
}


class InstallerTests(unittest.TestCase):
    def test_parse_lsblk(self) -> None:
        disks = parse_lsblk(SAMPLE_LSBLK)
        self.assertEqual(disks[0].name, "sda")
        self.assertEqual(len(disks[0].children), 2)

    def test_detects_windows_label(self) -> None:
        disks = parse_lsblk(SAMPLE_LSBLK)
        systems = detect_operating_systems(disks)
        names = [s.name for s in systems]
        self.assertTrue(any("Windows" in n for n in names))

    def test_dual_boot_menu(self) -> None:
        disks = parse_lsblk(SAMPLE_LSBLK)
        plan = build_plan(CHOICE_DUAL, dry_run=True, disks=disks)
        self.assertEqual(plan.boot_menu, ["SiOS", "Your old OS"])
        self.assertTrue(plan.dry_run)

    def test_replace_menu(self) -> None:
        plan = build_plan(CHOICE_REPLACE, dry_run=True, disks=parse_lsblk(SAMPLE_LSBLK))
        self.assertEqual(plan.boot_menu, ["SiOS"])

    def test_dry_run_does_not_claim_real(self) -> None:
        plan = build_plan(CHOICE_DUAL, dry_run=True, disks=[Disk("sda", "10G", "disk")])
        text = execute_plan(plan, real=False)
        self.assertIn("No disks were changed", text)

    def test_real_mode_refuses_without_understand_flag(self) -> None:
        plan = build_plan(CHOICE_REPLACE, dry_run=False, disks=[Disk("sda", "10G", "disk")])
        text = execute_plan(plan, real=True, understand=False)
        self.assertIn("No disks were changed", text)

    def test_real_mode_still_refuses_in_skeleton(self) -> None:
        plan = build_plan(CHOICE_REPLACE, dry_run=False, disks=[Disk("sda", "10G", "disk")])
        text = execute_plan(plan, real=True, understand=True)
        self.assertIn("No disks were changed", text)


if __name__ == "__main__":
    unittest.main()
