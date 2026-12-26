"""End-to-end tests for SiOS Games Flow (ADR 0043)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sios.games.catalog import HardwareSnapshot, resolve_game
from sios.games.pipeline import GameManager
from sios.games.stores import PREINSTALLED_STORES_DEFAULT, verify_no_stores_preinstalled
from sios.games.ui_cards import format_card_model


class GamesEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_no_game_stores_preinstalled_hard_rule(self) -> None:
        self.assertEqual(PREINSTALLED_STORES_DEFAULT, ())
        ok, hits = verify_no_stores_preinstalled(Path(__file__).resolve().parents[1])
        self.assertTrue(ok, f"Unexpected preinstalled store refs: {hits}")

    def test_multilingual_fuzzy_voice_resolution(self) -> None:
        self.assertEqual(resolve_game("I wanna run Cyberpunk").slug, "cyberpunk-2077")
        self.assertEqual(resolve_game("CP2077").slug, "cyberpunk-2077")
        self.assertEqual(resolve_game("Cyberpnk").slug, "cyberpunk-2077")
        self.assertEqual(resolve_game("GTA 5").slug, "gta-v")
        self.assertEqual(resolve_game("je veux jouer à le Witcher 3").slug, "the-witcher-3")
        self.assertEqual(resolve_game("я хочу поиграть в ведьмак 3").slug, "the-witcher-3")
        self.assertEqual(resolve_game("Valorant").slug, "valorant")

    def test_cyberpunk_nvidia_desktop_steam_end_to_end_and_direct_relaunch(self) -> None:
        mgr = GameManager(home=self.home, lang="en")
        self.assertEqual(mgr.installed_clients, set())  # Nothing preinstalled!

        hw = HardwareSnapshot(cpu_cores=12, ram_gb=32, gpu_vendor="nvidia", gpu_name="RTX 4070", vram_gb=12, vulkan_ok=True, free_disk_gb=400, controllers=["Xbox Wireless Controller"])
        progress_events: list[dict] = []
        res = mgr.prepare_game(
            "I wanna run Cyberpunk",
            hw=hw,
            store_prompt=lambda _g, _s: "steam",
            progress_cb=progress_events.append,
            pair_bluetooth_controllers=["DualSense"],
        )
        self.assertTrue(res.ok, res.reply)
        self.assertEqual(res.status, "ready")
        self.assertEqual(res.store, "steam")
        self.assertEqual(res.client_installed_on_demand, "steam")
        self.assertTrue(res.asked_store_choice)
        self.assertIn("never sees your password", res.signin_prompt.lower())
        self.assertTrue(res.gpu_driver_ready and res.vulkan_ready and res.dxvk_enabled and res.vkd3d_enabled and res.shader_precached)
        self.assertEqual(res.profile["upscaler"], "DLSS")
        self.assertEqual(res.profile["preset"], "high")
        self.assertTrue(res.profile["quiet_helper"] and res.profile["voice_suppression"])
        self.assertIn("DualSense (Bluetooth paired)", res.controllers_ready)
        self.assertEqual(len(progress_events), 3)
        self.assertEqual(res.voice_prompt, "Everything is ready, you wanna play now?")

        # Clean card model (no mascots)
        card = format_card_model(mgr.library["cyberpunk-2077"])
        self.assertEqual(card["title"], "Cyberpunk 2077")
        self.assertIn("DLSS", card["subtitle"])

        # Next time: "play Cyberpunk" launches directly!
        res2 = mgr.prepare_game("play Cyberpunk", hw=hw)
        self.assertEqual(res2.status, "launched")

    def test_witcher3_gog_heroic_multi_store_remembered(self) -> None:
        mgr = GameManager(home=self.home, lang="fr")
        asks = []

        def ask_store(g, stores):
            asks.append((g.slug, stores))
            return "gog"

        hw = HardwareSnapshot(gpu_vendor="amd", vram_gb=8, ram_gb=16, free_disk_gb=250)
        res = mgr.prepare_game("je veux jouer à le Witcher 3", hw=hw, store_prompt=ask_store)
        self.assertTrue(res.ok)
        self.assertEqual(res.store, "gog")
        self.assertEqual(res.client_installed_on_demand, "heroic")
        self.assertEqual(res.profile["upscaler"], "FSR")
        self.assertEqual(res.voice_prompt, "Tout est prêt, tu veux jouer maintenant ?")
        self.assertEqual(len(asks), 1)

        # Uninstall and re-prepare -> store choice is REMEMBERED, never asked twice!
        mgr.uninstall_game("witcher 3")
        res_again = mgr.prepare_game("witcher 3", hw=hw, store_prompt=ask_store)
        self.assertTrue(res_again.ok)
        self.assertFalse(res_again.asked_store_choice)
        self.assertEqual(len(asks), 1)

    def test_native_and_free_games_install_no_store_client(self) -> None:
        mgr = GameManager(home=self.home)
        hw = HardwareSnapshot(gpu_vendor="intel", vram_gb=4, ram_gb=8, free_disk_gb=100)
        r_free = mgr.prepare_game("play 0 A.D.", hw=hw)
        self.assertTrue(r_free.ok)
        self.assertEqual(r_free.client_installed_on_demand, "")
        self.assertEqual(mgr.installed_clients, set())

        r_cs2 = mgr.prepare_game("play CS2", hw=hw)
        self.assertTrue(r_cs2.ok)
        self.assertEqual(r_cs2.store, "steam")
        self.assertEqual(r_cs2.recipe_used, "native-vulkan")

    def test_valorant_anticheat_honest_refusal_and_dont_own_buy_links(self) -> None:
        mgr = GameManager(home=self.home)
        r_val = mgr.prepare_game("I wanna run Valorant")
        self.assertFalse(r_val.ok)
        self.assertEqual(r_val.status, "refused_anticheat")
        self.assertIn("vanguard", r_val.reply.lower())
        self.assertTrue(len(r_val.alternatives) >= 2)

        r_buy = mgr.prepare_game("play Cyberpunk", store_prompt=lambda _g, _s: "dont_own")
        self.assertFalse(r_buy.ok)
        self.assertEqual(r_buy.status, "buy_options")
        self.assertIn("steam", r_buy.buy_urls)
        self.assertIn("never buys", r_buy.reply.lower())

    def test_too_weak_pc_out_of_disk_and_offline_queue(self) -> None:
        mgr = GameManager(home=self.home)

        # Too weak PC -> suggests low settings or cloud (GeForce NOW)
        weak_hw = HardwareSnapshot(cpu_cores=2, ram_gb=4, gpu_vendor="intel", vram_gb=1, free_disk_gb=200)
        r_weak = mgr.prepare_game("Cyberpunk", hw=weak_hw)
        self.assertEqual(r_weak.status, "too_weak_options")
        self.assertIn("GeForce NOW", r_weak.cloud_options)

        # Out of disk -> suggests alternate drive!
        tight_hw = HardwareSnapshot(free_disk_gb=20, extra_drives=[{"mount": "/mnt/games", "free_gb": 500}])
        r_disk = mgr.prepare_game("Cyberpunk", hw=tight_hw)
        self.assertEqual(r_disk.status, "out_of_disk")
        self.assertEqual(r_disk.suggested_drive, "/mnt/games")

        # Offline -> honest explanation + queued!
        r_off = mgr.prepare_game("Cyberpunk", online=False)
        self.assertEqual(r_off.status, "queued_offline")
        self.assertIn("cyberpunk-2077", mgr.queued_offline)

    def test_launch_crash_recipe_fallback_and_refcounted_uninstall(self) -> None:
        mgr = GameManager(home=self.home)
        attempts = []

        def flaky_launch(_g, rec):
            attempts.append(rec.name)
            return (False, "SIGSEGV") if len(attempts) == 1 else (True, "OK")

        res = mgr.prepare_game("Cyberpunk", store_prompt=lambda _g, _s: "steam", launch_test=flaky_launch)
        self.assertTrue(res.ok)
        self.assertEqual(res.tried_recipes, ["proton-ge-dx12", "proton-exp-no-overlay"])
        self.assertEqual(res.recipe_used, "proton-exp-no-overlay")
        self.assertTrue(res.recipe_saved)
        self.assertFalse(res.shared_to_ants)  # opt-in only!

        # Install second Steam game (CS2), uninstall Cyberpunk -> Steam KEPT!
        mgr.prepare_game("CS2")
        ok1, _m1, d1 = mgr.uninstall_game("Cyberpunk")
        self.assertTrue(ok1)
        self.assertEqual(d1["removed_client"], "")
        self.assertIn("steam", mgr.installed_clients)

        # Uninstall CS2 (last Steam game) -> Steam REMOVED cleanly!
        ok2, _m2, d2 = mgr.uninstall_game("CS2")
        self.assertTrue(ok2)
        self.assertEqual(d2["removed_client"], "steam")
        self.assertNotIn("steam", mgr.installed_clients)


if __name__ == "__main__":
    unittest.main()
