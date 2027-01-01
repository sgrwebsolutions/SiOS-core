"""Upgrade 129 (ADR 0201): first-reply import cost and legacy shell fall-through."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


def _child(code: str, env_extra: dict[str, str] | None = None) -> str:
    env = dict(os.environ, PYTHONPATH=str(SRC), SIOS_LLM="mock", SIOS_COMFORT="off")
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise AssertionError(proc.stderr[-800:])
    return proc.stdout.strip().splitlines()[-1]


class LazyNetworkImportsTests(unittest.TestCase):
    def test_first_rules_reply_does_not_load_http_stack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = _child(
                "import sys, json\n"
                "from pathlib import Path\n"
                "from sios.core.chat_router import route_chat_message\n"
                "r = route_chat_message('what is my disk space', base_dir=Path(%r))\n"
                "print(json.dumps({'handled': r.handled, 'ssl': 'ssl' in sys.modules, "
                "'urllib_request': 'urllib.request' in sys.modules, 'http_client': 'http.client' in sys.modules}))\n"
                % tmp
            )
        data = json.loads(out)
        self.assertTrue(data["handled"])
        self.assertFalse(data["ssl"], data)
        self.assertFalse(data["urllib_request"], data)
        self.assertFalse(data["http_client"], data)

    def test_guard_network_checks_still_fail_closed(self) -> None:
        from sios.security import guard

        self.assertFalse(guard.validate_safe_url("http://127.0.0.1/")[0])
        self.assertFalse(guard.validate_safe_url("http://169.254.169.254/latest")[0])
        self.assertFalse(guard.validate_safe_url("http://10.0.0.1/")[0])
        self.assertFalse(guard.validate_safe_url("file:///etc/passwd")[0])
        self.assertTrue(guard.validate_safe_url("https://example.com", resolve_dns=False)[0])
        self.assertTrue(guard.validate_safe_url("http://2130706433/")[0] is False)
        with self.assertRaises(Exception) as ctx:
            guard.safe_urlopen("http://169.254.169.254/", timeout=2)
        self.assertIn("Blocked", str(ctx.exception))
        self.assertTrue(callable(guard.SafeRedirectHandler))

    def test_lazy_core_exports_stay_lazy(self) -> None:
        out = _child(
            "import sys, json\n"
            "import sios.core\n"
            "before = 'sios.core.preview' in sys.modules\n"
            "names = sorted(sios.core.__all__)\n"
            "ok = callable(sios.core.build_file_preview)\n"
            "print(json.dumps({'before': before, 'ok': ok, 'names': names}))\n"
        )
        data = json.loads(out)
        self.assertFalse(data["before"])
        self.assertTrue(data["ok"])
        self.assertIn("build_file_preview", data["names"])


class LegacyShellFallthroughTests(unittest.TestCase):
    def test_shell_owned_phrases_stay_unhandled_without_mock_backend(self) -> None:
        from sios.core.chat_router import _deterministic_answer_expected

        for phrase in (
            "open VLC.dmg",
            "Prove my privacy on Ants",
            "which brain am I using?",
            "open setup.exe",
            "please open Report.pdf",
            "launch Foo.AppImage",
            "peux-tu ouvrir Notes.docx",
        ):
            self.assertTrue(_deterministic_answer_expected(phrase), phrase)
        for phrase in ("explain quantum tunneling", "create folder Notes", "tell me about pdf files"):
            self.assertFalse(_deterministic_answer_expected(phrase), phrase)

    def test_planner_is_not_called_for_shell_owned_phrases(self) -> None:
        from sios.core.chat_router import route_chat_message

        calls: list[str] = []

        def fake_llm(prompt: str) -> tuple[str, float]:
            calls.append(prompt)
            return "{}", 0.01

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for phrase in ("open VLC.dmg", "prove my privacy on Ants", "which brain am I using?"):
                res = route_chat_message(phrase, base_dir=base, llm_planner_fn=fake_llm)
                self.assertFalse(res.handled, (phrase, res.intent))
            for phrase in ("open setup.exe", "please open Report.pdf", "launch Foo.AppImage"):
                res = route_chat_message(phrase, base_dir=base, llm_planner_fn=fake_llm)
                self.assertTrue(res.handled, phrase)
                self.assertEqual(res.intent, "open_anything", (phrase, res.intent))
            self.assertEqual(calls, [])
            other = route_chat_message("explain quantum tunneling", base_dir=base, llm_planner_fn=fake_llm)
            self.assertTrue(other.handled)
            self.assertTrue(calls)

    def test_shell_cards_are_shown_for_shell_owned_phrases(self) -> None:
        import http.client

        from sios.ui.web_shell import BreathShellServer

        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = tmp
            srv = BreathShellServer(host="127.0.0.1", port=0, base_dir=Path(tmp))
            host, port = srv.start()
            try:
                for phrase, card in (
                    ("open VLC.dmg", "open_anything"),
                    ("prove my privacy on Ants", "ants_privacy"),
                    ("which brain am I using?", "brain"),
                ):
                    conn = http.client.HTTPConnection(host, port, timeout=5)
                    conn.request(
                        "POST",
                        "/api/chat",
                        body=json.dumps({"text": phrase}).encode("utf-8"),
                        headers={
                            "Host": f"{host}:{port}",
                            "Origin": f"http://{host}:{port}",
                            "X-SiOS-Token": srv.session_token,
                            "Content-Type": "application/json",
                        },
                    )
                    resp = conn.getresponse()
                    out = json.loads(resp.read().decode("utf-8"))
                    conn.close()
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(out.get("action"), "show_card", (phrase, out))
                    self.assertEqual(out.get("card"), card, (phrase, out))
            finally:
                srv.stop()
                if old is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old


class PlannerBudgetTests(unittest.TestCase):
    def test_planner_budget_is_bounded_on_every_tier(self) -> None:
        from sios.core.local_planner import (
            DEFAULT_LOCAL_PLANNER_TIMEOUT_S,
            PLANNER_TIER_BUDGETS_S,
            planner_budget_for_tier,
        )

        self.assertLessEqual(DEFAULT_LOCAL_PLANNER_TIMEOUT_S, 4.0)
        for tier in ("nano", "lite", "standard", "performance", "unknown-tier"):
            budget, _tokens, _tier, _ram = planner_budget_for_tier(tier=tier, ram_mb=8192)
            self.assertLessEqual(budget, 4.0, tier)
        self.assertTrue(all(v <= 4.0 for v in PLANNER_TIER_BUDGETS_S.values()))

    def test_slow_planner_returns_within_budget(self) -> None:
        import time

        from sios.core.local_planner import propose_local_ai_plan

        def slow(_prompt: str) -> tuple[str, float]:
            time.sleep(8.0)
            return "{}", 8.0

        t0 = time.perf_counter()
        res = propose_local_ai_plan("explain quantum tunneling", llm_fn=slow, use_cache=False)
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 5.0, elapsed)
        self.assertTrue(res.timed_out)


if __name__ == "__main__":
    unittest.main()
