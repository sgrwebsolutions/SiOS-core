"""Unit tests for Upgrade 97: Real-Hardware Field Kit & Safe-Mode Boot Entry (ADR 0173)."""

from __future__ import annotations

import ast
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from sios.core.boot_safety_sentinel import (
    record_session_start_failure,
    record_session_start_success,
    run_boot_safety_sentinel,
    should_offer_safe_graphics,
)
from sios.core.chat_router import route_chat_message
from sios.core.field_kit import (
    FieldKitRoots,
    build_field_report_preview,
    run_field_kit,
    run_mic_level_test,
    save_field_report,
)
from sios.install.grub import generate_grub_cfg, parse_all_menu_entries, parse_menu_entries
from sios.ui.session import (
    apply_safe_graphics_env,
    is_safe_graphics_requested,
    run_session_supervisor,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _w(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _build_fixture(
    root: Path,
    *,
    uefi: bool = True,
    secure_boot: int | None = 0,
    signed_shim: bool = True,
    cpu_model: str = "Intel(R) Core(TM) i5-8250U",
    cores: int = 4,
    ram_gb: int = 8,
    hypervisor: bool = False,
    dmi_product: str = "LaptopAlpha",
    dmi_vendor: str = "GenericPC",
    dmi_serial: str = "SN-ALPHA-998877",
    hostname: str = "alex-workstation",
    username: str = "alexuser",
    gpu_vendor: str = "0x8086",
    gpu_driver: str = "i915",
    gpu_vram_mb: int | None = None,
    has_render_node: bool = True,
    wayland: bool = True,
    wifi: tuple[str, str, str] | None = ("wlan0", "0x8086", "iwlwifi"),
    eth: tuple[str, str, str] | None = ("enp0s3", "0x10ec", "r8169"),
    wifi_ssids: list[str] | None = None,
    bluetooth: bool = True,
    audio_playback: bool = True,
    audio_capture: bool = True,
    battery_pct: int | None = 85,
    battery_status: str = "Discharging",
    suspend_states: str = "freeze mem disk",
    lsblk_devices: list[dict] | None = None,
    touchpad: bool = True,
    dmesg_text: str = "",
    usb_writable: bool = False,
    cmd_log: list[list[str]] | None = None,
) -> FieldKitRoots:
    sys_r = root / "sys"
    proc_r = root / "proc"
    dev_r = root / "dev"
    etc_r = root / "etc"
    boot_r = root / "boot"
    usr_r = root / "usr"
    home_r = root / "home" / username
    home_r.mkdir(parents=True, exist_ok=True)

    _w(etc_r / "hostname", hostname + "\n")
    _w(sys_r / "class/dmi/id/product_name", dmi_product)
    _w(sys_r / "class/dmi/id/sys_vendor", dmi_vendor)
    _w(sys_r / "class/dmi/id/product_serial", dmi_serial)

    if uefi:
        (sys_r / "firmware/efi/efivars").mkdir(parents=True, exist_ok=True)
        if secure_boot is not None:
            (sys_r / "firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c").write_bytes(
                bytes([6, 0, 0, 0, secure_boot])
            )
    if signed_shim:
        _w(usr_r / "lib/shim/shimx64.efi.signed", "SIGNED")

    flags = "fpu vme sse2 avx hypervisor" if hypervisor else "fpu vme sse2 avx"
    cpu_blocks = [
        f"processor\t: {i}\nmodel name\t: {cpu_model}\nflags\t\t: {flags}\n"
        for i in range(cores)
    ]
    _w(proc_r / "cpuinfo", "\n".join(cpu_blocks))
    mem_kb = ram_gb * 1024 * 1024
    _w(proc_r / "meminfo", f"MemTotal: {mem_kb} kB\nMemAvailable: {int(mem_kb * 0.7)} kB\n")

    if gpu_vendor:
        _w(sys_r / "class/drm/card0/device/vendor", gpu_vendor)
        _w(sys_r / "class/drm/card0/device/device", "0x1234")
        _w(sys_r / "class/drm/card0/device/uevent", f"DRIVER={gpu_driver}\n")
        if gpu_vram_mb is not None:
            _w(sys_r / "class/drm/card0/device/mem_info_vram_total", str(gpu_vram_mb * 1024 * 1024))
        _w(sys_r / "class/drm/card0-eDP-1/status", "connected")
        _w(sys_r / "class/drm/card0-eDP-1/modes", "1920x1080\n1280x720\n")
    if has_render_node:
        _w(dev_r / "dri/renderD128", "")

    if wifi:
        wname, wvend, wdrv = wifi
        (sys_r / f"class/net/{wname}/wireless").mkdir(parents=True, exist_ok=True)
        _w(sys_r / f"class/net/{wname}/device/vendor", wvend)
        _w(sys_r / f"class/net/{wname}/device/uevent", f"DRIVER={wdrv}\n" if wdrv else "")
        _w(sys_r / f"class/net/{wname}/operstate", "up")
    if eth:
        ename, evend, edrv = eth
        _w(sys_r / f"class/net/{ename}/device/vendor", evend)
        _w(sys_r / f"class/net/{ename}/device/uevent", f"DRIVER={edrv}\n")
        _w(sys_r / f"class/net/{ename}/operstate", "up")

    if bluetooth:
        (sys_r / "class/bluetooth/hci0").mkdir(parents=True, exist_ok=True)

    if audio_playback or audio_capture:
        _w(proc_r / "asound/cards", " 0 [PCH            ]: HDA-Intel - HDA Intel PCH\n")
        pcm_lines = []
        if audio_playback:
            pcm_lines.append("00-00: ALC256 Analog : playback 1")
        if audio_capture:
            pcm_lines.append("00-00: ALC256 Analog : capture 1")
        _w(proc_r / "asound/pcm", "\n".join(pcm_lines) + "\n")

    if battery_pct is not None:
        _w(sys_r / "class/power_supply/BAT0/type", "Battery")
        _w(sys_r / "class/power_supply/BAT0/capacity", str(battery_pct))
        _w(sys_r / "class/power_supply/BAT0/status", battery_status)
        _w(sys_r / "class/power_supply/BAT0/energy_full", "45000000")
        _w(sys_r / "class/power_supply/BAT0/energy_full_design", "50000000")
    _w(sys_r / "power/state", suspend_states)
    _w(sys_r / "power/mem_sleep", "[s2idle] deep")

    input_devs = [
        'N: Name="AT Translated Set 2 keyboard"\nH: Handlers=sysrq kbd event0\n',
    ]
    if touchpad:
        input_devs.append('N: Name="Synaptics TM3276 Touchpad"\nH: Handlers=mouse0 event1\n')
    else:
        input_devs.append('N: Name="USB Optical Mouse"\nH: Handlers=mouse0 event1\n')
    _w(proc_r / "bus/input/devices", "\n".join(input_devs))

    usb_mounts: tuple[Path, ...] = ()
    if usb_writable:
        usb_dir = root / "usb_writable"
        usb_dir.mkdir(parents=True, exist_ok=True)
        usb_mounts = (usb_dir,)

    ssids = wifi_ssids if wifi_ssids is not None else ["ProjectAlpha_5G", "CafeNet"]
    devices = lsblk_devices if lsblk_devices is not None else [
        {
            "name": "nvme0n1",
            "size": 256 * (1024 ** 3),
            "type": "disk",
            "model": "TestNVMe",
            "tran": "nvme",
            "rm": False,
            "serial": dmi_serial,
            "children": [
                {"name": "nvme0n1p1", "size": 512 * 1024 * 1024, "fstype": "vfat", "mountpoint": "/boot/efi", "label": "EFI"},
                {"name": "nvme0n1p2", "size": 200 * (1024 ** 3), "fstype": "ntfs", "mountpoint": "", "label": "Windows"},
            ],
        }
    ]

    def _runner(cmd: list[str]) -> tuple[int, str, str]:
        if cmd_log is not None:
            cmd_log.append(list(cmd))
        if cmd and cmd[0] == "lsblk":
            return (0, json.dumps({"blockdevices": devices}), "")
        if cmd and cmd[0] == "nmcli":
            return (0, "\n".join(f"{s}:75" for s in ssids) + "\n", "")
        if cmd and cmd[0] == "wlr-randr":
            return (0, "eDP-1\n  Scale: 1.25\n", "")
        return (127, "", "not available")

    env = {"USER": username, "WAYLAND_DISPLAY": "wayland-0" if wayland else ""}
    return FieldKitRoots(
        sys_root=sys_r,
        proc_root=proc_r,
        dev_root=dev_r,
        etc_root=etc_r,
        boot_root=boot_r,
        usr_root=usr_r,
        home_dir=home_r,
        usb_mount_roots=usb_mounts,
        env=env,
        arch="x86_64",
        dmesg_text=dmesg_text,
        cmd_runner=_runner,
    )


class TestFieldKitU97(unittest.TestCase):
    def test_weak_old_laptop_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            roots = _build_fixture(
                Path(td),
                uefi=False,
                cores=2,
                ram_gb=3,
                battery_pct=18,
                battery_status="Discharging",
                lsblk_devices=[{"name": "sda", "size": 40 * (1024 ** 3), "type": "disk", "model": "OldHDD", "tran": "sata", "rm": False, "children": []}],
            )
            rep = run_field_kit(roots=roots)
            by_id = {c["id"]: c for c in rep["checks"]}
            self.assertEqual(len(rep["checks"]), 10)
            self.assertEqual(by_id["firmware"]["details"]["mode"], "BIOS (Legacy)")
            self.assertEqual(by_id["cpu_ram_ai"]["status"], "yellow")
            self.assertEqual(by_id["battery_suspend"]["status"], "yellow")
            self.assertIn("18%", by_id["battery_suspend"]["summary"])
            self.assertFalse(by_id["disks_dualboot"]["details"]["alongside_has_room"])
            self.assertTrue(by_id["disks_dualboot"]["details"]["replace_has_room"])

    def test_modern_nvidia_desktop_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            roots = _build_fixture(
                Path(td),
                uefi=True,
                secure_boot=1,
                signed_shim=True,
                cores=16,
                ram_gb=32,
                gpu_vendor="0x10de",
                gpu_driver="nouveau",
                gpu_vram_mb=12288,
                battery_pct=None,
                touchpad=False,
            )
            rep = run_field_kit(roots=roots)
            by_id = {c["id"]: c for c in rep["checks"]}
            self.assertEqual(by_id["firmware"]["status"], "green")
            self.assertEqual(by_id["firmware"]["details"]["secure_boot"], "enabled")
            self.assertEqual(by_id["cpu_ram_ai"]["status"], "green")
            self.assertEqual(by_id["gpu_wayland"]["status"], "yellow")
            self.assertEqual(by_id["gpu_wayland"]["details"]["driver"], "nouveau")
            self.assertEqual(by_id["disks_dualboot"]["status"], "green")
            self.assertIn("Windows (NTFS)", by_id["disks_dualboot"]["details"]["detected_other_os"])

    def test_amd_laptop_fixture_with_bitlocker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            roots = _build_fixture(
                Path(td),
                uefi=True,
                secure_boot=0,
                cores=8,
                ram_gb=16,
                gpu_vendor="0x1002",
                gpu_driver="amdgpu",
                wayland=True,
                battery_pct=82,
                lsblk_devices=[
                    {
                        "name": "nvme0n1",
                        "size": 512 * (1024 ** 3),
                        "type": "disk",
                        "model": "AMDNVMe",
                        "tran": "nvme",
                        "rm": False,
                        "children": [{"name": "nvme0n1p2", "size": 450 * (1024 ** 3), "fstype": "BitLocker", "mountpoint": "", "label": "Win"}],
                    }
                ],
            )
            rep = run_field_kit(roots=roots)
            by_id = {c["id"]: c for c in rep["checks"]}
            self.assertEqual(by_id["gpu_wayland"]["status"], "green")
            self.assertTrue(by_id["gpu_wayland"]["details"]["wayland_accelerated"])
            self.assertEqual(by_id["disks_dualboot"]["status"], "yellow")
            self.assertTrue(by_id["disks_dualboot"]["details"]["bitlocker_detected"])

    def test_vm_fixture_is_honest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            roots = _build_fixture(
                Path(td),
                cpu_model="QEMU Virtual CPU version 2.5+",
                hypervisor=True,
                dmi_product="Standard PC (Q35 + ICH9)",
                dmi_vendor="QEMU",
                gpu_vendor="0x1af4",
                gpu_driver="virtio_gpu",
                wifi=None,
                bluetooth=False,
                battery_pct=None,
            )
            rep = run_field_kit(roots=roots)
            by_id = {c["id"]: c for c in rep["checks"]}
            self.assertTrue(by_id["cpu_ram_ai"]["details"]["is_virtual_machine"])
            self.assertEqual(by_id["gpu_wayland"]["status"], "yellow")
            self.assertIn("Virtual GPU", by_id["gpu_wayland"]["summary"])

    def test_missing_wifi_firmware_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dmesg = (
                "[    3.120411] iwlwifi 0000:02:00.0: Direct firmware load for iwlwifi-ty-a0-gf-a0-89.ucode failed with error -2\n"
                "[    3.120500] iwlwifi 0000:02:00.0: no suitable firmware found!\n"
            )
            roots = _build_fixture(Path(td), dmesg_text=dmesg)
            rep = run_field_kit(roots=roots)
            by_id = {c["id"]: c for c in rep["checks"]}
            self.assertEqual(by_id["dmesg_firmware"]["status"], "red")
            self.assertIn("iwlwifi-ty-a0-gf-a0-89.ucode", by_id["dmesg_firmware"]["details"]["missing_firmware"])
            self.assertEqual(by_id["network"]["status"], "red")
            self.assertEqual(rep["verdict"], "attention_needed")

    def test_scrubbing_removes_every_identifier_type(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mac = "aa:bb:cc:dd:ee:ff"
            uid = "12345678-1234-5678-9abc-def012345678"
            ipv4 = "192.168.42.77"
            ipv6 = "fe80::1a2b:3c4d:5e6f:7890"
            serial = "SN-SECRET-884422"
            host = "alex-tokyo-laptop"
            user = "alexdev99"
            ssid = "ProjectAlpha_Private_5G"
            dmesg = (
                f"[  4.0] iwlwifi: Direct firmware load for iwlwifi-test.ucode failed "
                f"mac={mac} uuid={uid} ip={ipv4} ip6={ipv6} serial={serial} host={host} /home/{user}/file ssid={ssid}\n"
            )
            roots = _build_fixture(
                Path(td),
                dmi_serial=serial,
                hostname=host,
                username=user,
                wifi_ssids=[ssid],
                dmesg_text=dmesg,
                usb_writable=True,
            )
            saved = save_field_report(roots=roots)
            self.assertEqual(saved["target_kind"], "usb")
            md_p = Path(saved["md_path"])
            js_p = Path(saved["json_path"])
            self.assertTrue(md_p.is_file() and js_p.is_file())
            self.assertEqual(stat.S_IMODE(md_p.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(js_p.stat().st_mode), 0o600)
            combined = md_p.read_text(encoding="utf-8") + "\n" + js_p.read_text(encoding="utf-8")
            for leak in (mac, uid, ipv4, ipv6, serial, host, user, ssid):
                self.assertNotIn(leak, combined, f"Leaked identifier: {leak}")
            self.assertIsNone(re.search(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b", combined))
            self.assertIsNone(re.search(r"\b[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\b", combined))

    def test_save_fallback_documents_and_no_disk_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cmd_log: list[list[str]] = []
            roots = _build_fixture(Path(td), usb_writable=False, cmd_log=cmd_log)
            rep = run_field_kit(roots=roots)
            preview = build_field_report_preview(rep, roots=roots)
            self.assertEqual(preview["target_kind"], "documents")
            saved = save_field_report(rep, roots=roots)
            self.assertEqual(saved["target_kind"], "documents")
            self.assertTrue(Path(saved["md_path"]).parent.name == "Documents")
            forbidden = {"parted", "sfdisk", "fdisk", "mkfs", "dd", "ntfsresize", "wipefs", "sudo"}
            for cmd in cmd_log:
                self.assertTrue(cmd and cmd[0] not in forbidden, f"Forbidden command: {cmd}")

    def test_optional_mic_test_requires_confirmation(self) -> None:
        called = {"n": 0}
        def _fake_mic(dur: float) -> dict:
            called["n"] += 1
            return {"ok": True, "status": "green", "recorded": True, "duration_s": dur, "peak_db": -18.2, "message": "Mic ok"}
        with tempfile.TemporaryDirectory() as td:
            roots = _build_fixture(Path(td))
            roots.mic_probe_fn = _fake_mic
            denied = run_mic_level_test(confirmed=False, roots=roots)
            self.assertFalse(denied["ok"])
            self.assertEqual(denied["status"], "awaiting_confirmation")
            self.assertEqual(called["n"], 0)
            ok = run_mic_level_test(confirmed=True, roots=roots)
            self.assertTrue(ok["ok"])
            self.assertFalse(ok["saved_to_disk"])
            self.assertEqual(called["n"], 1)

    def test_safe_graphics_grub_and_sentinel_auto_offer(self) -> None:
        cfg = generate_grub_cfg(root_uuid="SIOS-ROOT-1", dual_boot=True)
        self.assertEqual(parse_menu_entries(cfg), ["SiOS", "Your old OS"])
        all_entries = parse_all_menu_entries(cfg)
        self.assertIn("SiOS (safe graphics)", all_entries)
        self.assertIn("nomodeset sios.safe_graphics=1", cfg)
        self.assertIn("sios_offer_safe_graphics", cfg)
        self.assertIn("--hotkey=s", cfg)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            self.assertFalse(should_offer_safe_graphics(sios_home=base))
            r1 = record_session_start_failure("crash1", sios_home=base)
            self.assertFalse(r1["safe_graphics_recommended"])
            r2 = record_session_start_failure("crash2", sios_home=base)
            self.assertTrue(r2["safe_graphics_recommended"])
            self.assertTrue(should_offer_safe_graphics(sios_home=base))
            req, why = is_safe_graphics_requested(proc_cmdline_path=base / "no-cmdline", env={}, sios_home=base)
            self.assertTrue(req)
            self.assertEqual(why, "boot_safety_sentinel")
            env_safe = apply_safe_graphics_env({})
            self.assertEqual(env_safe["WLR_RENDERER"], "pixman")
            self.assertEqual(env_safe["GSK_RENDERER"], "cairo")
            self.assertEqual(env_safe["SIOS_MINIMAL_SESSION"], "1")
            sent = run_boot_safety_sentinel(sios_home=base)
            self.assertTrue(sent["safe_graphics_recommended"])
            record_session_start_success(sios_home=base)
            self.assertFalse(should_offer_safe_graphics(sios_home=base))

            # Supervisor arms safe graphics after 2 failures
            calls = {"n": 0}
            def _fail_ui() -> int:
                calls["n"] += 1
                return 1
            dec = run_session_supervisor(
                _fail_ui,
                lambda: 0,
                max_crashes=2,
                sleep=lambda _: None,
                on_failure=lambda c: bool(record_session_start_failure(f"c{c}", sios_home=base)["safe_graphics_recommended"]),
            )
            self.assertTrue(dec.safe_graphics_armed)
            self.assertTrue(should_offer_safe_graphics(sios_home=base))

    def test_chat_cli_and_web_api_wiring(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r1 = route_chat_message("check this PC", base_dir=base)
            self.assertEqual(r1.intent, "field_kit")
            self.assertTrue(r1.data["read_only"])
            r2 = route_chat_message("is my PC ready?", base_dir=base)
            self.assertEqual(r2.intent, "field_kit")

        env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "src"))
        proc = subprocess.run(
            [sys.executable, "-m", "sios", "field-report", "--json"],
            capture_output=True, text=True, timeout=15, env=env, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        parsed = json.loads(proc.stdout)
        self.assertTrue(parsed.get("ok"))
        self.assertEqual(len(parsed.get("checks") or []), 10)

        from sios.ui.web_shell import BreathShellServer
        with tempfile.TemporaryDirectory() as td:
            srv = BreathShellServer(base_dir=Path(td), user_root=Path(td))
            host, port = srv.start()
            try:
                url_check = f"http://{host}:{port}/api/field-kit/check"
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(url_check, timeout=5)
                self.assertIn(ctx.exception.code, (401, 403))

                req = Request(url_check, headers={"X-SiOS-Token": srv.session_token})
                with urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body.get("ok"))
                    self.assertIn("preview", body)

                req_mic = Request(
                    f"http://{host}:{port}/api/field-kit/mic-test",
                    data=json.dumps({"confirmed": False}).encode("utf-8"),
                    headers={"X-SiOS-Token": srv.session_token, "Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx2:
                    urlopen(req_mic, timeout=5)
                self.assertEqual(ctx2.exception.code, 400)
            finally:
                srv.stop()

    def test_ast_hygiene_and_cli_import_budget(self) -> None:
        for rel in (
            "src/sios/core/field_kit.py",
            "src/sios/install/grub.py",
            "src/sios/ui/session.py",
            "src/sios/core/boot_safety_sentinel.py",
        ):
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            tree = ast.parse(src, feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertLessEqual(node.end_lineno - node.lineno + 1, 250, f"{rel}:{node.name}")
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    for kw in node.keywords:
                        if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                            self.fail(f"shell=True call in {rel}")
                    if isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec"}:
                        self.fail(f"{node.func.id}() call in {rel}")

        env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "src"))
        timings: list[float] = []
        for _ in range(5):
            p = subprocess.run(
                [sys.executable, "-c", "import time; t0=time.perf_counter(); import sios.cli; print((time.perf_counter()-t0)*1000)"],
                capture_output=True, text=True, timeout=10, env=env, check=True,
            )
            timings.append(float(p.stdout.strip()))
        timings.sort()
        self.assertLessEqual(timings[len(timings) // 2], 45.0, f"Median import sios.cli too slow: {timings}")


if __name__ == "__main__":
    unittest.main()
