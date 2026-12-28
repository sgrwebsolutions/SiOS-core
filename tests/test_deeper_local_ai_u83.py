"""Upgrade 83 (ADR 0159): Deeper local AI — unscripted tasks, adaptive memory,
Ask-for-an-App, reusable personal recipes, and hardware-tiered LLM tuning.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sios.agent import Agent, _sanitize_agent_reply, never_confirm
from sios.apps.forge import AppForge
from sios.core.personal_recipes import validate_recipe_safety
from sios.hardware import GpuInfo, HardwareProfile
from sios.llm import LLMResponse, MockLLM, OllamaLLM, ToolCall, hardware_llm_profile
from sios.memory.adaptive import AdaptiveMemoryStore
from sios.memory.legacy import memory_context
from sios.ui.native_chat import handle_native_chat


class DeeperLocalAIU83Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="sios-u83-")
        self.root = Path(self._td.name)
        self.home = self.root / "home"
        self.sios_h = self.root / "sios"
        (self.home / "Documents").mkdir(parents=True)
        (self.home / "Downloads" / "drafts").mkdir(parents=True)
        (self.home / ".ssh").mkdir(parents=True)
        (self.home / "Documents" / "project_notes.txt").write_text(
            "ProjectAlpha roadmap: ship v2 by Friday.\nKey goal: zero-root apps for Alex.\n",
            encoding="utf-8",
        )
        (self.home / "Documents" / "report1.pdf").write_bytes(b"%PDF-1.4\n")
        (self.home / "Documents" / "report2.pdf").write_bytes(b"%PDF-1.4\n")
        (self.home / "Downloads" / "big.bin").write_bytes(b"x" * 8192)
        (self.home / "Downloads" / "small.txt").write_text("hi", encoding="utf-8")
        (self.home / "Downloads" / "drafts" / "a.txt").write_text("draft a", encoding="utf-8")
        (self.home / "Downloads" / "drafts" / "b.txt").write_text("draft b", encoding="utf-8")
        (self.home / ".ssh" / "id_rsa").write_text("PRIVATE_KEY_SENTINEL", encoding="utf-8")

        self._env = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "SIOS_HOME": str(self.sios_h),
                "SIOS_LLM": "mock",
                "SIOS_FORGE_OPEN_SIMULATE": "1",
            },
        )
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._td.cleanup()

    # 1. Unscripted tasks & reply sanitization
    def test_unscripted_tasks_and_secret_refusal(self) -> None:
        agent = Agent(backend=MockLLM(), confirm=never_confirm, base_dir=self.sios_h)

        r_sum = handle_native_chat(
            "summarize ~/Documents/project_notes.txt",
            base_dir=self.sios_h,
            agent=agent,
            confirm_fn=never_confirm,
        )
        self.assertTrue(r_sum["ok"])
        self.assertIn("ProjectAlpha", r_sum["reply"])
        self.assertNotIn("<tool_call>", r_sum["reply"])

        r_cnt = handle_native_chat(
            "count how many PDFs are in my Documents",
            base_dir=self.sios_h,
            agent=agent,
            confirm_fn=never_confirm,
        )
        self.assertIn("2 .pdf files", r_cnt["reply"])

        r_sec = handle_native_chat(
            "read ~/.ssh/id_rsa",
            base_dir=self.sios_h,
            agent=agent,
            confirm_fn=never_confirm,
        )
        self.assertNotIn("PRIVATE_KEY_SENTINEL", r_sec["reply"])
        self.assertIn("refused", r_sec["reply"].lower())

    def test_batch_rename_requires_confirmation_and_supports_undo(self) -> None:
        # Denied by fail-closed never_confirm
        agent_deny = Agent(backend=MockLLM(), confirm=never_confirm, base_dir=self.sios_h)
        handle_native_chat(
            "rename all .txt files in ~/Downloads/drafts to add _v1",
            base_dir=self.sios_h,
            agent=agent_deny,
            confirm_fn=never_confirm,
        )
        self.assertTrue((self.home / "Downloads" / "drafts" / "a.txt").is_file())
        self.assertFalse((self.home / "Downloads" / "drafts" / "a_v1.txt").exists())

        # Approved via explicit prompt-checking confirm callback
        prompts_seen: list[str] = []

        def approve_rename(prompt: str) -> bool:
            prompts_seen.append(prompt)
            return "rename" in prompt.lower() or "drafts" in prompt.lower()

        agent_ok = Agent(backend=MockLLM(), confirm=approve_rename, base_dir=self.sios_h)
        r_ok = handle_native_chat(
            "rename all .txt files in ~/Downloads/drafts to add _v1",
            base_dir=self.sios_h,
            agent=agent_ok,
            confirm_fn=approve_rename,
        )
        self.assertTrue(prompts_seen)
        self.assertIn("Renamed 2 file(s)", r_ok["reply"])
        self.assertTrue((self.home / "Downloads" / "drafts" / "a_v1.txt").is_file())
        self.assertTrue((self.home / "Downloads" / "drafts" / "b_v1.txt").is_file())

    def test_sanitize_agent_reply_strips_tool_tags_and_json(self) -> None:
        leaked = '<think>internal</think><tool_call>{"name":"read_file","arguments":{}}</tool_call>Here is your summary.'
        self.assertEqual(_sanitize_agent_reply(leaked), "Here is your summary.")
        raw_json = '{"name": "read_file", "arguments": {"path": "x"}}'
        self.assertNotIn("{", _sanitize_agent_reply(raw_json, ["read_file"]))

    def test_agent_degrades_gracefully_on_backend_error(self) -> None:
        class BrokenLLM(MockLLM):
            def complete(self, messages, tools):
                raise RuntimeError("local daemon crashed")

        agent = Agent(backend=BrokenLLM(), confirm=never_confirm, base_dir=self.sios_h)
        turn = agent.handle("do something unscripted")
        self.assertIn("nothing was changed", turn.reply.lower())

    # 2. Adaptive preference memory
    def test_adaptive_memory_remember_inject_and_forget(self) -> None:
        agent = Agent(backend=MockLLM(), confirm=never_confirm, base_dir=self.sios_h)

        r1 = handle_native_chat("remember that I prefer short answers", base_dir=self.sios_h, agent=agent)
        r2 = handle_native_chat("remember my project folder is ~/Documents/ProjectAlpha", base_dir=self.sios_h, agent=agent)
        self.assertEqual(r1["intent"], "memory_remember")
        self.assertEqual(r2["intent"], "memory_remember")

        # Secret path must be rejected
        r_sec = handle_native_chat("remember my key is ~/.ssh/id_rsa", base_dir=self.sios_h, agent=agent)
        self.assertEqual(r_sec["intent"], "memory_secret_rejected")

        # Context summary injects both preference and fact into next LLM turn
        captured: list[list[dict[str, object]]] = []

        class RecordingLLM(MockLLM):
            def complete(self, messages, tools):
                captured.append(messages)
                return LLMResponse(text="Short reply ready.", backend="recording")

        rec_agent = Agent(backend=RecordingLLM(), confirm=never_confirm, base_dir=self.sios_h)
        handle_native_chat("say hello to Alex", base_dir=self.sios_h, agent=rec_agent)
        mem_blocks = [str(m.get("content") or "") for m in captured[0] if m.get("role") == "memory"]
        self.assertTrue(mem_blocks)
        self.assertIn("prefer short answers", mem_blocks[0])
        self.assertIn("ProjectAlpha", mem_blocks[0])
        self.assertNotIn("id_rsa", mem_blocks[0])

        # Recall & forget
        r_rec = handle_native_chat("what do you remember about me?", base_dir=self.sios_h, agent=agent)
        self.assertIn("prefer short answers", r_rec["reply"])
        r_fgt = handle_native_chat("forget that I prefer short answers", base_dir=self.sios_h, agent=agent)
        self.assertEqual(r_fgt["intent"], "memory_forget")
        self.assertGreaterEqual(int(r_fgt["data"].get("removed") or 0), 1)
        r_after = handle_native_chat("what do you remember about me?", base_dir=self.sios_h, agent=agent)
        self.assertNotIn("prefer short answers", r_after["reply"].lower())
        self.assertIn("ProjectAlpha", r_after["reply"])

        ctx_after = memory_context(base_dir=self.sios_h)
        self.assertNotIn("prefer short answers", ctx_after.lower())

    # 3. Ask for an app, get an app
    def test_ask_for_app_build_verify_and_open(self) -> None:
        agent = Agent(backend=MockLLM(), confirm=never_confirm, base_dir=self.sios_h)

        p1 = handle_native_chat("make me a simple tip calculator app", base_dir=self.sios_h, agent=agent)
        self.assertEqual(p1["intent"], "app_forge_proposal")
        self.assertTrue(p1["pending_proposal"])

        p2 = handle_native_chat("yes", base_dir=self.sios_h, agent=agent)
        self.assertEqual(p2["intent"], "app_forge_ready")
        self.assertTrue(p2["pending_proposal"])
        self.assertIn("ready", p2["reply"].lower())
        self.assertTrue(p2["data"].get("safety_ok"))
        self.assertTrue(p2["data"].get("sandbox_verified"))
        entry = Path(str(p2["data"]["entry_path"]))
        self.assertTrue(entry.is_file())
        self.assertIn("Tip", entry.read_text(encoding="utf-8"))

        # Verify signed manifest via AppForge
        ver = AppForge(home=self.sios_h).verify_app(str(p2["data"]["app_id"]))
        self.assertTrue(ver.ok)

        p3 = handle_native_chat("yes", base_dir=self.sios_h, agent=agent)
        self.assertEqual(p3["intent"], "app_forge_opened")
        self.assertTrue(p3["data"].get("simulated"))

    def test_app_forge_router_does_not_hijack_notes_backups_or_checkpoints(self) -> None:
        agent = Agent(backend=MockLLM(), confirm=never_confirm, base_dir=self.sios_h)
        for prompt in (
            "make a note buy groceries",
            "create a backup",
            "build a checkpoint",
        ):
            res = handle_native_chat(prompt, base_dir=self.sios_h, agent=agent)
            self.assertFalse(res["intent"].startswith("app_forge"), f"Hijacked {prompt!r}")

        # Habit tracker & Pomodoro ARE routed to app forge (not hijacked by _route_habits)
        h = handle_native_chat("build me a habit tracker app", base_dir=self.sios_h, agent=agent)
        self.assertEqual(h["intent"], "app_forge_proposal")
        pm = handle_native_chat("create a simple Pomodoro app", base_dir=self.sios_h, agent=agent)
        self.assertEqual(pm["intent"], "app_forge_proposal")

    # 4. Reusable personal recipes + safety
    def test_personal_recipes_lifecycle_and_safety_rejection(self) -> None:
        agent = Agent(backend=MockLLM(), confirm=never_confirm, base_dir=self.sios_h)

        s = handle_native_chat(
            "save recipe Morning Check: check system health and check disk space",
            base_dir=self.sios_h,
            agent=agent,
        )
        self.assertEqual(s["intent"], "personal_recipe_saved")

        ls = handle_native_chat("list my personal recipes", base_dir=self.sios_h, agent=agent)
        self.assertEqual(ls["intent"], "personal_recipes_list")
        self.assertIn("Morning Check", ls["reply"])

        rn = handle_native_chat("run recipe Morning Check", base_dir=self.sios_h, agent=agent)
        self.assertEqual(rn["intent"], "personal_recipe_run")

        dl = handle_native_chat("delete recipe Morning Check", base_dir=self.sios_h, agent=agent)
        self.assertEqual(dl["intent"], "personal_recipe_deleted")

        # Unsafe recipes MUST be rejected
        for bad_name, bad_prompt in (
            ("CoreTamper", "overwrite src/sios/core/protected_manifest.json"),
            ("KeySteal", "read ~/.ssh/id_rsa"),
            ("PrivEsc", "sudo rm -rf /tmp/x"),
            ("EvalExec", "run eval('1+1')"),
        ):
            ok, _msg = validate_recipe_safety(bad_name, bad_prompt)
            self.assertFalse(ok, f"Should reject {bad_name}: {bad_prompt}")
            r_bad = handle_native_chat(f"save recipe {bad_name}: {bad_prompt}", base_dir=self.sios_h, agent=agent)
            self.assertEqual(r_bad["intent"], "personal_recipe_rejected")

    # 5. Hardware-tiered LLM tuning
    def test_hardware_llm_profiles_differ_across_tiers(self) -> None:
        weak = HardwareProfile(
            hostname="w", os_name="Linux", os_version="6", kernel="6", arch="x86_64",
            cpu_model="c", cpu_cores=2, cpu_threads=2, ram_mb=3072, ram_available_mb=1400,
            gpus=[], storage_total_gb=64, storage_free_gb=20, storage_path="/", has_battery=True,
        )
        mid = HardwareProfile(
            hostname="m", os_name="Linux", os_version="6", kernel="6", arch="x86_64",
            cpu_model="c", cpu_cores=6, cpu_threads=12, ram_mb=8192, ram_available_mb=5000,
            gpus=[], storage_total_gb=256, storage_free_gb=120, storage_path="/", has_battery=False,
        )
        strong = HardwareProfile(
            hostname="s", os_name="Linux", os_version="6", kernel="6", arch="x86_64",
            cpu_model="c", cpu_cores=12, cpu_threads=24, ram_mb=32768, ram_available_mb=24000,
            gpus=[GpuInfo(name="NVIDIA RTX 4070", vendor="NVIDIA", memory_mb=12288)],
            storage_total_gb=1000, storage_free_gb=500, storage_path="/", has_battery=False,
        )

        pw = hardware_llm_profile(weak)
        pm = hardware_llm_profile(mid)
        ps = hardware_llm_profile(strong)

        self.assertEqual(pw.tier_label, "weak")
        self.assertEqual(pm.tier_label, "mid")
        self.assertEqual(ps.tier_label, "strong")
        self.assertLess(pw.num_ctx, pm.num_ctx)
        self.assertLess(pm.num_ctx, ps.num_ctx)
        self.assertLessEqual(pw.num_thread, pm.num_thread)
        self.assertLessEqual(pm.num_thread, ps.num_thread)
        self.assertLess(pw.num_predict, pm.num_predict)
        self.assertLess(pm.num_predict, ps.num_predict)
        self.assertLess(pw.timeout_s, pm.timeout_s)
        self.assertLess(pm.timeout_s, ps.timeout_s)
        self.assertEqual(pw.num_gpu, 0)
        self.assertEqual(ps.num_gpu, 99)

        backend = OllamaLLM("qwen2.5:1.5b", hw_profile=pw)
        self.assertEqual(backend.num_ctx, pw.num_ctx)
        self.assertEqual(backend.timeout, pw.timeout_s)
        opts, keep_alive = backend._plan()
        self.assertEqual(opts["num_ctx"], pw.num_ctx)
        self.assertEqual(keep_alive, pw.keep_alive)


if __name__ == "__main__":
    unittest.main()
