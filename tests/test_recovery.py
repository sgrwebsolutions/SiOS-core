import unittest

from sios.improve import core_still_intact
from sios.paths import project_root


class RecoveryTests(unittest.TestCase):
    def test_core_files_exist(self) -> None:
        self.assertTrue(core_still_intact(project_root()))

    def test_chat_stack_imports(self) -> None:
        from sios.agent import Agent
        from sios.cli import main

        self.assertTrue(callable(main))
        self.assertTrue(Agent)


if __name__ == "__main__":
    unittest.main()
