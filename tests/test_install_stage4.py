"""Unit tests for Stage 4: smart installer, pre-checks, GRUB menu, UI, and first-boot model fetch."""

from __future__ import annotations

import hashlib
import http.server
import socketserver
import tempfile
import threading
import unittest
from pathlib import Path

from sios.install.checks import (
    check_bitlocker_header,
    check_ntfs_state,
    check_power,
    detect_esp_bootloaders,
    has_bitlocker_signature,
)
from sios.install.grub import generate_grub_cfg, parse_menu_entries
from sios.install.planner import (
    DEFAULT_MAX_SIOS_BYTES,
    DEFAULT_MIN_SIOS_BYTES,
    GIB,
    PartitionInfo,
    build_smart_plan,
    choose_sios_size,
)
from sios.install.ui import build_installer_screen, run_text_installer
from sios.models import (
    ModelSpec,
    compute_sha256,
    download_resumable,
    fetch_first_boot_model,
    load_manifest,
    pick_model_for_hardware,
    verify_sha256,
)


class ChecksTests(unittest.TestCase):
    def test_bitlocker_signature_blocks_without_confirmation(self) -> None:
        header = b"\xeb\x58\x90-FVE-FS-" + b"\x00" * 500
        self.assertTrue(has_bitlocker_signature(header))
        res = check_bitlocker_header("/dev/fake2", header_bytes=header, blkid_type="BitLocker")
        self.assertEqual(res.status, "block")
        self.assertIn("BitLocker", res.message)
        self.assertIsNotNone(res.fix)

    def test_bitlocker_warns_when_user_confirms_recovery_key(self) -> None:
        header = b"\xeb\x58\x90-FVE-FS-" + b"\x00" * 500
        res = check_bitlocker_header("/dev/fake2", header_bytes=header, confirm_recovery_key=True)
        self.assertEqual(res.status, "warn")

    def test_ntfs_clean_header_not_bitlocker(self) -> None:
        header = b"\xeb\x52\x90NTFS    " + b"\x00" * 500
        self.assertFalse(has_bitlocker_signature(header))
        res = check_bitlocker_header("/dev/fake2", header_bytes=header, blkid_type="ntfs")
        self.assertEqual(res.status, "ok")

    def test_ntfs_hibernated_blocks_safely(self) -> None:
        res = check_ntfs_state("/dev/fake2", hiberfil_present=True)
        self.assertEqual(res.status, "block")
        self.assertIn("Shift", res.fix or "")

    def test_ntfs_dirty_output_blocks_safely(self) -> None:
        out = "Volume is scheduled for check. Please boot into Windows TWICE and run chkdsk /f."
        res = check_ntfs_state("/dev/fake2", ntfsresize_output=out)
        self.assertEqual(res.status, "block")

    def test_ntfs_clean_info_parsed(self) -> None:
        out = (
            "Current volume size: 200000000000 bytes (200000 MB)\n"
            "You might resize at 50000000000 bytes or 50000 MB (freeing 150000 MB).\n"
        )
        res = check_ntfs_state("/dev/fake2", ntfsresize_output=out)
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.details["volume_bytes"], 200000000000)
        self.assertEqual(res.details["min_bytes"], 50000000000)

    def test_power_check_battery_levels(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            bat = base / "BAT0"
            bat.mkdir()
            (bat / "type").write_text("Battery\n")
            (bat / "status").write_text("Discharging\n")
            (bat / "capacity").write_text("25\n")
            self.assertEqual(check_power(base).status, "block")

            (bat / "capacity").write_text("75\n")
            self.assertEqual(check_power(base).status, "warn")

            ac = base / "AC"
            ac.mkdir()
            (ac / "type").write_text("Mains\n")
            (ac / "online").write_text("1\n")
            self.assertEqual(check_power(base).status, "ok")

    def test_detect_esp_bootloaders(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            esp = Path(td)
            win = esp / "EFI" / "Microsoft" / "Boot"
            win.mkdir(parents=True)
            (win / "bootmgfw.efi").write_bytes(b"MZ")
            found = detect_esp_bootloaders(esp)
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0]["name"], "Windows")
            self.assertEqual(found[0]["efi_path"], "/EFI/Microsoft/Boot/bootmgfw.efi")


