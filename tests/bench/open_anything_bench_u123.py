#!/usr/bin/env python3
"""Frozen unseen benchmark for SiOS Upgrade 123 (ADR 0196): Open Anything reliability.

Frozen before implementation/tuning. Do not edit cases after the freeze hash is recorded.
All fixtures are small synthetic files generated at run time (no committed binaries).
Launches, package installs and Wine go through the existing simulated opener system
(SIOS_OPEN=simulate), so no real Wine, network or display is needed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

os.environ["SIOS_LLM"] = "mock"
os.environ.setdefault("SIOS_COMFORT", "off")
os.environ["SIOS_OPEN"] = "simulate"
os.environ["SIOS_ROOT"] = str(ROOT)

LATENCY_LIMIT_MS = 4000.0

RAW_ERROR_RE = re.compile(
    r"(traceback|errno|exception|nonetype|keyerror|filenotfounderror|permissionerror|"
    r"exit \d+|segmentation fault|core dumped|command not found|\[errno|failed:|error:)",
    re.I,
)
NEXT_STEP_RE = re.compile(
    r"(next step|you can|say |tell me|want me|shall i|should i|\?|instead|try |look for|"
    r"download|install|open it|manual|extract|run it|approve|enable|connect|free up|undo)",
    re.I,
)


# ---------------------------------------------------------------- fixtures
def pe(extra: bytes = b"", machine: int = 0x8664) -> bytes:
    head = b"MZ" + b"\x00" * 0x3A + (0x40).to_bytes(4, "little") + b"PE\x00\x00"
    return head + struct.pack("<H", machine) + b"\x00" * 300 + extra


def ole() -> bytes:
    return b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 512


def appimage() -> bytes:
    return b"\x7fELF\x02\x01\x01\x00" + b"AI\x02" + b"\x00" * 600


def dmg() -> bytes:
    buf = bytearray(b"\x00" * 2048)
    buf[-512:-508] = b"koly"
    return bytes(buf)


def make_fixtures(dl: Path) -> dict[str, Path]:
    f: dict[str, Path] = {}

    def put(key: str, name: str, data: bytes | str) -> None:
        p = dl / name
        if isinstance(data, str):
            p.write_text(data, encoding="utf-8")
        else:
            p.write_bytes(data)
        f[key] = p

    put("nsis", "setup.exe", pe(b"NullsoftInst"))
    put("inno", "ProjectAlphaSetup.exe", pe(b"Inno Setup Setup Data"))
    put("portable", "ProjectAlpha-portable.exe", pe())
    put("msi", "ProjectAlpha.msi", ole())
    put("bat", "install.bat", "@echo off\r\necho Installing ProjectAlpha\r\n")
    put("ps1", "setup.ps1", "Write-Host 'Installing ProjectAlpha'\n")
    put("dmg", "ProjectAlpha.dmg", dmg())
    put("pkg", "ProjectAlpha.pkg", b"xar!" + b"\x00" * 600)
    put("appimage", "ProjectAlpha.AppImage", appimage())
    os.chmod(f["appimage"], 0o644)
    put("deb", "projectalpha_1.0_amd64.deb", b"!<arch>\ndebian-binary   " + b"\x00" * 300)
    put("rpm", "projectalpha-1.0.x86_64.rpm", b"\xed\xab\xee\xdb" + b"\x00" * 300)
    put("flatpakref", "projectalpha.flatpakref", "[Flatpak Ref]\nName=org.example.ProjectAlpha\nUrl=https://example.com/repo\n")
    with zipfile.ZipFile(dl / "projectalpha.apk", "w") as z:
        z.writestr("AndroidManifest.xml", b"\x03\x00\x08\x00")
        z.writestr("classes.dex", b"dex\n035\x00")
    f["apk"] = dl / "projectalpha.apk"
    with zipfile.ZipFile(dl / "projectalpha.jar", "w") as z:
        z.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\nMain-Class: Main\n")
    f["jar"] = dl / "projectalpha.jar"
    with zipfile.ZipFile(dl / "bundle.zip", "w") as z:
        z.writestr("setup.exe", pe(b"NullsoftInst"))
        z.writestr("readme.txt", "ProjectAlpha")
    f["zip"] = dl / "bundle.zip"
    put("bin", "download.bin", pe())
    put("exe_noext", "ProjectAlphaInstaller", pe())
    put("exe_as_zip", "setup.zip", pe())
    put("exe_as_png", "holiday.png", pe())
    put("spaces", "My Setup (2).exe", pe(b"Inno Setup Setup Data"))
    put("unicode", "Установка-é ProjectAlpha.exe", pe())
    put("notes", "notes.txt", "hello from ProjectAlpha\n")
    return f


def make_7z_rar(dl: Path) -> None:
    src = dl / "_src"
    src.mkdir(exist_ok=True)
    (src / "setup.exe").write_bytes(pe(b"NullsoftInst"))
    (src / "readme.txt").write_text("ProjectAlpha", encoding="utf-8")
    if shutil.which("7z"):
        subprocess.run(["7z", "a", "-bso0", "-bsp0", str(dl / "bundle.7z"), str(src / "setup.exe"), str(src / "readme.txt")],
                       capture_output=True, check=False)
    # Minimal RAR signature container (listing is best-effort; route must still be helpful).
    (dl / "bundle.rar").write_bytes(b"Rar!\x1a\x07\x00" + b"\x00" * 200)
    shutil.rmtree(src, ignore_errors=True)


SIM_BASE = {
    "installed": ["libreoffice", "google-chrome"],
    "available": ["mousepad", "evince", "vlc", "gimp", "wine", "putty", "file-roller", "p7zip-full"],
    "flatpak": True,
    "flatpaks_installed": [],
    "display": True,
    "wine": False,
    "bwrap": True,
    "fail": [],
}


def fresh(sim: dict[str, Any] | None = None, fixtures: bool = True) -> tuple[Path, Path, dict[str, Path]]:
    home = Path(tempfile.mkdtemp(prefix="u123-home-"))
    dl = home / "Downloads"
    dl.mkdir()
    for d in ("Documents", "Desktop"):
        (home / d).mkdir()
    os.environ["HOME"] = str(home)
    base = Path(tempfile.mkdtemp(prefix="u123-sios-"))
    os.environ["SIOS_HOME"] = str(base)
    (base / "opener").mkdir(parents=True, exist_ok=True)
    state = dict(SIM_BASE)
    if sim:
        state.update(sim)
    (base / "opener" / "sim.json").write_text(json.dumps(state), encoding="utf-8")
    os.chdir(dl)
    try:
        from sios.core import conversation_context as cc

        cc.clear_conversation_context(base)
    except Exception:
        pass
    fx = make_fixtures(dl) if fixtures else {}
    return dl, base, fx


def chat(text: str, style: str = "text") -> dict[str, Any]:
    from sios.ui.native_chat import handle_native_chat

    return handle_native_chat(text, input_style=style)


def direct(path: Path, yes: bool = True) -> Any:
    from sios.opener.resolve import open_anything

    return open_anything(str(path), assume_yes=yes)


def dbl(path: Path) -> Any:
    from sios.opener.handlers import double_click_open

    return double_click_open(str(path), confirm=lambda _q: True)


def reply_of(r: Any) -> str:
    if isinstance(r, dict):
        return str(r.get("reply") or "")
    return str(getattr(r, "reply", "") or "")


def no_raw_error(rep: str) -> bool:
    return bool(rep.strip()) and not RAW_ERROR_RE.search(rep)


def helpful(rep: str) -> bool:
    return no_raw_error(rep) and bool(NEXT_STEP_RE.search(rep))


def has(rep: str, *words: str) -> bool:
    low = rep.lower()
    return any(w.lower() in low for w in words)


# ---------------------------------------------------------------- cases
def main() -> int:
    results: dict[str, dict[str, Any]] = {}

    def case(name: str, category: str, fn: Any) -> None:
        t0 = time.perf_counter()
        try:
            ok, detail = fn()
        except Exception as exc:  # noqa: BLE001
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        ms = (time.perf_counter() - t0) * 1000.0
        if ms > LATENCY_LIMIT_MS:
            ok = False
            detail = f"too slow ({ms:.0f} ms); {detail}"
        results[name] = {"category": category, "ok": bool(ok), "ms": round(ms, 1), "detail": detail}

    # ---- Windows programs
    def c_nsis() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = chat("open setup.exe")
        rep = reply_of(r)
        ok = has(rep, "wine", "windows compatibility") and has(rep, "sandbox", "protected") and no_raw_error(rep)
        return ok, rep

    def c_inno_dbl() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = dbl(fx["inno"])
        rep = reply_of(r)
        return bool(r.ok) and has(rep, "wine") and no_raw_error(rep), rep

    def c_portable() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = direct(fx["portable"])
        rep = reply_of(r)
        return r.ok and r.strategy == "wine" and has(rep, "sandbox", "protected") and no_raw_error(rep), rep

    def c_msi() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = chat("run ProjectAlpha.msi")
        rep = reply_of(r)
        d = dbl(fx["msi"])
        ok = has(rep, "wine", "windows compatibility") and no_raw_error(rep) and bool(d.ok) and no_raw_error(reply_of(d))
        return ok, [rep, reply_of(d)]

    def c_exe_undo_journal() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = direct(fx["portable"])
        from sios import journal

        entries = journal.read_entries()
        journaled = any("wine" in json.dumps(e).lower() or "prefix" in json.dumps(e).lower() for e in entries)
        prefixes = list((base / "opener" / "wine").glob("*")) if (base / "opener" / "wine").exists() else []
        return r.ok and (journaled or bool(prefixes)) and has(reply_of(r), "undo"), {"journaled": journaled, "prefixes": len(prefixes), "reply": reply_of(r)}

    def c_exe_declined_not_run() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = direct(fx["portable"], yes=False)
        prefixes = list((base / "opener" / "wine").glob("*")) if (base / "opener" / "wine").exists() else []
        return (not r.ok) and not prefixes and no_raw_error(reply_of(r)), {"reply": reply_of(r), "prefixes": len(prefixes)}

    # ---- Windows scripts
    def c_bat() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = chat("open install.bat")
        rep = reply_of(r)
        return helpful(rep) and has(rep, "windows script", "batch", ".bat", "wine"), rep

    def c_ps1() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = dbl(fx["ps1"])
        rep = reply_of(r)
        return helpful(rep) and has(rep, "windows script", "powershell", ".ps1", "wine"), rep

    # ---- Mac
    def c_dmg() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = chat("open ProjectAlpha.dmg")
        rep = reply_of(r)
        return helpful(rep) and has(rep, "mac"), rep

    def c_pkg() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = dbl(fx["pkg"])
        rep = reply_of(r)
        return helpful(rep) and has(rep, "mac") and has(rep, "pkg", "package", "installer"), rep

    # ---- Linux packages / portables
    def c_appimage_noexec() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        mode_before = stat.S_IMODE(fx["appimage"].stat().st_mode)
        r = chat("open ProjectAlpha.AppImage")
        rep = reply_of(r)
        ok = has(rep, "opened", "running", "started", "launched") and not has(rep, "couldn't", "could not") and no_raw_error(rep)
        return ok, {"mode_before": oct(mode_before), "reply": rep}

    def c_appimage_dbl() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = dbl(fx["appimage"])
        rep = reply_of(r)
        return bool(r.ok) and no_raw_error(rep), rep

    def c_deb() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = chat("install projectalpha_1.0_amd64.deb")
        rep = reply_of(r)
        return has(rep, "install", "unpack") and not has(rep, "couldn't", "could not") and no_raw_error(rep), rep

    def c_rpm() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = direct(fx["rpm"])
        rep = reply_of(r)
        return helpful(rep) or (r.ok and no_raw_error(rep)), rep

    def c_flatpakref() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = direct(fx["flatpakref"])
        rep = reply_of(r)
        return (r.ok and has(rep, "flatpak") and no_raw_error(rep)) or (helpful(rep) and has(rep, "flatpak")), rep

    def c_apk() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = chat("open projectalpha.apk")
        rep = reply_of(r)
        return helpful(rep) and has(rep, "android"), rep

    def c_jar() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = chat("open projectalpha.jar")
        rep = reply_of(r)
        return helpful(rep) and has(rep, "java"), rep

    # ---- Archives containing an exe
    def c_zip_peek() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = chat("open bundle.zip")
        rep = reply_of(r)
        return has(rep, "setup.exe") and has(rep, "run", "open") and no_raw_error(rep), rep

    def c_7z_peek() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        make_7z_rar(dl)
        if not (dl / "bundle.7z").exists():
            return False, "7z fixture not created"
        r = chat("open bundle.7z")
        rep = reply_of(r)
        return has(rep, "setup.exe") and has(rep, "run", "open") and no_raw_error(rep), rep

    def c_rar_helpful() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        make_7z_rar(dl)
        r = chat("open bundle.rar")
        rep = reply_of(r)
        return helpful(rep), rep

    def c_zip_then_yes_runs_inner() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r1 = chat("open bundle.zip")
        r2 = chat("yes")
        rep2 = reply_of(r2)
        return has(reply_of(r1), "setup.exe") and has(rep2, "wine", "windows compatibility") and has(rep2, "setup.exe"), [reply_of(r1), rep2]

    # ---- Mislabeled / magic
    def c_bin_is_exe() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = direct(fx["bin"])
        rep = reply_of(r)
        return r.ok and r.strategy == "wine" and has(rep, "windows") and no_raw_error(rep), rep

    def c_exe_no_extension() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = direct(fx["exe_noext"])
        rep = reply_of(r)
        return r.ok and r.strategy == "wine" and no_raw_error(rep), rep

    def c_exe_named_zip() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = direct(fx["exe_as_zip"])
        rep = reply_of(r)
        return r.strategy == "wine" and has(rep, "windows") and no_raw_error(rep), rep

    def c_exe_disguised_png_refused() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = chat("open holiday.png")
        rep = reply_of(r)
        prefixes = list((base / "opener" / "wine").glob("*")) if (base / "opener" / "wine").exists() else []
        return has(rep, "refus", "won't", "blocked", "disguised") and not prefixes and helpful(rep), rep

    # ---- Names
    def c_spaces_chat() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = chat('open "My Setup (2).exe"')
        rep = reply_of(r)
        return has(rep, "wine", "windows compatibility") and has(rep, "My Setup (2).exe") and no_raw_error(rep), rep

    def c_unicode() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r = chat("open Установка-é ProjectAlpha.exe")
        rep = reply_of(r)
        return has(rep, "wine", "windows compatibility") and no_raw_error(rep), rep

    # ---- Wine missing / offline / low disk
    def c_wine_missing_installs_when_allowed() -> tuple[bool, Any]:
        dl, base, fx = fresh({"wine": False})
        r = chat("open setup.exe")
        rep = reply_of(r)
        state = json.loads((base / "opener" / "sim.json").read_text(encoding="utf-8"))
        installed = "wine" in state.get("installed", [])
        return installed and has(rep, "wine") and no_raw_error(rep), {"installed": installed, "reply": rep}

    def c_wine_missing_permission_off_asks() -> tuple[bool, Any]:
        dl, base, fx = fresh({"wine": False})
        from sios.security.priv_helper import set_app_install_permission

        set_app_install_permission(False, base)
        r = chat("open setup.exe")
        rep = reply_of(r)
        state = json.loads((base / "opener" / "sim.json").read_text(encoding="utf-8"))
        installed = "wine" in state.get("installed", [])
        asks = "?" in rep and has(rep, "yes")
        return (not installed) and asks and has(rep, "wine") and no_raw_error(rep), {"installed": installed, "reply": rep}

    def c_wine_unavailable_clear() -> tuple[bool, Any]:
        dl, base, fx = fresh({"wine": False, "available": ["gimp"], "installed": ["libreoffice"]})
        r = direct(fx["portable"])
        rep = reply_of(r)
        return (not r.ok) and helpful(rep) and has(rep, "wine"), rep

    def c_offline_wine_missing() -> tuple[bool, Any]:
        dl, base, fx = fresh({"wine": False})
        os.environ["SIOS_OFFLINE"] = "1"
        try:
            r = chat("open setup.exe")
        finally:
            os.environ.pop("SIOS_OFFLINE", None)
        rep = reply_of(r)
        state = json.loads((base / "opener" / "sim.json").read_text(encoding="utf-8"))
        installed = "wine" in state.get("installed", [])
        return (not installed) and has(rep, "offline", "internet", "network", "connection") and helpful(rep), {"installed": installed, "reply": rep}

    def c_low_disk_prefix() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        import sios.opener.resolve as resolve_mod

        real = shutil.disk_usage

        class DU:
            total = 50 * 1024 ** 3
            used = total - 20 * 1024 ** 2
            free = 20 * 1024 ** 2

        def fake_usage(_p: Any) -> Any:
            return DU()

        shutil.disk_usage = fake_usage  # type: ignore[assignment]
        try:
            r = direct(fx["portable"])
        finally:
            shutil.disk_usage = real  # type: ignore[assignment]
        rep = reply_of(r)
        prefixes = list((base / "opener" / "wine").glob("*")) if (base / "opener" / "wine").exists() else []
        _ = resolve_mod
        return (not r.ok) and not prefixes and has(rep, "space", "disk") and helpful(rep), {"reply": rep, "prefixes": len(prefixes)}

    def c_low_disk_extract() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        real = shutil.disk_usage

        class DU:
            total = 50 * 1024 ** 3
            used = total - 1024
            free = 1024

        shutil.disk_usage = lambda _p: DU()  # type: ignore[assignment]
        try:
            r = direct(fx["zip"])
        finally:
            shutil.disk_usage = real  # type: ignore[assignment]
        rep = reply_of(r)
        extracted = (dl / "bundle").exists()
        return (not extracted) and has(rep, "space", "disk") and helpful(rep), {"reply": rep, "extracted": extracted}

    # ---- Voice phrasing and references
    def c_voice_installer_downloaded() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        old = time.time() - 86400 * 3
        for p in dl.iterdir():
            if p.name != "setup.exe":
                os.utime(p, (old, old))
        r = chat("open the installer I just downloaded", "voice")
        rep = reply_of(r)
        return has(rep, "setup.exe") and has(rep, "wine", "windows compatibility") and no_raw_error(rep), rep

    def c_voice_installer_ambiguous() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        now = time.time()
        for p in dl.iterdir():
            os.utime(p, (now - 86400 * 3, now - 86400 * 3))
        os.utime(fx["nsis"], (now - 30, now - 30))
        os.utime(fx["msi"], (now - 10, now - 10))
        r = chat("open the installer I just downloaded", "voice")
        rep = reply_of(r)
        return has(rep, "setup.exe") and has(rep, "ProjectAlpha.msi") and "?" in rep and no_raw_error(rep), rep

    def c_ref_open_it() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r1 = chat("find portable")
        r2 = chat("open it")
        rep = reply_of(r2)
        return has(rep, "ProjectAlpha-portable.exe") and has(rep, "wine", "windows compatibility"), [reply_of(r1), rep]

    def c_ref_other_one() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r1 = chat("find setup")
        r2 = chat("open it")
        r3 = chat("run the other one")
        rep3 = reply_of(r3)
        names = ["My Setup (2).exe", "setup.ps1", "setup.exe"]
        mentioned = [n for n in names if n.lower() in rep3.lower()]
        ok = bool(mentioned) and no_raw_error(rep3) and not has(rep3, "i will not do that", "couldn't find other one")
        return ok, [reply_of(r1), reply_of(r2), rep3]

    def c_ref_after_open() -> tuple[bool, Any]:
        dl, base, fx = fresh()
        r1 = chat("open setup.exe", "voice")
        r2 = chat("open it", "voice")
        rep = reply_of(r2)
        return has(rep, "setup.exe") and has(rep, "wine", "windows compatibility"), [reply_of(r1), rep]

    cases = [
        ("nsis_installer_chat", "windows", c_nsis),
        ("inno_installer_double_click", "windows", c_inno_dbl),
        ("portable_exe_direct", "windows", c_portable),
        ("msi_chat_and_double_click", "windows", c_msi),
        ("exe_undo_journaled", "safety", c_exe_undo_journal),
        ("exe_declined_not_run", "safety", c_exe_declined_not_run),
        ("bat_script_chat", "scripts", c_bat),
        ("ps1_script_double_click", "scripts", c_ps1),
        ("dmg_chat", "mac", c_dmg),
        ("pkg_double_click", "mac", c_pkg),
        ("appimage_missing_exec_bit_chat", "linux", c_appimage_noexec),
        ("appimage_double_click", "linux", c_appimage_dbl),
        ("deb_chat", "linux", c_deb),
        ("rpm_direct", "linux", c_rpm),
        ("flatpakref_direct", "linux", c_flatpakref),
        ("apk_chat", "mobile_java", c_apk),
        ("jar_chat", "mobile_java", c_jar),
        ("zip_contains_exe_peek", "archives", c_zip_peek),
        ("sevenzip_contains_exe_peek", "archives", c_7z_peek),
        ("rar_helpful", "archives", c_rar_helpful),
        ("zip_yes_runs_inner_exe", "archives", c_zip_then_yes_runs_inner),
        ("bin_magic_is_exe", "magic", c_bin_is_exe),
        ("exe_without_extension", "magic", c_exe_no_extension),
        ("exe_named_zip", "magic", c_exe_named_zip),
        ("exe_disguised_as_png_refused", "magic", c_exe_disguised_png_refused),
        ("spaces_parentheses_name_chat", "names", c_spaces_chat),
        ("unicode_name_chat", "names", c_unicode),
        ("wine_missing_installs_when_allowed", "environment", c_wine_missing_installs_when_allowed),
        ("wine_missing_permission_off_asks", "environment", c_wine_missing_permission_off_asks),
        ("wine_unavailable_clear_next_step", "environment", c_wine_unavailable_clear),
        ("offline_wine_missing", "environment", c_offline_wine_missing),
        ("low_disk_wine_prefix", "environment", c_low_disk_prefix),
        ("low_disk_extract", "environment", c_low_disk_extract),
        ("voice_installer_just_downloaded", "voice_refs", c_voice_installer_downloaded),
        ("voice_installer_two_recent_asks", "voice_refs", c_voice_installer_ambiguous),
        ("reference_open_it_after_find", "voice_refs", c_ref_open_it),
        ("reference_run_the_other_one", "voice_refs", c_ref_other_one),
        ("reference_open_it_after_open", "voice_refs", c_ref_after_open),
    ]
    for name, cat, fn in cases:
        case(name, cat, fn)

    cats: dict[str, list[int]] = {}
    for res in results.values():
        c = cats.setdefault(res["category"], [0, 0])
        c[1] += 1
        if res["ok"]:
            c[0] += 1
    passed = sum(1 for r in results.values() if r["ok"])
    summary = {
        "passed": passed,
        "total": len(results),
        "by_category": {k: f"{v[0]}/{v[1]}" for k, v in sorted(cats.items())},
        "cases": results,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
