"""Unit tests for real-Wine sandbox fixes (ADR 0044)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from sios.opener.security import build_sandbox_command


class WineSandboxFixTests(unittest.TestCase):
    def test_usr_merge_symlinks_and_no_ipc_unshare(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            allowed = Path(tmp) / "allowed"
            prefix = Path(tmp) / "prefix"
            allowed.mkdir()
            prefix.mkdir()
            cmd = build_sandbox_command(
                ["wine", "app.exe"],
                allowed_dir=allowed,
                prefix_dir=prefix,
                use_bwrap=True,
                use_cgroups=False,
            )
        self.assertIn("bwrap", cmd)
        self.assertNotIn("--unshare-ipc", cmd)
        if Path("/lib64").is_symlink():
            self.assertIn("/lib64", cmd)
            self.assertIn("--symlink", cmd)
        self.assertIn("--unshare-net", cmd)
        self.assertIn(str(Path.home()), cmd)

    def test_x11_socket_only_when_display_requested(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            allowed = Path(tmp)
            no_disp = build_sandbox_command(["wine", "a.exe"], allowed_dir=allowed, use_bwrap=True, use_cgroups=False, display="")
            gui = build_sandbox_command(["wine", "a.exe"], allowed_dir=allowed, use_bwrap=True, use_cgroups=False, display=":11")
        self.assertNotIn("/tmp/.X11-unix", no_disp)
        if Path("/tmp/.X11-unix").is_dir():
            self.assertIn("/tmp/.X11-unix", gui)

    def test_limits_do_not_use_broken_systemd_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmd = build_sandbox_command(["wine", "a.exe"], allowed_dir=Path(tmp), use_bwrap=True, use_cgroups=True, memory_max_mb=256)
        if "systemd-run" in cmd:
            runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
            self.assertTrue(Path(runtime, "bus").exists())
        else:
            self.assertTrue(
                "sios.opener.cgroup_exec" in cmd or "prlimit" in cmd or cmd[0] in {"bwrap", "wine"},
                cmd,
            )


if __name__ == "__main__":
    unittest.main()