class PlannerTests(unittest.TestCase):
    def test_auto_size_25_percent_with_min_and_max(self) -> None:
        # 400 GiB free -> 25% = 100 GiB
        rec = choose_sios_size(400 * GIB)
        self.assertTrue(rec.fits)
        self.assertEqual(rec.recommended_bytes, 100 * GIB)

        # 80 GiB free -> 25% = 20 GiB, clamped up to 40 GiB min
        rec_small = choose_sios_size(80 * GIB)
        self.assertTrue(rec_small.fits)
        self.assertEqual(rec_small.recommended_bytes, DEFAULT_MIN_SIOS_BYTES)

        # 2000 GiB free -> clamped to 256 GiB max
        rec_big = choose_sios_size(2000 * GIB)
        self.assertTrue(rec_big.fits)
        self.assertEqual(rec_big.recommended_bytes, DEFAULT_MAX_SIOS_BYTES)

    def test_low_space_aborts_safely(self) -> None:
        rec = choose_sios_size(30 * GIB)
        self.assertFalse(rec.fits)
        self.assertIn("Not enough free space", rec.reason)

    def test_slider_validated(self) -> None:
        ok_rec = choose_sios_size(200 * GIB, requested_bytes=80 * GIB)
        self.assertTrue(ok_rec.fits)
        self.assertEqual(ok_rec.recommended_bytes, 80 * GIB)

        bad_rec = choose_sios_size(200 * GIB, requested_bytes=195 * GIB)
        self.assertFalse(bad_rec.fits)

    def test_alongside_never_deletes_partitions_and_reuses_esp(self) -> None:
        parts = [
            PartitionInfo("/dev/sda1", 1, 1048576, 512 * 1024 * 1024, "vfat", "EFI", is_esp=True),
            PartitionInfo("/dev/sda2", 2, 513 * 1024 * 1024, 250 * GIB, "ntfs", "Windows", used_bytes=80 * GIB),
        ]
        plan = build_smart_plan("alongside", "/dev/sda", 256 * GIB, parts)
        self.assertTrue(plan.ok)
        self.assertEqual(plan.deleted_partitions, [])
        self.assertTrue(plan.reuse_esp)
        self.assertEqual(plan.esp_device, "/dev/sda1")
        self.assertEqual(plan.boot_menu, ["SiOS", "Your old OS"])
        self.assertGreaterEqual(plan.sios_size_bytes, DEFAULT_MIN_SIOS_BYTES)


class GrubAndUITests(unittest.TestCase):
    def test_grub_dual_boot_has_only_two_entries(self) -> None:
        cfg = generate_grub_cfg(root_uuid="aaaa-bbbb", dual_boot=True, esp_uuid="1111-2222")
        self.assertEqual(parse_menu_entries(cfg), ["SiOS", "Your old OS"])
        self.assertIn("savedefault", cfg)

    def test_grub_replace_has_only_sios(self) -> None:
        cfg = generate_grub_cfg(root_uuid="aaaa-bbbb", dual_boot=False)
        self.assertEqual(parse_menu_entries(cfg), ["SiOS"])

    def test_installer_ui_one_question_and_replace_confirm(self) -> None:
        screen = build_installer_screen()
        data = screen.to_dict()
        self.assertEqual(len(data["choices"]), 2)
        self.assertIsNone(data["default_choice"])

        mode, conf = run_text_installer(input_fn=lambda _: "1", output_fn=lambda _: None)
        self.assertEqual((mode, conf), ("alongside", False))

        answers = iter(["2", "no"])
        mode, conf = run_text_installer(input_fn=lambda _: next(answers), output_fn=lambda _: None)
        self.assertEqual((mode, conf), (None, False))

        answers2 = iter(["2", "YES"])
        mode, conf = run_text_installer(input_fn=lambda _: next(answers2), output_fn=lambda _: None)
        self.assertEqual((mode, conf), ("replace", True))


