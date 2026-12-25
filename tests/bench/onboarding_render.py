#!/usr/bin/env python3
"""Render every onboarding step under Xvfb and check the frame is not blank."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
STEPS = [
    "first-boot-scan",
    "first-boot-language",
    "first-boot-voice",
    "first-boot-wifi",
    "first-boot-mode",
    "first-boot-ants",
    "first-boot-import",
    "first-boot-ready",
]


def render(step: str, tier: str, out: Path) -> dict:
    state = Path(f"/tmp/sios-onboard-{tier}-{step}.state")
    state.write_text(step + "\n", encoding="utf-8")
    done = Path("/tmp/sios-ui-screen-done")
    if done.exists():
        done.unlink()
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO / "src")
    env["SIOS_UI_STATE_FILE"] = str(state)
    env["SIOS_HOME"] = f"/tmp/sios-onboard-home-{tier}"
    env["GDK_BACKEND"] = "x11"
    if tier == "weak":
        env["SIOS_COMFORT"] = "quiet"
        env["SIOS_ONBOARD_TIER"] = "weak"
    proc = subprocess.Popen(
        [sys.executable, "-c", "from sios.ui.app import launch_breath_ui; launch_breath_ui(fullscreen=False)"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    t0 = time.time()
    while time.time() - t0 < 12:
        if done.exists() and done.read_text().strip() == step:
            break
        time.sleep(0.2)
    time.sleep(0.6)
    shot = subprocess.run(["import", "-window", "root", str(out)], capture_output=True, text=True)
    proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
    ok = out.is_file() and out.stat().st_size > 2000 and shot.returncode == 0
    colors = 0
    if ok:
        ident = subprocess.run(["identify", "-format", "%k", str(out)], capture_output=True, text=True)
        try:
            colors = int(ident.stdout.strip() or "0")
        except ValueError:
            colors = 0
        ok = colors > 8
    return {"step": step, "tier": tier, "ok": ok, "colors": colors, "bytes": out.stat().st_size if out.is_file() else 0}


def main() -> None:
    outdir = Path("/tmp/sios-onboard-shots")
    outdir.mkdir(exist_ok=True)
    results = []
    for tier in ("weak", "strong"):
        for step in STEPS:
            results.append(render(step, tier, outdir / f"{tier}-{step}.png"))
    print(json.dumps({"results": results, "passed": all(r["ok"] for r in results)}, indent=1))


if __name__ == "__main__":
    main()
