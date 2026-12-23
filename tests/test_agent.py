import os
import tempfile
import unittest
from pathlib import Path

from sios.agent import build_agent
from sios.llm import MockLLM, select_backend
from tests.helpers import isolate_home


class AgentTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_home()

    def test_mock_backend_selected(self) -> None:
        os.environ["SIOS_LLM"] = "mock"
        backend = select_backend("mock")
        self.assertIsInstance(backend, MockLLM)

    def test_hello(self) -> None:
        agent = build_agent(mock=True, auto_confirm=True)
        turn = agent.handle("Hello")
        self.assertIn("SiOS", turn.reply)

    def test_hardware_chat(self) -> None:
        agent = build_agent(mock=True, auto_confirm=True)
        turn = agent.handle("What hardware am I running on?")
        self.assertIn("CPU:", turn.reply)
        self.assertIn("Profile:", turn.reply)

    def test_list_files(self) -> None:
        agent = build_agent(mock=True, auto_confirm=True)
        turn = agent.handle("list files")
        self.assertTrue(turn.reply)

    def test_risky_write_requires_confirmation(self) -> None:
        agent = build_agent(mock=True, auto_confirm=False)
        agent.confirm = lambda _prompt: False
        target = Path(tempfile.mkdtemp()) / "note.txt"
        turn = agent.handle(f"write file {target} with hello")
        self.assertIn("will not", turn.reply.lower())
        self.assertFalse(target.exists())

    def test_confirmed_write(self) -> None:
        agent = build_agent(mock=True, auto_confirm=True)
        target = Path(tempfile.mkdtemp()) / "note.txt"
        turn = agent.handle(f"write file {target} with hello")
        self.assertTrue(target.exists())
        self.assertEqual(target.read_text(encoding="utf-8"), "hello")
        self.assertIn("Wrote", turn.reply)

    def test_dangerous_command_blocked(self) -> None:
        agent = build_agent(mock=True, auto_confirm=True)
        turn = agent.handle("run rm -rf /")
        self.assertIn("will not run", turn.reply.lower())

    def test_mode_switch_via_chat(self) -> None:
        agent = build_agent(mock=True, auto_confirm=True)
        turn = agent.handle("switch to connected mode")
        self.assertIn("Connected mode", turn.reply)


if __name__ == "__main__":
    unittest.main()
