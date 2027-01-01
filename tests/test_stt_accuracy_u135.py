"""Unit tests for Upgrade 135 (ADR 0207): STT accuracy, add-on pack, rescoring and spoken clarification."""

from __future__ import annotations

import hashlib
import io
import tarfile
import tempfile
import unittest
from pathlib import Path

from sios.hardware import HardwareProfile
from sios.ui.native_chat import handle_native_chat
from sios.voice.asr_enhance import (
    build_stt_hotwords,
    rescore_stt_hypotheses,
    score_stt_hypothesis,
    suggest_spoken_clarification,
)
from sios.voice.stt_addon import (
    can_install_stt_small,
    stt_addon_installed,
    stt_addon_status,
    verify_and_extract_stt_pack,
)


def _hw(ram_gb: float, cores: int = 4) -> HardwareProfile:
    return HardwareProfile(
        hostname="testbox",
        os_name="Debian",
        os_version="13",
        kernel="6.12",
        arch="x86_64",
        cpu_model="Test CPU",
        cpu_cores=cores,
        cpu_threads=cores,
        ram_mb=int(ram_gb * 1024),
        ram_available_mb=int(ram_gb * 512),
        gpus=[],
    )


class TestSTTAddonPack(unittest.TestCase):
    def test_weak_pc_and_quiet_mode_never_auto_install_stt_small(self) -> None:
        ok_w, _ = can_install_stt_small(_hw(3.5, cores=2), comfort_mode="balanced", connected=True)
        self.assertFalse(ok_w)
        ok_q, _ = can_install_stt_small(_hw(16.0, cores=8), comfort_mode="quiet", connected=True)
        self.assertFalse(ok_q)
        ok_off, _ = can_install_stt_small(_hw(16.0, cores=8), comfort_mode="balanced", connected=False)
        self.assertFalse(ok_off)
        ok_bat, _ = can_install_stt_small(_hw(16.0, cores=8), comfort_mode="balanced", connected=True, on_battery=True)
        self.assertFalse(ok_bat)
        ok_mid, _ = can_install_stt_small(_hw(8.0, cores=4), comfort_mode="balanced", connected=True)
        self.assertTrue(ok_mid)

    def test_verify_and_extract_fail_closed_and_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "sios_home"
            arc = root / "stt-small.tar.gz"
            with tarfile.open(arc, "w:gz") as tf:
                data = b"FAKE-CT2-MODEL-BIN"
                info = tarfile.TarInfo("faster-whisper-small/model.bin")
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            sha = hashlib.sha256(arc.read_bytes()).hexdigest()

            # Wrong hash must fail closed
            with self.assertRaises(ValueError):
                verify_and_extract_stt_pack(arc, "0" * 64, home=home)
            self.assertFalse(stt_addon_installed(home))

            # Valid hash extracts and registers installed
            verify_and_extract_stt_pack(arc, sha, home=home)
            self.assertTrue(stt_addon_installed(home))
            st = stt_addon_status(home, hw=_hw(16.0, cores=8))
            self.assertTrue(st["installed"])
            self.assertFalse(st["recommended"])

    def test_path_traversal_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            arc = root / "bad.tar.gz"
            with tarfile.open(arc, "w:gz") as tf:
                data = b"evil"
                info = tarfile.TarInfo("../escape.bin")
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            sha = hashlib.sha256(arc.read_bytes()).hexdigest()
            with self.assertRaises(ValueError):
                verify_and_extract_stt_pack(arc, sha, home=root / "h")


class TestASREnhanceAndClarification(unittest.TestCase):
    def test_build_hotwords_concise_and_language_matched(self) -> None:
        en_hw = build_stt_hotwords("en")
        fr_hw = build_stt_hotwords("fr")
        ru_hw = build_stt_hotwords("ru")
        self.assertIn("brightness", en_hw)
        self.assertIn("luminosité", fr_hw)
        self.assertIn("яркость", ru_hw)
        self.assertLessEqual(len(en_hw.split()), 24)

    def test_rescore_prefers_domain_and_penalizes_truncation(self) -> None:
        cands = [
            {"text": "volume", "avg_logprob": -0.45, "no_speech_prob": 0.1, "compression_ratio": 1.0},
            {"text": "turn the volume down", "avg_logprob": -0.48, "no_speech_prob": 0.1, "compression_ratio": 1.1},
        ]
        best = rescore_stt_hypotheses(cands, language="en")
        self.assertEqual(best["text"], "turn the volume down")
        self.assertGreater(
            score_stt_hypothesis(cands[1], language="en"),
            score_stt_hypothesis(cands[0], language="en"),
        )

    def test_suggest_clarification_multilingual_and_safe(self) -> None:
        en = suggest_spoken_clarification("make a sip of it", language="en")
        self.assertIsNotNone(en)
        assert en is not None
        self.assertEqual(en["suggested_text"], "make a zip of it")

        fr = suggest_spoken_clarification("internet est très long", language="fr")
        self.assertIsNotNone(fr)
        assert fr is not None
        self.assertEqual(fr["suggested_text"], "internet est très lent")

        ru = suggest_spoken_clarification("сделай звук подромче", language="ru")
        self.assertIsNotNone(ru)
        assert ru is not None
        self.assertEqual(ru["suggested_text"], "сделай звук погромче")

        # Never suggests destructive actions
        for bad in ("race all my photos", "erase all files", "delete everything"):
            s = suggest_spoken_clarification(bad, language="en")
            if s is not None:
                self.assertNotIn("delete", s["suggested_text"])
                self.assertNotIn("erase", s["suggested_text"])

    def test_spoken_clarification_yes_and_no_in_native_chat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios"
            home = Path(td) / "user"
            base.mkdir()
            home.mkdir()
            r1 = handle_native_chat(
                "сделай звук подромче",
                base_dir=base,
                home_dir=home,
                lang="ru",
                input_style="voice",
                stt_confidence=-0.9,
            )
            self.assertEqual(r1.get("intent"), "voice_clarify_confirm")
            self.assertTrue(r1.get("pending_proposal"))
            # Saying "нет" cancels cleanly
            r_no = handle_native_chat("нет", base_dir=base, home_dir=home, lang="ru", input_style="voice")
            self.assertEqual(r_no.get("intent"), "voice_clarify_cancelled")

            # Ask again and confirm with "да"
            r2 = handle_native_chat(
                "сделай звук подромче",
                base_dir=base,
                home_dir=home,
                lang="ru",
                input_style="voice",
                stt_confidence=-0.9,
            )
            self.assertEqual(r2.get("intent"), "voice_clarify_confirm")
            r_yes = handle_native_chat("да", base_dir=base, home_dir=home, lang="ru", input_style="voice")
            self.assertEqual(r_yes.get("intent"), "everyday_control_volume")


if __name__ == "__main__":
    unittest.main()
