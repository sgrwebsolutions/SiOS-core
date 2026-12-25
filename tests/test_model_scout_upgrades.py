"""Deterministic unit tests for Model Scout & Upgrades (ADR 0064)."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

from sios.agent import Agent
from sios.ants.signing import Signer
from sios.brain import (
    ModelCandidate,
    brain_status,
    download_candidate_resumable,
    recommend_model_stack,
    refresh_online_catalog,
    rollback_model,
    rollback_stt_model,
    sign_catalog,
    switch_model,
    switch_stt_model,
    verify_fallback_catalog,
)
from sios.hardware import GpuInfo, HardwareProfile
from sios.llm import MockLLM
from sios.memory import remember
from sios.modes import set_mode
from sios.privacy.receipt import build_weekly_receipt, verify_receipt
from sios.rewind.store import RewindStore


def _hw(ram_gb: int, cores: int, vram_gb: int = 0, disk_gb: float = 80.0) -> HardwareProfile:
    gpus = [GpuInfo(name="MockGPU", vendor="nvidia", memory_mb=vram_gb * 1024)] if vram_gb > 0 else []
    return HardwareProfile(
        hostname="test-pc",
        os_name="Debian",
        os_version="13",
        kernel="6.12",
        arch="x86_64",
        cpu_model="MockCPU",
        cpu_cores=cores,
        cpu_threads=cores,
        ram_mb=ram_gb * 1024,
        ram_available_mb=int(ram_gb * 1024 * 0.7),
        gpus=gpus,
        storage_total_gb=disk_gb * 2,
        storage_free_gb=disk_gb,
    )


class ModelScoutUpgradesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="sios-ms-upg-")
        self.root = Path(self._td.name)
        self.home = self.root / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self._old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(self.home)

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._old_home
        self._td.cleanup()

    def test_hardware_tier_matrix_and_battery_throttling(self) -> None:
        nano = recommend_model_stack(_hw(2, 2, 0, 2.5))
        lite = recommend_model_stack(_hw(6, 4, 0, 20.0))
        std = recommend_model_stack(_hw(12, 4, 0, 60.0))
        gpu = recommend_model_stack(_hw(16, 8, 6, 120.0))
        ws = recommend_model_stack(_hw(32, 16, 16, 500.0))
        bat = recommend_model_stack(_hw(16, 8, 8, 120.0), on_ac=False, battery_pct=15)

        self.assertEqual((nano.tier, nano.llm_model, nano.stt_model, nano.tts_model), ("nano", "qwen2.5:0.5b", "tiny", "espeak-ng"))
        self.assertEqual((lite.tier, lite.llm_model, lite.stt_model), ("lite", "qwen2.5:1.5b", "tiny"))
        self.assertEqual((std.tier, std.llm_model, std.stt_model), ("standard", "qwen2.5:3b", "base"))
        self.assertEqual((gpu.tier, gpu.llm_model, gpu.stt_model), ("performance", "qwen2.5:7b", "small"))
        self.assertEqual((ws.tier, ws.llm_model, ws.stt_model, ws.tts_model), ("workstation", "qwen2.5:14b", "large-v3-turbo", "piper-high"))
        self.assertTrue(bat.battery_throttled)
        self.assertEqual(bat.llm_model, "qwen2.5:3b")
        self.assertEqual(bat.stt_model, "small")

    def test_signed_offline_catalog_and_connected_online_refresh(self) -> None:
        ok, _ = verify_fallback_catalog()
        self.assertTrue(ok)

        signer = Signer.generate()
        trusted = {signer.node_id: signer.public}
        cat = {
            "schema_version": 2,
            "models": [
                {
                    "id": "qwen2.5:3b",
                    "name": "Qwen 2.5 3B",
                    "publisher": "Qwen",
                    "repo": "Qwen/Qwen2.5-3B-Instruct-GGUF",
                    "source": "signed_online",
                    "filename": "qwen2.5-3b.gguf",
                    "quant": "Q4_K_M",
                    "params_b": 3.0,
                    "size_bytes": 2104932768,
                    "sha256": "626b4a6678b86442240e33df819e00132d3ba7dddfe1cdc4fbb18e0a9615c62d",
                    "url": "https://example.invalid/qwen2.5-3b.gguf",
                    "license": "apache-2.0",
                    "license_status": "permissive",
                }
            ],
        }
        env = sign_catalog(cat, signer)
        bad_env = json.loads(json.dumps(env))
        bad_env["catalog"]["schema_version"] = 999

        set_mode("local")
        r_loc = refresh_online_catalog("https://example.invalid/cat.json", trusted_public_keys=trusted, http_get=lambda _u: env)
        self.assertFalse(r_loc["ok"])
        self.assertEqual(r_loc["reason"], "local_mode")

        set_mode("connected")
        r_bad = refresh_online_catalog("https://example.invalid/cat.json", trusted_public_keys=trusted, http_get=lambda _u: bad_env)
        self.assertFalse(r_bad["ok"])
        self.assertEqual(r_bad["reason"], "invalid_signature")

        r_ok = refresh_online_catalog("https://example.invalid/cat.json", trusted_public_keys=trusted, http_get=lambda _u: env)
        self.assertTrue(r_ok["ok"])
        self.assertTrue(r_ok["verified"])
        self.assertTrue(Path(r_ok["cache_path"]).is_file())

    def test_resumable_downloader_checksum_disk_budget_and_pacing(self) -> None:
        blob = b"SiOS-MODEL-BYTES-" * 512
        cand = ModelCandidate(
            id="demo:1b",
            name="Demo 1B",
            publisher="Qwen",
            repo="Qwen/Demo",
            source="fallback_catalog",
            filename="demo-1b.gguf",
            quant="Q4_K_M",
            params_b=1.0,
            size_bytes=len(blob),
            sha256=hashlib.sha256(blob).hexdigest(),
            url="https://example.invalid/demo.gguf",
            license="apache-2.0",
            license_status="permissive",
        )
        dl_dir = self.root / "models"

        self.assertEqual(download_candidate_resumable(cand, dl_dir, background=True, metered=True).status, "deferred_pacing")
        self.assertEqual(download_candidate_resumable(cand, dl_dir, background=True, metered=False, on_ac=False, battery_pct=20).status, "deferred_pacing")
        self.assertEqual(download_candidate_resumable(cand, dl_dir, background=False, free_disk_gb=0.5).status, "disk_budget_exceeded")
        self.assertEqual(
            download_candidate_resumable(cand, dl_dir, background=False, free_disk_gb=10.0, fetch_range=lambda _u, _o: (b"bad", False)).status,
            "checksum_mismatch",
        )

        # Resume from half-downloaded .part file
        staging = dl_dir / ".staging"
        staging.mkdir(parents=True, exist_ok=True)
        half = len(blob) // 2
        (staging / "demo-1b.gguf.part").write_bytes(blob[:half])
        res = download_candidate_resumable(
            cand,
            dl_dir,
            background=False,
            free_disk_gb=10.0,
            fetch_range=lambda _u, off: (blob[off:], off > 0),
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.status, "resumed")
        self.assertEqual(res.resumed_from_bytes, half)
        self.assertEqual(Path(res.path).read_bytes(), blob)

    def test_switch_knowledge_transfer_canary_rollback_stt_chat_and_receipt(self) -> None:
        # Seed all 6 knowledge stores
        remember("Prefers metric units")
        remember("dark", key="theme")
        (self.home / "skills").mkdir(parents=True, exist_ok=True)
        (self.home / "skills" / "demo.json").write_text('{"id":"demo"}', encoding="utf-8")
        (self.home / "personal").mkdir(parents=True, exist_ok=True)
        (self.home / "personal" / "habits.json").write_text('{"morning":"brief"}', encoding="utf-8")
        RewindStore(self.home / "rewind").create_snapshot({"home": self.home}, trigger="manual", label="pre")

        sw1 = switch_model("qwen2.5:1.5b", force=True)
        self.assertEqual(sw1["status"], "switched")
        sw2 = switch_model("qwen2.5:3b", reindex_for_model=True, comfort_allows=lambda: True)
        self.assertEqual(sw2["status"], "switched")
        self.assertTrue(sw2["knowledge_preserved"])
        self.assertTrue(sw2["rewind_snapshot_id"])
        pres = sw2["transfer_verification"]["preserved_stores"]
        for store_name in ("facts", "preferences", "history", "learned_recipes", "improvement_journal", "skills", "week_one_learning", "rewind_links"):
            self.assertTrue(pres.get(store_name), f"{store_name} not preserved")

        # Canary failure triggers automatic rollback
        bad = switch_model("qwen2.5:0.5b", chat_canary=lambda _m: (False, "broken"))
        self.assertEqual(bad["status"], "auto_rolled_back")
        self.assertEqual(bad["active_model"], "qwen2.5:3b")

        # STT Whisper switching + canary auto-rollback + manual rollback
        self.assertEqual(switch_stt_model("tiny")["status"], "switched")
        self.assertEqual(switch_stt_model("base")["status"], "switched")
        self.assertEqual(switch_stt_model("small")["status"], "switched")
        bad_stt = switch_stt_model("tiny", voice_canary=lambda _s, _t: (False, "mic broken"))
        self.assertEqual(bad_stt["status"], "auto_rolled_back")
        self.assertEqual(bad_stt["active_stt"], "small")
        rb_stt = rollback_stt_model(reason="test")
        self.assertEqual(rb_stt["status"], "rolled_back")
        self.assertEqual(rb_stt["active_stt"], "base")

        # Chat queries
        agent = Agent(backend=MockLLM())
        r_which = agent.handle("which brain am I using?")
        self.assertIn("qwen2.5:3b", r_which.reply)
        self.assertIn("whisper-base", r_which.reply)
        r_upg = agent.handle("upgrade my AI")
        self.assertTrue(bool(r_upg.reply.strip()))

        # Signed Weekly Privacy Receipt includes model_upgrades section
        receipt = build_weekly_receipt(self.home)
        ok_r, _ = verify_receipt(receipt, self.home)
        self.assertTrue(ok_r)
        mu = receipt["payload"].get("model_upgrades") or {}
        self.assertEqual(mu.get("active_llm"), "qwen2.5:3b")
        self.assertEqual(mu.get("active_stt"), "base")
        self.assertGreaterEqual(mu.get("upgrades", 0), 4)
        self.assertGreaterEqual(mu.get("auto_rollbacks", 0), 2)
        self.assertTrue(mu.get("knowledge_kept_local"))


if __name__ == "__main__":
    unittest.main()
