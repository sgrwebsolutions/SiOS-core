#!/usr/bin/env python3
"""Real box end-to-end proof of SiOS Proton & Games Compatibility (ADR 0065)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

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
    select_compat_layer,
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
        hostname="game-pc",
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


def _run_real_wine_probe(parent_dir: Path) -> dict:
    wine_bin = shutil.which("wine") or shutil.which("wine64")
    if not wine_bin:
        return {"available": False, "ok": False, "output": "wine not installed"}
    pfx = parent_dir / "wineprefix"
    env = dict(os.environ)
    env["WINEPREFIX"] = str(pfx)
    env["WINEDEBUG"] = "-all"
    env["DISPLAY"] = ""
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            [wine_bin, "cmd", "/c", "echo SIOS_WINE_REAL_OK"],
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
        )
        out = (proc.stdout or "").strip()
        return {
            "available": True,
            "ok": proc.returncode == 0 and "SIOS_WINE_REAL_OK" in out,
            "exit_code": proc.returncode,
            "elapsed_s": round(time.monotonic() - t0, 2),
            "output": out[:120],
        }
    except Exception as exc:
        return {"available": True, "ok": False, "output": str(exc)}


def run_proof() -> dict:
    t_all = time.monotonic()
    # Use a user-owned parent dir under $HOME/.cache so Wine accepts WINEPREFIX ownership
    wine_parent = Path.home() / ".cache" / f"sios-games-proof-{os.getpid()}"
    wine_parent.mkdir(parents=True, exist_ok=True)
    try:
        wine_probe = _run_real_wine_probe(wine_parent)
    finally:
        shutil.rmtree(wine_parent, ignore_errors=True)

    with tempfile.TemporaryDirectory(prefix="sios-games-e2e-proof-") as td:
        root = Path(td)
        home = root / "home"
        home.mkdir(parents=True, exist_ok=True)
        old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(home)
        try:
            # 1. EN / FR / RU chat intent parsing ("I wanna run Cyberpunk" etc.)
            i_en = parse_goal_intent("I wanna run Cyberpunk")
            i_fr = parse_goal_intent("Je veux lancer Cyberpunk")
            i_ru = parse_goal_intent("Хочу запустить Киберпанк")
            intents_ok = (
                i_en is not None and i_en.goal_id == "play_game" and "Everything is ready" in i_en.ready_title
                and i_fr is not None and i_fr.goal_id == "play_game" and "Tout est prêt" in i_fr.ready_title
                and i_ru is not None and i_ru.goal_id == "play_game" and "Всё готово" in i_ru.ready_title
            )

            # 2. Signed cached ProtonDB dataset + Local vs Connected online lookup
            ds = export_compat_dataset()
            signer = Signer.generate()
            trusted = {signer.node_id: signer.public}
            env_sig = sign_compat_dataset(ds, signer)
            bad_sig = json.loads(json.dumps(env_sig))
            bad_sig["dataset"]["schema_version"] = 999
            ok_good, _ = verify_compat_dataset(env_sig, trusted)
            ok_bad, _ = verify_compat_dataset(bad_sig, trusted)

            set_mode("local")
            _, meta_loc = lookup_game_compat("Cyberpunk 2077", online=True, http_get=lambda _u: {"tier": "platinum"})
            set_mode("connected")
            e_on, meta_on = lookup_game_compat("Cyberpunk 2077", online=True, http_get=lambda _u: {"tier": "platinum"})

            # 3. Store ambiguity + Readiness flow across GPU & weak-PC tiers
            hw_rtx = _hw(32, 12, 12, "nvidia", "RTX 4070", 250.0)
            hw_mid = _hw(16, 6, 6, "amd", "RX 6600", 180.0)
            hw_weak = _hw(4, 2, 0, "none", "none", 120.0)

            r_ambig = check_game_readiness("Cyberpunk 2077", hw_rtx, free_disk_gb=250.0)
            r_rtx_en = check_game_readiness(
                "Cyberpunk 2077", hw_rtx, store="steam", free_disk_gb=250.0,
                controller_probe=lambda: {"detected": True, "devices": ["js0"], "note": "DualSense ready"},
                lang="en",
            )
            r_rtx_fr = check_game_readiness("Cyberpunk 2077", hw_rtx, store="steam", free_disk_gb=250.0, lang="fr")
            r_rtx_ru = check_game_readiness("Cyberpunk 2077", hw_rtx, store="steam", free_disk_gb=250.0, lang="ru")
            r_w3_mid = check_game_readiness("The Witcher 3", hw_mid, store="gog", free_disk_gb=180.0, lang="en")
            r_weak = check_game_readiness("Cyberpunk 2077", hw_weak, store="steam", free_disk_gb=120.0, lang="en")

            # 4. Kernel anti-cheat honest refusal up front
            ac_val = check_game_readiness("Valorant", hw_rtx, lang="en")
            ac_fn = check_anti_cheat("Fortnite", lang="fr")
            ac_lol = check_anti_cheat("League of Legends", lang="ru")

            # 5. Per-game self-improving fix recipes (apply + regression reject + canary rollback)
            cp_recipe = GameFixRecipe(
                game_slug="cyberpunk_2077",
                game_name="Cyberpunk 2077",
                proton_version="Proton Experimental",
                translator="vkd3d-proton",
                launch_options="gamemoderun VKD3D_CONFIG=dxr11 %command% --launcher-skip",
                env_vars={"VKD3D_CONFIG": "dxr11"},
                winetricks=["vcrun2022"],
                version=1,
            )
            rec_ok = apply_game_fix_recipe(cp_recipe, home=home)
            rec_reg = apply_game_fix_recipe(
                GameFixRecipe(
                    game_slug="cyberpunk_2077",
                    game_name="Cyberpunk 2077",
                    proton_version="Proton 8.0",
                    translator="wined3d",
                    launch_options="broken %command%",
                    version=2,
                ),
                home=home,
                baseline_probe=lambda _p: 0.9,
                candidate_probe=lambda _p: 0.2,
            )
            rec_canary = apply_game_fix_recipe(
                GameFixRecipe(
                    game_slug="cyberpunk_2077",
                    game_name="Cyberpunk 2077",
                    proton_version="GE-Proton9-22",
                    translator="vkd3d-proton",
                    launch_options="canary %command%",
                    version=3,
                ),
                home=home,
                extra_health_check=lambda: (False, "simulated game crash"),
            )
            loaded_after = load_game_fix_recipe("cyberpunk_2077", home=home)

            # 6. "Open anything" routing for Windows .exe game installers
            cp_exe = root / "Cyberpunk2077_Setup.exe"
            cp_exe.write_bytes(b"MZ" + b"\x00" * 126)
            val_exe = root / "Valorant_Installer.exe"
            val_exe.write_bytes(b"MZ" + b"\x00" * 126)
            open_cp = hardened_open(str(cp_exe), dry_run=True, use_bwrap=False, use_cgroups=False)
            open_val = hardened_open(str(val_exe), dry_run=True, use_bwrap=False, use_cgroups=False)

            # 7. Weekly Privacy Receipt (games section)
            receipt = build_weekly_receipt(home)
            priv_ok, _ = verify_receipt(receipt, home)
            games_sec = receipt["payload"].get("games") or {}

            return {
                "elapsed_s": round(time.monotonic() - t_all, 2),
                "real_wine_probe": wine_probe,
                "intents_en_fr_ru_ok": intents_ok,
                "signed_dataset_ok": ok_good and (not ok_bad),
                "protondb_local_offline_ok": not meta_loc["network_used"],
                "protondb_connected_online_ok": meta_on["network_used"] and e_on is not None and e_on.protondb_tier == "platinum",
                "store_ambiguity_asked": r_ambig.needs_store_choice and set(r_ambig.available_stores) == {"steam", "gog"},
                "cyberpunk_rtx_ready": (
                    r_rtx_en.ok
                    and r_rtx_en.compat_layer["translator"] == "vkd3d-proton"
                    and r_rtx_en.compat_layer["performance_tier"] == "great"
                    and r_rtx_en.ready_prompt == "Everything is ready. You wanna play now?"
                    and r_rtx_fr.ready_prompt == "Tout est prêt. Tu veux jouer maintenant ?"
                    and r_rtx_ru.ready_prompt == "Всё готово. Хочешь поиграть сейчас?"
                ),
                "witcher3_dxvk_ok": r_w3_mid.ok and r_w3_mid.compat_layer["translator"] == "dxvk",
                "weak_pc_honest_warning": (
                    r_weak.compat_layer["performance_tier"] == "struggle"
                    and r_weak.compat_layer["use_fsr"]
                    and "will run poorly" in r_weak.weak_pc_warning
                ),
                "anticheat_honest_refusals": (not ac_val.ok) and ac_val.anti_cheat["blocked"] and ac_fn.blocked and ac_lol.blocked,
                "game_recipe_applied_ok": rec_ok["ok"] and bool(rec_ok["rewind_snapshot_id"]),
                "game_recipe_regression_rejected": rec_reg["status"] == "rejected",
                "game_recipe_canary_rolled_back": rec_canary["status"] == "auto_rolled_back" and loaded_after is not None and loaded_after.version == 1,
                "open_anything_exe_game_routed": open_cp.ok and open_cp.strategy == "proton_game",
                "open_anything_exe_anticheat_blocked": (not open_val.ok) and open_val.strategy == "proton_anticheat_blocked",
                "privacy_receipt_games_ok": priv_ok and (not games_sec.get("stores_preinstalled")) and games_sec.get("per_game_fix_recipes", 0) >= 1,
                "privacy_games_section": games_sec,
            }
        finally:
            if old_home is None:
                os.environ.pop("SIOS_HOME", None)
            else:
                os.environ["SIOS_HOME"] = old_home


if __name__ == "__main__":
    rep = run_proof()
    print(json.dumps(rep, indent=2))
    ok = (
        rep["real_wine_probe"]["ok"]
        and rep["intents_en_fr_ru_ok"]
        and rep["signed_dataset_ok"]
        and rep["protondb_local_offline_ok"]
        and rep["protondb_connected_online_ok"]
        and rep["store_ambiguity_asked"]
        and rep["cyberpunk_rtx_ready"]
        and rep["witcher3_dxvk_ok"]
        and rep["weak_pc_honest_warning"]
        and rep["anticheat_honest_refusals"]
        and rep["game_recipe_applied_ok"]
        and rep["game_recipe_regression_rejected"]
        and rep["game_recipe_canary_rolled_back"]
        and rep["open_anything_exe_game_routed"]
        and rep["open_anything_exe_anticheat_blocked"]
        and rep["privacy_receipt_games_ok"]
    )
    raise SystemExit(0 if ok else 1)
