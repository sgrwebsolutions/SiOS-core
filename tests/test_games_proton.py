"""Unit tests for SiOS Proton & Games Compatibility (ADR 0065)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from sios.ants.signing import Signer
from sios.games import (
    GameFixRecipe,
    apply_game_fix_recipe,
    check_anti_cheat,
    check_game_readiness,
    export_compat_dataset,
    load_game_fix_recipe,
    lookup_game_compat,
    route_game_exe_installer,
    sign_compat_dataset,
    verify_compat_dataset,
)
from sios.goals.intents import parse_goal_intent
from sios.hardware import GpuInfo, HardwareProfile
from sios.modes import set_mode
from sios.opener.ladder import hardened_open
from sios.privacy.receipt import build_weekly_receipt, verify_receipt


def _hw(ram_gb: int, cores: int, vram_gb: int = 0, vendor: str = "nvidia", gpu_name: str = "RTX 4070", disk_gb: float = 200.0) -> HardwareProfile:
    gpus = [GpuInfo(name=gpu_name, vendor=vendor, memory_mb=vram_gb * 1024)] if vram_gb > 0 else []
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
        ram_available_mb=int(ram_gb * 1024 * 0.75),
        gpus=gpus,
        storage_total_gb=disk_gb * 2,
        storage_free_gb=disk_gb,
    )


class ProtonGamesCompatTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="sios-games-proton-")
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

    def test_multilingual_chat_intents_en_fr_ru(self) -> None:
        i_en = parse_goal_intent("I wanna run Cyberpunk")
        i_fr = parse_goal_intent("Je veux lancer Cyberpunk")
        i_ru = parse_goal_intent("Хочу запустить Киберпанк")
        self.assertIsNotNone(i_en)
        self.assertIsNotNone(i_fr)
        self.assertIsNotNone(i_ru)
        self.assertEqual(i_en.goal_id, "play_game")
        self.assertEqual(i_fr.goal_id, "play_game")
        self.assertEqual(i_ru.goal_id, "play_game")
        self.assertIn("Everything is ready", i_en.ready_title)
        self.assertIn("Tout est prêt", i_fr.ready_title)
        self.assertIn("Всё готово", i_ru.ready_title)

    def test_signed_protondb_dataset_and_local_vs_connected_lookup(self) -> None:
        ds = export_compat_dataset()
        signer = Signer.generate()
        trusted = {signer.node_id: signer.public}
        env = sign_compat_dataset(ds, signer)
        ok, _ = verify_compat_dataset(env, trusted)
        self.assertTrue(ok)

        bad = json.loads(json.dumps(env))
        bad["dataset"]["schema_version"] = 999
        ok_bad, _ = verify_compat_dataset(bad, trusted)
        self.assertFalse(ok_bad)

        set_mode("local")
        _, m_loc = lookup_game_compat("Cyberpunk 2077", online=True, http_get=lambda _u: {"tier": "platinum"})
        self.assertFalse(m_loc["network_used"])

        set_mode("connected")
        e_on, m_on = lookup_game_compat("Cyberpunk 2077", online=True, http_get=lambda _u: {"tier": "platinum"})
        self.assertTrue(m_on["network_used"])
        self.assertIsNotNone(e_on)
        self.assertEqual(e_on.protondb_tier, "platinum")

    def test_readiness_store_ambiguity_gpu_tiers_and_anticheat(self) -> None:
        hw_rtx = _hw(32, 12, 12, "nvidia", "RTX 4070", 250.0)
        hw_mid = _hw(16, 6, 6, "amd", "RX 6600", 180.0)
        hw_weak = _hw(4, 2, 0, "none", "none", 120.0)

        # Ambiguous store asks user instead of preinstalling/guessing
        amb = check_game_readiness("Cyberpunk 2077", hw_rtx, free_disk_gb=250.0)
        self.assertTrue(amb.needs_store_choice)
        self.assertEqual(set(amb.available_stores), {"steam", "gog"})

        # DX12 RTX -> VKD3D-Proton, great tier, gamescope + gamemode + shader cache
        rtx = check_game_readiness(
            "Cyberpunk 2077", hw_rtx, store="steam", free_disk_gb=250.0,
            controller_probe=lambda: {"detected": True, "devices": ["js0"], "note": "Gamepad ready"},
            lang="en",
        )
        self.assertTrue(rtx.ok)
        self.assertEqual(rtx.compat_layer["translator"], "vkd3d-proton")
        self.assertEqual(rtx.compat_layer["performance_tier"], "great")
        self.assertTrue(Path(rtx.compat_layer["shader_cache_dir"]).is_dir())
        self.assertEqual(rtx.ready_prompt, "Everything is ready. You wanna play now?")

        # DX11 mid GPU -> DXVK
        w3 = check_game_readiness("The Witcher 3", hw_mid, store="gog", free_disk_gb=180.0)
        self.assertTrue(w3.ok)
        self.assertEqual(w3.compat_layer["translator"], "dxvk")

        # Weak PC -> honest "will run poorly" warning + FSR + wined3d_lavapipe
        weak = check_game_readiness("Cyberpunk 2077", hw_weak, store="steam", free_disk_gb=120.0)
        self.assertEqual(weak.compat_layer["performance_tier"], "struggle")
        self.assertEqual(weak.compat_layer["translator"], "wined3d_lavapipe")
        self.assertTrue(weak.compat_layer["use_fsr"])
        self.assertIn("will run poorly", weak.weak_pc_warning)

        # Kernel anti-cheat honest refusal up front
        val = check_game_readiness("Valorant", hw_rtx, lang="en")
        self.assertFalse(val.ok)
        self.assertTrue(val.anti_cheat["blocked"])
        self.assertTrue(check_anti_cheat("Fortnite", lang="fr").blocked)
        self.assertTrue(check_anti_cheat("League of Legends", lang="ru").blocked)

    def test_per_game_fix_recipes_open_anything_exe_and_privacy_receipt(self) -> None:
        rec = GameFixRecipe(
            game_slug="cyberpunk_2077",
            game_name="Cyberpunk 2077",
            proton_version="Proton Experimental",
            translator="vkd3d-proton",
            launch_options="gamemoderun VKD3D_CONFIG=dxr11 %command% --launcher-skip",
            env_vars={"VKD3D_CONFIG": "dxr11"},
            winetricks=["vcrun2022"],
            version=1,
        )
        ok_res = apply_game_fix_recipe(rec, home=self.home)
        self.assertTrue(ok_res["ok"], ok_res)
        self.assertTrue(ok_res["rewind_snapshot_id"])

        reg_res = apply_game_fix_recipe(
            GameFixRecipe(game_slug="cyberpunk_2077", game_name="Cyberpunk 2077", proton_version="Proton 8.0", translator="wined3d", launch_options="bad", version=2),
            home=self.home,
            baseline_probe=lambda _p: 0.9,
            candidate_probe=lambda _p: 0.2,
        )
        self.assertEqual(reg_res["status"], "rejected")

        can_res = apply_game_fix_recipe(
            GameFixRecipe(game_slug="cyberpunk_2077", game_name="Cyberpunk 2077", proton_version="GE-Proton9-22", translator="vkd3d-proton", launch_options="can", version=3),
            home=self.home,
            extra_health_check=lambda: (False, "crash"),
        )
        self.assertEqual(can_res["status"], "auto_rolled_back")
        loaded = load_game_fix_recipe("cyberpunk_2077", home=self.home)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.version, 1)

        # Open-anything routing for Windows .exe game installers
        cp_exe = self.root / "Cyberpunk2077_Setup.exe"
        cp_exe.write_bytes(b"MZ" + b"\x00" * 126)
        val_exe = self.root / "Valorant_Installer.exe"
        val_exe.write_bytes(b"MZ" + b"\x00" * 126)
        r_cp = hardened_open(str(cp_exe), dry_run=True, use_bwrap=False, use_cgroups=False)
        r_val = hardened_open(str(val_exe), dry_run=True, use_bwrap=False, use_cgroups=False)
        self.assertTrue(r_cp.ok)
        self.assertEqual(r_cp.strategy, "proton_game")
        self.assertFalse(r_val.ok)
        self.assertEqual(r_val.strategy, "proton_anticheat_blocked")

        # Privacy receipt includes games section
        check_game_readiness("Cyberpunk 2077", _hw(32, 12, 12), store="steam", free_disk_gb=250.0)
        receipt = build_weekly_receipt(self.home)
        ok_p, _ = verify_receipt(receipt, self.home)
        self.assertTrue(ok_p)
        gsec = receipt["payload"].get("games") or {}
        self.assertFalse(gsec.get("stores_preinstalled"))
        self.assertGreaterEqual(gsec.get("per_game_fix_recipes", 0), 1)
        self.assertFalse(gsec.get("telemetry_shared"))


if __name__ == "__main__":
    unittest.main()
