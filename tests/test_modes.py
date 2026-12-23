import unittest

from sios.config import load_config
from sios.modes import current_mode, pull_improvements, set_contribute, set_mode, set_mother_remote
from tests.helpers import isolate_home


class ModeTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_home()

    def test_default_is_local(self) -> None:
        self.assertEqual(current_mode(), "local")

    def test_switch_modes(self) -> None:
        set_mode("connected")
        self.assertEqual(current_mode(), "connected")
        set_mode("local")
        self.assertEqual(current_mode(), "local")

    def test_local_mode_refuses_pull(self) -> None:
        set_mode("local")
        result = pull_improvements()
        self.assertFalse(result["ok"])
        self.assertIn("Local mode", result["message"])

    def test_connected_without_remote(self) -> None:
        set_mode("connected")
        set_mother_remote("")
        result = pull_improvements()
        self.assertFalse(result["ok"])
        self.assertIn("mother repository", result["message"])

    def test_contribute_off_by_default(self) -> None:
        cfg = load_config()
        self.assertFalse(cfg.get("allow_contribute"))
        set_contribute(True)
        self.assertTrue(load_config().get("allow_contribute"))


if __name__ == "__main__":
    unittest.main()
