"""Upgrade 108 (ADR 0184) tests: Open Anything on-demand Wine, unsupported Windows honesty,
AppImage extract-and-run, and U107 fresh-15 general router fixes."""

from __future__ import annotations

import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sios.core.chat_router import route_chat_message
from sios.core.everyday_calc import evaluate_query
from sios.core.everyday_tasks import control_media_playback, parse_everyday_task
from sios.core.pending_confirm import execute_pending_proposal, set_pending_proposal
from sios.opener.detect import detect, inspect_windows_compatibility
from sios.opener.resolve import Opener
from sios.opener.system import RealSystem, SimulatedSystem
from tests.helpers import isolate_home


def _make_pe(subsystem: int = 2, payload: bytes = b"") -> bytes:
    pe_off = 0x80
    buf = bytearray(0x400 + len(payload))
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, pe_off)
    buf[pe_off : pe_off + 4] = b"PE\x00\x00"
    struct.pack_into("<H", buf, pe_off + 4, 0x8664)
    opt_off = pe_off + 24
    struct.pack_into("<H", buf, opt_off, 0x20B)
    struct.pack_into("<H", buf, opt_off + 68, subsystem)
    if payload:
        buf[0x280 : 0x280 + len(payload)] = payload
    return bytes(buf)


class OpenAnythingU108Tests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_home()
        os.environ["SIOS_OPEN"] = "simulate"
        self._tmp = tempfile.TemporaryDirectory(prefix="sios-u108-")
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.base = self.root / "sios_home"
        for sub in ("Downloads", "Documents", "Desktop", "Pictures", "Music", "Videos"):
            (self.home / sub).mkdir(parents=True, exist_ok=True)
        self.base.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        os.environ.pop("SIOS_OPEN", None)
        self._tmp.cleanup()

    def test_unsupported_windows_kernel_anticheat_driver_and_admin_service(self) -> None:
        ac = self.home / "Downloads" / "game-launcher.exe"
        ac.write_bytes(_make_pe(payload=b"requires vgk.sys Riot Vanguard"))
        info_ac = inspect_windows_compatibility(ac)
        self.assertEqual(info_ac.get("category"), "kernel_anticheat")
        self.assertIn("Vanguard", info_ac.get("message", ""))

        drv = self.home / "Downloads" / "netcard.exe"
        drv.write_bytes(_make_pe(subsystem=1, payload=b"ntoskrnl.exe"))
        info_drv = inspect_windows_compatibility(drv)
        self.assertEqual(info_drv.get("category"), "kernel_driver")

        svc = self.home / "Downloads" / "corp-agent.exe"
        svc.write_bytes(_make_pe(payload=b"vssadmin bcdedit service setup"))
        info_svc = inspect_windows_compatibility(svc)
        self.assertEqual(info_svc.get("category"), "admin_service")

        portable = self.home / "Downloads" / "portable-calc.exe"
        portable.write_bytes(_make_pe(payload=b"hello portable windows app"))
        self.assertEqual(inspect_windows_compatibility(portable), {})

        # Opener._wine returns honest unsupported_windows with next_step without installing Wine
        op = Opener(system=SimulatedSystem(), assume_yes=True)
        res = op.open(str(ac))
        self.assertFalse(res.ok)
        self.assertEqual(res.strategy, "unsupported_windows")
        self.assertIn("Next step:", res.reply)

    def test_ondemand_wine_confirmation_prompt_and_no_sudo_in_real_system(self) -> None:
        exe = self.home / "Downloads" / "tiny-tool.exe"
        exe.write_bytes(_make_pe(payload=b"portable app"))

        with mock.patch("shutil.which", return_value=None):
            # ADR 0187: with default app-install permission ON, runs directly in sandbox without popup
            r = route_chat_message("Open tiny-tool.exe", base_dir=self.base, home_dir=self.home)
            self.assertTrue(r.handled)
            self.assertEqual(r.intent, "open_anything")
            self.assertFalse(r.data.get("needs_confirmation", False))
            self.assertIn("Wine", r.reply)

        # RealSystem.install uses sios-priv-helper app-install for allowlisted Wine (ADR 0187)
        rs = RealSystem()
        with mock.patch.object(rs, "package_installed", return_value=False), \
             mock.patch("os.geteuid", return_value=1000), \
             mock.patch("sios.security.priv_helper.has_priv_helper", return_value=True), \
             mock.patch("sios.security.priv_helper.run_priv_helper") as m_helper:
            m_helper.return_value = mock.Mock(returncode=0, stdout="ok", stderr="")
            ok, msg = rs.install("wine")
            self.assertTrue(ok)
            self.assertEqual(msg, "installed")
            m_helper.assert_called_once_with("app-install", "wine", timeout=1800)

    def test_pending_confirm_wine_prompt_mentions_ondemand_when_absent(self) -> None:
        exe = self.home / "Downloads" / "note.exe"
        exe.write_bytes(_make_pe(payload=b"portable"))
        prop = set_pending_proposal(
            self.base,
            action="open_anything_execute",
            target_id=str(exe),
            summary="run note.exe",
            meta={"path": str(exe), "name": "note.exe", "kind": "windows_exe"},
        )
        prompts: list[str] = []

        def fake_confirm(q: str) -> bool:
            prompts.append(q)
            return False

        with mock.patch("shutil.which", return_value=None):
            res = execute_pending_proposal(prop, self.base, confirm_fn=fake_confirm)
        self.assertFalse(res["ok"])
        self.assertTrue(prompts and "Wine" in prompts[0] and "on demand" in prompts[0])

    def test_u107_fresh15_general_router_fixes(self) -> None:
        # 1. Open Downloads folder in EN/FR/RU goes to direct open_folder (not task_chain_plan)
        for prompt in (
            "Open the Downloads folder",
            "Ouvre mes téléchargements",
            "Открой папку Загрузки",
        ):
            r = route_chat_message(prompt, base_dir=self.base, home_dir=self.home)
            self.assertTrue(r.handled, prompt)
            self.assertEqual(r.intent, "open_folder", f"{prompt} -> {r.intent}")
            self.assertEqual((r.data or {}).get("folder"), "Downloads")

        # 2. Resume playback of my music goes to media playback
        parsed = parse_everyday_task("Resume playback of my music")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["kind"], "media_playback")
        self.assertEqual(parsed["action"], "play")

        ok_res = control_media_playback("play", runner=lambda cmd: (0, ""))
        self.assertTrue(ok_res["ok"] and ok_res["applied"])
        no_player = control_media_playback("play", runner=lambda cmd: (1, "No players found"))
        self.assertFalse(no_player["applied"])
        self.assertIn("Next step:", no_player["message"])

        # 3. FR/RU/EN local time answered by rules
        for prompt in ("What time is it?", "Quelle heure est-il ?", "Который час?"):
            q = evaluate_query(prompt, save_history=False, sios_home=self.base)
            self.assertTrue(q.get("ok"), prompt)
            r = route_chat_message(prompt, base_dir=self.base, home_dir=self.home)
            self.assertTrue(r.handled, prompt)
            self.assertEqual(r.intent, "everyday_calc", f"{prompt} -> {r.intent}")

    def test_detect_respects_home_dir_and_secret_blocked(self) -> None:
        pdf = self.home / "Downloads" / "sample.pdf"
        pdf.write_text("%PDF-1.4\n", encoding="utf-8")
        t = detect("sample.pdf", home_dir=self.home)
        self.assertEqual(t.path, pdf.resolve())

        r_sec = route_chat_message("Open ~/.ssh/id_rsa", base_dir=self.base, home_dir=self.home)
        self.assertEqual(r_sec.intent, "blocked")
        self.assertTrue((r_sec.data or {}).get("blocked"))


    def test_privileged_install_finishes_package_triggers_before_returning(self) -> None:
        script = (Path(__file__).resolve().parents[1] / "scripts" / "build_iso.sh").read_text(encoding="utf-8")
        block = script.split("  apt-install)" + chr(10), 1)
        self.assertEqual(len(block), 2)
        section = block[1].split("  apt-remove)", 1)[0]
        install_at = section.index('/usr/bin/apt-get install -y --no-install-recommends -- "$@"')
        self.assertLess(install_at, section.index("/usr/bin/dpkg --configure --pending"))
        self.assertIn("/usr/bin/dpkg --triggers-only --pending", section)
        self.assertIn("/bin/sync", section)

    def test_wine_launch_survives_short_lived_caller_and_keeps_sandbox(self) -> None:
        exe = self.home / "Downloads" / "portable-calc.exe"
        exe.write_bytes(_make_pe(payload=b"hello portable windows app"))
        rs = RealSystem()
        op = Opener(system=rs, assume_yes=True)
        with mock.patch.dict(os.environ, {"SIOS_OPEN": ""}), mock.patch.object(rs, "wine_available", return_value=True), mock.patch.object(rs, "bwrap_available", return_value=True), mock.patch.object(rs, "which", side_effect=lambda c: "/usr/bin/wine" if c == "wine" else None), mock.patch.object(rs, "run", return_value=(0, "")), mock.patch.object(op, "_launch_and_verify", return_value=(True, "still running")) as launch:
            op._wine(detect(str(exe)), None)
        self.assertEqual(launch.call_count, 1)
        argv = launch.call_args.args[0]
        self.assertEqual(argv[0], "bwrap")
        self.assertIn("--unshare-user", argv)
        self.assertIn("--unshare-pid", argv)
        self.assertNotIn("--die-with-parent", argv)
        self.assertEqual(argv[-2:], ["/usr/bin/wine", str(exe.resolve())])

    def test_wine_sandbox_hides_only_existing_directories(self) -> None:
        folder = self.home / "Downloads"
        managed = self.base / "wine"
        managed.mkdir()
        original = Path.is_dir

        def is_dir(path: Path) -> bool:
            if str(path) == "/workspace":
                return False
            return original(path)

        with mock.patch.object(Path, "is_dir", is_dir):
            args = Opener._bwrap(folder, managed)
        hidden = [args[i + 1] for i, a in enumerate(args[:-1]) if a == "--tmpfs"]
        self.assertNotIn("/workspace", hidden)
        for name in ("/home", "/tmp"):
            if Path(name).is_dir():
                self.assertIn(name, hidden)
        self.assertIn("--ro-bind", args)

    def test_wine_sandbox_uses_private_runtime_directory(self) -> None:
        folder = self.home / "Downloads"
        managed = self.base / "wine"
        managed.mkdir()
        rt = f"/run/user/{os.getuid()}"
        original_dir, original_exists = Path.is_dir, Path.exists

        def is_dir(path: Path) -> bool:
            return True if str(path) == rt else original_dir(path)

        def exists(path: Path) -> bool:
            if str(path) == rt + "/wayland-0":
                return True
            return original_exists(path)

        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": rt, "WAYLAND_DISPLAY": "wayland-0"}), mock.patch.object(Path, "is_dir", is_dir), mock.patch.object(Path, "exists", exists):
            args = Opener._bwrap(folder, managed)
        triples = [args[i:i + 3] for i in range(len(args) - 2)]
        self.assertNotIn(["--bind", rt, rt], triples)
        self.assertNotIn(["--ro-bind", rt, rt], triples)
        runtime_at = next(i for i in range(len(args) - 1) if args[i:i + 2] == ["--tmpfs", rt])
        socket_at = next(i for i in range(len(args) - 2) if args[i:i + 3] == ["--ro-bind", rt + "/wayland-0", rt + "/wayland-0"])
        self.assertLess(runtime_at, socket_at)

if __name__ == "__main__":
    unittest.main()
