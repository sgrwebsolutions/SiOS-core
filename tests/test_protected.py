import unittest
from pathlib import Path

from sios.paths import project_root
from sios.protected import agent_may_write, is_core_path, is_improve_allowed, is_system_protected


class ProtectedPathTests(unittest.TestCase):
    def test_boot_is_protected(self) -> None:
        self.assertTrue(is_system_protected("/boot/grub/grub.cfg"))

    def test_core_is_protected(self) -> None:
        root = project_root()
        self.assertTrue(is_core_path(root / "src" / "sios" / "core" / "recovery.py", root=root))
        self.assertTrue(is_core_path(root / "src" / "sios" / "cli.py", root=root))

    def test_lab_is_improve_allowed(self) -> None:
        root = project_root()
        self.assertTrue(is_improve_allowed(root / "src" / "sios" / "lab" / "workload.py", root=root))
        self.assertFalse(is_improve_allowed(root / "src" / "sios" / "cli.py", root=root))

    def test_agent_cannot_write_core(self) -> None:
        root = project_root()
        allowed, reason = agent_may_write(root / "src" / "sios" / "core" / "recovery.py")
        self.assertFalse(allowed)
        self.assertIn("recovery core", reason)

    def test_agent_cannot_write_boot(self) -> None:
        allowed, _ = agent_may_write(Path("/boot/sios-test"))
        self.assertFalse(allowed)


if __name__ == "__main__":
    unittest.main()