class ModelFetchTests(unittest.TestCase):
    def test_manifest_has_pinned_sha256s(self) -> None:
        m = load_manifest()
        self.assertIn("qwen2.5:0.5b", m)
        self.assertIn("qwen2.5:1.5b", m)
        self.assertIn("qwen2.5:3b", m)
        for spec in m.values():
            for part in spec.file_parts():
                self.assertEqual(len(part.sha256), 64)

    def test_pick_model_for_hardware_tiers(self) -> None:
        self.assertEqual(pick_model_for_hardware(tier="nano", ram_gb=2).name, "qwen2.5:0.5b")
        self.assertEqual(pick_model_for_hardware(tier="lite", ram_gb=6).name, "qwen2.5:1.5b")
        self.assertEqual(pick_model_for_hardware(tier="standard", ram_gb=12).name, "qwen2.5:3b")
        self.assertEqual(pick_model_for_hardware(tier="performance", ram_gb=32).name, "qwen2.5:7b")

    def test_resumable_download_and_sha256_verification(self) -> None:
        payload = b"SiOS-GGUF-TEST-DATA-" * 5000
        good_hash = hashlib.sha256(payload).hexdigest()

        class RangeHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    start = int(rng.split("=")[1].split("-")[0])
                    chunk = payload[start:]
                    self.send_response(206)
                    self.send_header("Content-Length", str(len(chunk)))
                    self.send_header("Content-Range", f"bytes {start}-{len(payload)-1}/{len(payload)}")
                    self.end_headers()
                    self.wfile.write(chunk)
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

            def log_message(self, fmt: str, *args: object) -> None:
                pass

        with socketserver.TCPServer(("127.0.0.1", 0), RangeHandler) as srv:
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with tempfile.TemporaryDirectory() as td:
                    dest = Path(td) / "model.gguf"
                    part = dest.with_suffix(".gguf.part")
                    # Pre-seed half the file to test Range resume!
                    half = len(payload) // 2
                    part.write_bytes(payload[:half])
                    written = download_resumable(f"http://127.0.0.1:{port}/model.gguf", dest, good_hash)
                    self.assertEqual(written, len(payload) - half)
                    self.assertTrue(verify_sha256(dest, good_hash))
                    self.assertEqual(compute_sha256(dest), good_hash)

                    # Bad hash must fail and delete corrupt partial file
                    bad_dest = Path(td) / "bad.gguf"
                    with self.assertRaises(ValueError):
                        download_resumable(f"http://127.0.0.1:{port}/model.gguf", bad_dest, "0" * 64)
                    self.assertFalse(bad_dest.exists())
            finally:
                srv.shutdown()

    def test_offline_fallback_sets_retry_later(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = fetch_first_boot_model(
                offline=True,
                tier="standard",
                ram_gb=12,
                model_dir=Path(td) / "models",
                state_path=Path(td) / "state.json",
                installed_models=["qwen2.5:0.5b"],
                respect_comfort=False,
            )
            self.assertEqual(res.status, "offline_fallback")
            self.assertTrue(res.retry_later)
            self.assertEqual(res.fallback_model, "qwen2.5:0.5b")



class PartitionShrinkTests(unittest.TestCase):
    def test_shrink_in_place_uses_sfdisk_dry_run_then_real(self) -> None:
        from unittest import mock
        from sios.install.executor import _shrink_partition_in_place
        from sios.install.planner import MIB

        calls: list[tuple[list[str], str | None]] = []

        def fake_run(cmd, *, check=False, timeout=300, input_text=None):
            calls.append((cmd, input_text))
            proc = mock.Mock()
            proc.returncode = 0
            proc.stdout = "512\n" if cmd[0] == "blockdev" else ""
            proc.stderr = ""
            return proc

        with mock.patch("sios.install.executor.shutil.which", side_effect=lambda c: f"/sbin/{c}"), \
             mock.patch("sios.install.executor._run", side_effect=fake_run), \
             mock.patch("sios.install.executor._refresh_partitions"):
            new_end, sios_start = _shrink_partition_in_place(
                "/dev/vda", 2, 513 * MIB, 11000 * MIB, 7000 * MIB
            )

        self.assertEqual(new_end, 513 * MIB + 7004 * MIB - 1)
        self.assertEqual(sios_start, (513 + 7004) * MIB)
        sfdisk_calls = [c for c in calls if c[0][0] == "sfdisk"]
        self.assertEqual(len(sfdisk_calls), 2)
        self.assertIn("--no-act", sfdisk_calls[0][0])
        self.assertNotIn("--no-act", sfdisk_calls[1][0])
        self.assertEqual(sfdisk_calls[0][1], sfdisk_calls[1][1])

    def test_shrink_in_place_parted_fallback_never_passes_script_flag(self) -> None:
        from unittest import mock
        from sios.install.executor import _shrink_partition_in_place
        from sios.install.planner import MIB

        calls: list[tuple[list[str], str | None]] = []

        def fake_run(cmd, *, check=False, timeout=300, input_text=None):
            calls.append((cmd, input_text))
            proc = mock.Mock()
            proc.returncode = 0
            proc.stdout = ""
            proc.stderr = ""
            return proc

        with mock.patch("sios.install.executor.shutil.which", side_effect=lambda c: None if c == "sfdisk" else f"/sbin/{c}"), \
             mock.patch("sios.install.executor._run", side_effect=fake_run), \
             mock.patch("sios.install.executor._refresh_partitions"):
            _shrink_partition_in_place("/dev/vda", 2, 513 * MIB, 11000 * MIB, 7000 * MIB)

        parted_calls = [c for c in calls if c[0][0] == "parted"]
        self.assertEqual(len(parted_calls), 1)
        self.assertNotIn("-s", parted_calls[0][0])
        self.assertIn("---pretend-input-tty", parted_calls[0][0])
        self.assertEqual(parted_calls[0][1], "Yes\n")

    def test_shrink_refuses_non_shrinking_resize(self) -> None:
        from sios.install.executor import _shrink_partition_in_place
        from sios.install.planner import MIB

        with self.assertRaises(RuntimeError):
            _shrink_partition_in_place("/dev/vda", 2, 513 * MIB, 7000 * MIB, 7000 * MIB)


if __name__ == "__main__":
    unittest.main()
