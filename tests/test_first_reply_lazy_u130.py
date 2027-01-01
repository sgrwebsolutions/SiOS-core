"""Upgrade 130 (ADR 0202): first chat reply defers guard/signing imports; import budget check."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from cli_import_budget import check_cli_import_budget  # noqa: E402

FIRST_REPLY = r'''
import sys
from pathlib import Path
from sios.core.chat_router import route_chat_message
r = route_chat_message("what is my disk space", base_dir=Path(sys.argv[1]))
assert r.handled, r
print("guard", "sios.security.guard" in sys.modules)
print("signing", "sios.ants.signing" in sys.modules)
print("crypto", "cryptography" in sys.modules)
'''

SECRET_CHECKS = r'''
import sys
from pathlib import Path
from sios.core.chat_router import route_chat_message
base = Path(sys.argv[1])
r = route_chat_message("recover ~/.ssh/id_rsa with rewind", base_dir=base)
print("secret_intent", r.intent)
r2 = route_chat_message("plan: organize ~/Downloads and find large files", base_dir=base)
print("plan_handled", r2.handled, r2.intent)
from sios.core import task_chain
print("planstep", task_chain.PlanStep.__name__)
from sios.ants import settings
print("identity", type(settings.identity()).__name__)
print("guard", "sios.security.guard" in sys.modules)
'''


def _run(code: str, home: str) -> str:
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), SIOS_HOME=home, SIOS_LLM="mock", SIOS_COMFORT="off")
    p = subprocess.run([sys.executable, "-c", code, home], env=env, capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise AssertionError(p.stderr)
    return p.stdout


class FirstReplyLazyU130(unittest.TestCase):
    def test_first_rules_reply_does_not_load_guard_or_signing(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            out = _run(FIRST_REPLY, home)
        self.assertIn("guard False", out)
        self.assertIn("signing False", out)
        self.assertIn("crypto False", out)

    def test_deferred_imports_still_enforce_and_resolve(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            out = _run(SECRET_CHECKS, home)
        self.assertIn("secret_intent dialogue_blocked_secret", out)
        self.assertIn("plan_handled True", out)
        self.assertIn("planstep PlanStep", out)
        self.assertIn("guard True", out)
        self.assertRegex(out, r"identity \w+")

    def test_cli_import_budget_passes_and_detects_regression(self) -> None:
        ok, detail = check_cli_import_budget(ROOT)
        self.assertTrue(ok, detail)
        # A simulated heavy import must fail the same decision rule.
        from cli_import_budget import LIMIT_MS, MAX_RATIO, REFERENCE_NORMAL_MS

        def decide(cli: float, ref: float) -> bool:
            if cli <= LIMIT_MS:
                return True
            return ref > REFERENCE_NORMAL_MS and cli / ref <= MAX_RATIO

        self.assertTrue(decide(20.0, 10.0))
        self.assertFalse(decide(60.0, 10.0), "slow import on a normal machine must fail")
        self.assertTrue(decide(66.0, 60.0), "slow runner with unchanged import passes")
        self.assertFalse(decide(200.0, 60.0), "real regression on a slow runner must fail")

    def test_changed_modules_parse_as_python_310(self) -> None:
        for rel in (
            "src/sios/core/task_chain.py",
            "src/sios/core/chat_router.py",
            "src/sios/ants/settings.py",
            "tests/cli_import_budget.py",
        ):
            ast.parse((ROOT / rel).read_text(encoding="utf-8"), feature_version=(3, 10))


if __name__ == "__main__":
    unittest.main()
