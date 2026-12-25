#!/usr/bin/env bash
set -euo pipefail
# Real-world proof 4: Games end-to-end (real SuperTuxKart 1.4 under Xvfb + real Win32 GUI demo via Wine under Xvfb + Steam on-demand handoff boundary)
# CI skip-if-missing: exits 0 with SKIP if Xvfb or supertuxkart are absent.

if ! command -v Xvfb >/dev/null 2>&1 || ! command -v xdotool >/dev/null 2>&1; then
  echo "SKIP: Xvfb or xdotool not installed"
  exit 0
fi
if ! command -v supertuxkart >/dev/null 2>&1; then
  echo "SKIP: supertuxkart not installed"
  exit 0
fi

export PYTHONPATH="${PYTHONPATH:-src}"
python3 - <<'PY'
import json, os, shutil, subprocess, tempfile, time
from pathlib import Path

from sios.games import (
    GameManager, HardwareSnapshot, READY_PROMPTS, resolve_game,
    verify_no_stores_preinstalled,
)

work = Path(tempfile.mkdtemp(prefix="sios-real-games-"))
xvfb = None
disp = ":94"

try:
    # Start real Xvfb display
    xvfb = subprocess.Popen(
        ["Xvfb", disp, "-screen", "0", "1280x720x24", "-ac"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(0.5)
    env_x = dict(os.environ)
    env_x["DISPLAY"] = disp
    env_x["LIBGL_ALWAYS_SOFTWARE"] = "1"
    env_x["GALLIUM_DRIVER"] = "llvmpipe"

    # 0. Verify zero-preinstalled-stores hard rule
    ok_zero, zero_msg = verify_no_stores_preinstalled(Path("."))
    assert ok_zero, f"Zero-stores invariant violated: {zero_msg}"

    # 1. Real SuperTuxKart 1.4 through GameManager.prepare_game() -> real Xvfb launch -> real X11 window detection
    gm = GameManager(home=work / "home", lang="en")
    hw = HardwareSnapshot(cpu_cores=8, ram_gb=15.0, gpu_vendor="none", gpu_name="Software llvmpipe", vram_gb=0.0, vulkan_ok=False, free_disk_gb=25.0)

    win_info = {}
    def real_stk_launch(game, recipe):
        t0 = time.time()
        p = subprocess.Popen(
            ["supertuxkart", "--no-console", "--screensize=800x600", "--windowed"],
            env=env_x, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.time() + 25.0
            wid = ""
            while time.time() < deadline:
                if p.poll() is not None:
                    break
                r = subprocess.run(
                    ["xdotool", "search", "--name", "SuperTuxKart"],
                    env=env_x, capture_output=True, text=True,
                )
                wids = [w.strip() for w in r.stdout.splitlines() if w.strip()]
                if wids:
                    wid = wids[0]
                    break
                time.sleep(0.3)
            if not wid:
                return False, "SuperTuxKart window did not appear under Xvfb"
            title = subprocess.check_output(["xdotool", "getwindowname", wid], env=env_x, text=True).strip()
            geom = subprocess.check_output(["xdotool", "getwindowgeometry", "--shell", wid], env=env_x, text=True).strip().replace("\n", " ")
            win_info.update({"wid": wid, "title": title, "geom": geom, "launch_s": round(time.time() - t0, 2)})
            return True, f"Window detected: {title} ({wid})"
        finally:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    p.kill()

    res_stk = gm.prepare_game("play supertuxkart", hw=hw, online=True, launch_test=real_stk_launch)
    assert res_stk.ok and res_stk.voice_prompt == READY_PROMPTS["en"], f"STK pipeline failed: {res_stk}"
    print("PASS linux_game_supertuxkart", json.dumps({
        "title": res_stk.game_title, "status": res_stk.status,
        "voice_prompt": res_stk.voice_prompt,
        "profile": res_stk.profile,
        **win_info,
    }))

    # 2. Real Win32 GUI game/demo .exe under real Wine + Xvfb (if wine + mingw available)
    if shutil.which("wine") and shutil.which("x86_64-w64-mingw32-gcc"):
        c_src = work / "demo_game.c"
        exe = work / "demo_game.exe"
        c_src.write_text('''#include <windows.h>
LRESULT CALLBACK WndProc(HWND h, UINT m, WPARAM w, LPARAM l) {
    if (m == WM_DESTROY) { PostQuitMessage(0); return 0; }
    return DefWindowProcA(h, m, w, l);
}
int WINAPI WinMain(HINSTANCE hi, HINSTANCE hp, LPSTR cmd, int n) {
    WNDCLASSA wc = {0}; wc.lpfnWndProc = WndProc; wc.hInstance = hi; wc.lpszClassName = "SiOSGameDemo";
    RegisterClassA(&wc);
    HWND h = CreateWindowA("SiOSGameDemo", "SiOS Real Wine Game Demo", WS_OVERLAPPEDWINDOW | WS_VISIBLE, 50, 50, 640, 480, 0, 0, hi, 0);
    ShowWindow(h, SW_SHOW); UpdateWindow(h);
    MSG msg;
    while (GetMessageA(&msg, 0, 0, 0)) { TranslateMessage(&msg); DispatchMessageA(&msg); }
    return 0;
}
''')
        subprocess.run(["x86_64-w64-mingw32-gcc", str(c_src), "-o", str(exe), "-mwindows"], check=True)
        wenv = dict(env_x)
        wenv["WINEPREFIX"] = str(work / "winepfx")
        wenv["WINEDEBUG"] = "-all"
        t0 = time.time()
        wp = subprocess.Popen(["wine", str(exe)], env=wenv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wid_w = ""
        try:
            deadline = time.time() + 30.0
            while time.time() < deadline:
                if wp.poll() is not None:
                    break
                r = subprocess.run(["xdotool", "search", "--name", "SiOS Real Wine Game Demo"], env=env_x, capture_output=True, text=True)
                wids = [w.strip() for w in r.stdout.splitlines() if w.strip()]
                if wids:
                    wid_w = wids[0]
                    break
                time.sleep(0.3)
            assert wid_w, "Wine game demo window did not appear under Xvfb"
            w_title = subprocess.check_output(["xdotool", "getwindowname", wid_w], env=env_x, text=True).strip()
            print("PASS windows_game_demo_wine", json.dumps({"wid": wid_w, "title": w_title, "launch_s": round(time.time() - t0, 2)}))
        finally:
            if wp.poll() is None:
                wp.terminate()
                try:
                    wp.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    wp.kill()
            subprocess.run(["wineserver", "-k"], env=wenv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # 3. Steam on-demand store boundary (stop at sign-in handoff without login)
    handoff_seen = []
    def steam_prompt(game, stores):
        handoff_seen.append((game.slug, list(stores)))
        return "steam"
    hw_cs2 = HardwareSnapshot(cpu_cores=8, ram_gb=15.0, gpu_vendor="none", gpu_name="Software llvmpipe", vram_gb=2.0, vulkan_ok=True, free_disk_gb=60.0)
    res_cs2_nogpu = gm.prepare_game("Counter-Strike 2", hw=hw_cs2, online=True, store_prompt=steam_prompt)
    assert (not res_cs2_nogpu.ok) and "No hardware GPU" in res_cs2_nogpu.reply, f"Expected honest no-GPU reason: {res_cs2_nogpu.reply}"
    res_cs2 = gm.prepare_game("Counter-Strike 2", hw=hw_cs2, online=True, allow_low_settings=True, store_prompt=steam_prompt, launch_test=lambda g, r: (True, "handoff-stop"))
    assert res_cs2.store == "steam" and res_cs2.client_installed_on_demand == "steam" and bool(res_cs2.signin_prompt), f"Steam handoff failed: {res_cs2}"
    print("PASS steam_on_demand_boundary", json.dumps({
        "zero_preinstalled_stores": ok_zero,
        "title": res_cs2.game_title,
        "store": res_cs2.store,
        "client_installed_on_demand": res_cs2.client_installed_on_demand,
        "signin_prompt": res_cs2.signin_prompt[:120],
        "status": res_cs2.status,
        "ok": res_cs2.ok,
    }))
finally:
    if xvfb is not None and xvfb.poll() is None:
        xvfb.terminate()
        xvfb.wait(timeout=3)
    shutil.rmtree(work, ignore_errors=True)

print("AREA 4 PASS: all real Games checks succeeded")
PY
