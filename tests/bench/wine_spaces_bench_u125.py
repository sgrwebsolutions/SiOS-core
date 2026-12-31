"""Frozen benchmark for Upgrade 125 (ADR 0198): Lightweight Wine spaces.

Frozen BEFORE any src/ changes. Uses fakes / synthetic PE headers / temporary
directories for fast, deterministic unit scoring. Real Wine host and QEMU VM
measurements are recorded separately.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import struct
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))


def _make_pe(path: Path, *, is_64: bool) -> Path:
    """Write a minimal syntactically valid PE32 or PE32+ header."""
    pe_off = 0x80
    buf = bytearray(pe_off + 0x100)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, pe_off)
    buf[pe_off : pe_off + 4] = b"PE\x00\x00"
    machine = 0x8664 if is_64 else 0x014C
    opt_magic = 0x020B if is_64 else 0x010B
    struct.pack_into("<H", buf, pe_off + 4, machine)
    struct.pack_into("<H", buf, pe_off + 24, opt_magic)
    path.write_bytes(bytes(buf))
    return path


def _populate_fake_base(base_prefix: Path) -> None:
    """Create a realistic miniature Wine prefix structure for CoW tests."""
    (base_prefix / "drive_c" / "windows" / "system32").mkdir(parents=True, exist_ok=True)
    (base_prefix / "drive_c" / "windows" / "fonts").mkdir(parents=True, exist_ok=True)
    (base_prefix / "drive_c" / "users" / "alex").mkdir(parents=True, exist_ok=True)
    (base_prefix / "dosdevices").mkdir(parents=True, exist_ok=True)
    # Immutable system files (large-ish dummy payloads)
    (base_prefix / "drive_c" / "windows" / "system32" / "kernel32.dll").write_bytes(b"K32" * 4096)
    (base_prefix / "drive_c" / "windows" / "system32" / "ntdll.dll").write_bytes(b"NTD" * 4096)
    (base_prefix / "drive_c" / "windows" / "fonts" / "arial.ttf").write_bytes(b"FNT" * 2048)
    # Mutable registry & user files
    (base_prefix / "system.reg").write_text("WINE REGISTRY Version 2\n[Base]\n", encoding="utf-8")
    (base_prefix / "user.reg").write_text("WINE REGISTRY Version 2\n[User]\n", encoding="utf-8")
    (base_prefix / "userdef.reg").write_text("WINE REGISTRY Version 2\n[Default]\n", encoding="utf-8")
    (base_prefix / "drive_c" / "users" / "alex" / "prefs.ini").write_text("theme=light\n", encoding="utf-8")


def _case_overlay_selected(td: Path) -> tuple[bool, str]:
    from sios.opener import wine_spaces as ws

    base_dir = td / "opener" / "wine" / "_bases" / "win64-wine-10.0"
    _populate_fake_base(base_dir / "prefix")
    (base_dir / "meta.json").write_text(json.dumps({"arch": "win64", "wine_version": "wine-10.0", "ready": True}))
    managed = td / "opener" / "wine" / "app_ovl"
    probes = ws.CoWProbes(overlay_ok=lambda *_a: True, reflink_ok=lambda *_a: False, hardlink_ok=lambda *_a: False)
    info = ws.prepare_app_space(managed, base_dir, arch="win64", probes=probes)
    ok = (
        info.mode == "overlay"
        and (managed / "upper").is_dir()
        and (managed / "work").is_dir()
        and (managed / "prefix").is_dir()
        and (managed / "space.json").is_file()
        and info.unique_bytes() < 8192
    )
    return ok, f"mode={info.mode} unique={info.unique_bytes()}"


def _case_reflink_fallback(td: Path) -> tuple[bool, str]:
    from sios.opener import wine_spaces as ws

    base_dir = td / "opener" / "wine" / "_bases" / "win64-wine-10.0"
    _populate_fake_base(base_dir / "prefix")
    (base_dir / "meta.json").write_text(json.dumps({"arch": "win64", "wine_version": "wine-10.0", "ready": True}))
    managed = td / "opener" / "wine" / "app_ref"

    def fake_reflink_copy(src: Path, dst: Path) -> bool:
        shutil.copytree(src, dst, dirs_exist_ok=True)
        return True

    probes = ws.CoWProbes(
        overlay_ok=lambda *_a: False,
        reflink_ok=lambda *_a: True,
        reflink_copy=fake_reflink_copy,
        hardlink_ok=lambda *_a: True,
    )
    info = ws.prepare_app_space(managed, base_dir, arch="win64", probes=probes)
    ok = info.mode == "reflink" and (managed / "prefix" / "system.reg").is_file()
    return ok, f"mode={info.mode}"


def _case_hardlink_fallback(td: Path) -> tuple[bool, str]:
    from sios.opener import wine_spaces as ws

    base_dir = td / "opener" / "wine" / "_bases" / "win64-wine-10.0"
    _populate_fake_base(base_dir / "prefix")
    (base_dir / "meta.json").write_text(json.dumps({"arch": "win64", "wine_version": "wine-10.0", "ready": True}))
    managed = td / "opener" / "wine" / "app_hl"
    probes = ws.CoWProbes(overlay_ok=lambda *_a: False, reflink_ok=lambda *_a: False, hardlink_ok=lambda *_a: True)
    info = ws.prepare_app_space(managed, base_dir, arch="win64", probes=probes)
    base_dll = base_dir / "prefix" / "drive_c" / "windows" / "system32" / "kernel32.dll"
    app_dll = managed / "prefix" / "drive_c" / "windows" / "system32" / "kernel32.dll"
    base_reg = base_dir / "prefix" / "system.reg"
    app_reg = managed / "prefix" / "system.reg"
    dll_linked = os.stat(base_dll).st_ino == os.stat(app_dll).st_ino
    reg_copied = os.stat(base_reg).st_ino != os.stat(app_reg).st_ino
    dll_ro = (stat.S_IMODE(os.stat(app_dll).st_mode) & 0o222) == 0
    ok = info.mode == "hardlink" and dll_linked and reg_copied and dll_ro
    return ok, f"mode={info.mode} dll_linked={dll_linked} reg_copied={reg_copied} dll_ro={dll_ro}"


def _case_copy_fallback(td: Path) -> tuple[bool, str]:
    from sios.opener import wine_spaces as ws

    base_dir = td / "opener" / "wine" / "_bases" / "win64-wine-10.0"
    _populate_fake_base(base_dir / "prefix")
    (base_dir / "meta.json").write_text(json.dumps({"arch": "win64", "wine_version": "wine-10.0", "ready": True}))
    managed = td / "opener" / "wine" / "app_cp"
    probes = ws.CoWProbes(overlay_ok=lambda *_a: False, reflink_ok=lambda *_a: False, hardlink_ok=lambda *_a: False)
    info = ws.prepare_app_space(managed, base_dir, arch="win64", probes=probes)
    base_dll = base_dir / "prefix" / "drive_c" / "windows" / "system32" / "kernel32.dll"
    app_dll = managed / "prefix" / "drive_c" / "windows" / "system32" / "kernel32.dll"
    ok = info.mode == "copy" and app_dll.is_file() and os.stat(base_dll).st_ino != os.stat(app_dll).st_ino
    return ok, f"mode={info.mode}"


def _case_per_app_isolation(td: Path) -> tuple[bool, str]:
    from sios.opener import wine_spaces as ws

    base_dir = td / "opener" / "wine" / "_bases" / "win64-wine-10.0"
    _populate_fake_base(base_dir / "prefix")
    (base_dir / "meta.json").write_text(json.dumps({"arch": "win64", "wine_version": "wine-10.0", "ready": True}))
    probes = ws.CoWProbes(overlay_ok=lambda *_a: False, reflink_ok=lambda *_a: False, hardlink_ok=lambda *_a: True)
    app_a = td / "opener" / "wine" / "alpha"
    app_b = td / "opener" / "wine" / "beta"
    ws.prepare_app_space(app_a, base_dir, arch="win64", probes=probes)
    ws.prepare_app_space(app_b, base_dir, arch="win64", probes=probes)
    (app_a / "prefix" / "user.reg").write_text("ALPHA_MODIFIED\n", encoding="utf-8")
    (app_a / "prefix" / "drive_c" / "alpha_only.txt").write_text("secret", encoding="utf-8")
    base_untouched = "ALPHA_MODIFIED" not in (base_dir / "prefix" / "user.reg").read_text(encoding="utf-8")
    b_untouched = "ALPHA_MODIFIED" not in (app_b / "prefix" / "user.reg").read_text(encoding="utf-8")
    no_leak = not (app_b / "prefix" / "drive_c" / "alpha_only.txt").exists()
    ok = base_untouched and b_untouched and no_leak
    return ok, f"base_ok={base_untouched} b_ok={b_untouched} no_leak={no_leak}"


def _case_undo_preserves_base_and_peers(td: Path) -> tuple[bool, str]:
    from sios import journal
    from sios.opener import wine_spaces as ws

    old = os.environ.get("SIOS_HOME")
    os.environ["SIOS_HOME"] = str(td)
    try:
        base_dir = td / "opener" / "wine" / "_bases" / "win64-wine-10.0"
        _populate_fake_base(base_dir / "prefix")
        (base_dir / "meta.json").write_text(json.dumps({"arch": "win64", "wine_version": "wine-10.0", "ready": True}))
        probes = ws.CoWProbes(overlay_ok=lambda *_a: True, reflink_ok=lambda *_a: False, hardlink_ok=lambda *_a: False)
        app_a = td / "opener" / "wine" / "app_a"
        app_b = td / "opener" / "wine" / "app_b"
        ws.prepare_app_space(app_a, base_dir, arch="win64", probes=probes)
        ws.prepare_app_space(app_b, base_dir, arch="win64", probes=probes)
        journal.record(
            "wine_prefix",
            "Created a Windows compatibility space for app_a",
            {"type": "opener_folder", "path": str(app_a), "message": "Removed the Windows compatibility space."},
        )
        journal.undo_last()
        ok = (not app_a.exists()) and app_b.is_dir() and (base_dir / "prefix" / "system.reg").is_file()
        return ok, f"a_gone={not app_a.exists()} b_kept={app_b.is_dir()} base_kept={(base_dir / 'prefix').is_dir()}"
    finally:
        if old is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = old


def _case_legacy_full_prefix_preserved(td: Path) -> tuple[bool, str]:
    from sios.opener import wine_spaces as ws

    base_dir = td / "opener" / "wine" / "_bases" / "win64-wine-10.0"
    _populate_fake_base(base_dir / "prefix")
    (base_dir / "meta.json").write_text(json.dumps({"arch": "win64", "wine_version": "wine-10.0", "ready": True}))
    legacy = td / "opener" / "wine" / "old_app"
    (legacy / "prefix").mkdir(parents=True)
    (legacy / "prefix" / "legacy_data.txt").write_text("keep-me", encoding="utf-8")
    info = ws.prepare_app_space(legacy, base_dir, arch="win64")
    ok = info.mode == "legacy" and (legacy / "prefix" / "legacy_data.txt").read_text(encoding="utf-8") == "keep-me"
    return ok, f"mode={info.mode}"


def _case_separate_base_per_arch_and_version(td: Path) -> tuple[bool, str]:
    from sios.opener import wine_spaces as ws

    b64_10 = ws.base_prefix_dir(td, arch="win64", wine_version="wine-10.0 (Debian)")
    b32_10 = ws.base_prefix_dir(td, arch="win32", wine_version="wine-10.0 (Debian)")
    b64_9 = ws.base_prefix_dir(td, arch="win64", wine_version="wine-9.0")
    ok = len({b64_10, b32_10, b64_9}) == 3 and "win32" in b32_10.name and "win64" in b64_10.name
    return ok, f"b64_10={b64_10.name} b32_10={b32_10.name} b64_9={b64_9.name}"


def _case_prewarm_allowed_idle_ac(td: Path) -> tuple[bool, str]:
    from sios.comfort.sensors import Reading
    from sios.opener import wine_spaces as ws

    r = Reading(cores=4, mem_total_mb=8192, mem_available_mb=5000, user_active=False, idle_seconds=180.0, on_battery=False)
    ok, why = ws.should_prewarm_wine_base(
        td, arch="win64", wine_version="wine-10.0", reading=r, mode="balanced", wine_available=True
    )
    return ok, why


def _case_prewarm_blocked_weak_active(td: Path) -> tuple[bool, str]:
    from sios.comfort.sensors import Reading
    from sios.opener import wine_spaces as ws

    r = Reading(cores=2, mem_total_mb=2048, mem_available_mb=1200, user_active=True, idle_seconds=2.0, on_battery=False)
    ok, why = ws.should_prewarm_wine_base(
        td, arch="win64", wine_version="wine-10.0", reading=r, mode="turbo", wine_available=True
    )
    return (not ok), why


def _case_prewarm_blocked_battery_low(td: Path) -> tuple[bool, str]:
    from sios.comfort.sensors import Reading
    from sios.opener import wine_spaces as ws

    r = Reading(
        cores=8, mem_total_mb=16384, mem_available_mb=10000,
        user_active=False, idle_seconds=300.0, on_battery=True, battery_percent=14.0,
    )
    ok, why = ws.should_prewarm_wine_base(
        td, arch="win64", wine_version="wine-10.0", reading=r, mode="balanced", wine_available=True
    )
    return (not ok) and ("battery" in why.lower()), why


def _case_prewarm_blocked_user_active(td: Path) -> tuple[bool, str]:
    from sios.comfort.sensors import Reading
    from sios.opener import wine_spaces as ws

    r = Reading(cores=8, mem_total_mb=16384, mem_available_mb=12000, user_active=True, idle_seconds=5.0, on_battery=False)
    ok, why = ws.should_prewarm_wine_base(
        td, arch="win64", wine_version="wine-10.0", reading=r, mode="balanced", wine_available=True
    )
    return (not ok), why


def _case_prewarm_skipped_when_ready(td: Path) -> tuple[bool, str]:
    from sios.comfort.sensors import Reading
    from sios.opener import wine_spaces as ws

    bdir = ws.base_prefix_dir(td, arch="win64", wine_version="wine-10.0")
    (bdir / "prefix").mkdir(parents=True, exist_ok=True)
    (bdir / "meta.json").write_text(json.dumps({"arch": "win64", "wine_version": "wine-10.0", "ready": True}))
    r = Reading(cores=8, mem_total_mb=16384, mem_available_mb=12000, user_active=False, idle_seconds=300.0, on_battery=False)
    ok, why = ws.should_prewarm_wine_base(
        td, arch="win64", wine_version="wine-10.0", reading=r, mode="balanced", wine_available=True
    )
    return (not ok) and ("ready" in why.lower() or "already" in why.lower()), why


def _case_prewarm_nice_ionice_cmd(td: Path) -> tuple[bool, str]:
    from sios.opener import wine_spaces as ws

    cmd = ws.build_low_priority_cmd(
        ["wine", "wineboot", "-i"],
        which_fn=lambda c: f"/usr/bin/{c}" if c in {"nice", "ionice"} else None,
    )
    ok = "/usr/bin/ionice" in cmd and "-c" in cmd and "3" in cmd and "/usr/bin/nice" in cmd and "-n" in cmd and "19" in cmd
    return ok, f"cmd={cmd}"


def _case_pe_arch_detection(td: Path) -> tuple[bool, str]:
    from sios.opener import wine_spaces as ws

    pe32 = _make_pe(td / "app32.exe", is_64=False)
    pe64 = _make_pe(td / "app64.exe", is_64=True)
    i32 = ws.detect_pe_arch(pe32)
    i64 = ws.detect_pe_arch(pe64)
    ok = (
        i32["pe_format"] == "PE32"
        and i32["wine_arch"] == "win32"
        and i64["pe_format"] == "PE32+"
        and i64["wine_arch"] == "win64"
    )
    return ok, f"32={i32} 64={i64}"


def _case_win32_installs_via_approved_path(td: Path) -> tuple[bool, str]:
    from sios.opener.resolve import Opener
    from sios.opener.system import SimulatedSystem

    old = {k: os.environ.get(k) for k in ("SIOS_HOME", "SIOS_SIMULATE", "SIOS_OFFLINE")}
    os.environ["SIOS_HOME"] = str(td)
    os.environ["SIOS_SIMULATE"] = "1"
    os.environ["SIOS_OFFLINE"] = "0"
    try:
        sys_sim = SimulatedSystem()
        st = sys_sim._state()
        st["wine"] = True
        st["installed"] = list(set(st.get("installed", [])) | {"wine"})
        st["available"] = list(set(st.get("available", [])) | {"wine32"})
        st["wine32"] = False
        sys_sim._save(st)
        exe32 = _make_pe(td / "legacy32.exe", is_64=False)
        asks: list[str] = []

        def confirm(q: str) -> bool:
            asks.append(q)
            return True

        res = Opener(system=sys_sim, confirm=confirm).open(str(exe32))
        asked_32 = any("32-bit" in a or "wine32" in a.lower() for a in asks)
        installed_32 = "wine32" in (res.details.get("packages") or [])
        ok = res.ok and asked_32 and installed_32 and res.strategy == "wine"
        return ok, f"ok={res.ok} asked_32={asked_32} pkgs={res.details.get('packages')} reply={res.reply}"
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _case_win32_declined(td: Path) -> tuple[bool, str]:
    from sios.opener.resolve import Opener
    from sios.opener.system import SimulatedSystem

    old = {k: os.environ.get(k) for k in ("SIOS_HOME", "SIOS_SIMULATE", "SIOS_OFFLINE")}
    os.environ["SIOS_HOME"] = str(td)
    os.environ["SIOS_SIMULATE"] = "1"
    os.environ["SIOS_OFFLINE"] = "0"
    try:
        sys_sim = SimulatedSystem()
        st = sys_sim._state()
        st["wine"] = True
        st["wine32"] = False
        st["available"] = list(set(st.get("available", [])) | {"wine32"})
        sys_sim._save(st)
        exe32 = _make_pe(td / "legacy32_dec.exe", is_64=False)
        res = Opener(system=sys_sim, confirm=lambda _q: False).open(str(exe32))
        ok = (not res.ok) and ("wine32" not in sys_sim._state().get("installed", []))
        return ok, f"ok={res.ok} reply={res.reply}"
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _case_win32_offline_refusal(td: Path) -> tuple[bool, str]:
    from sios.opener.resolve import Opener
    from sios.opener.system import SimulatedSystem

    old = {k: os.environ.get(k) for k in ("SIOS_HOME", "SIOS_SIMULATE", "SIOS_OFFLINE")}
    os.environ["SIOS_HOME"] = str(td)
    os.environ["SIOS_SIMULATE"] = "1"
    os.environ["SIOS_OFFLINE"] = "1"
    try:
        sys_sim = SimulatedSystem()
        st = sys_sim._state()
        st["wine"] = True
        st["wine32"] = False
        sys_sim._save(st)
        exe32 = _make_pe(td / "legacy32_off.exe", is_64=False)
        res = Opener(system=sys_sim, assume_yes=True).open(str(exe32))
        low = res.reply.lower()
        ok = (not res.ok) and ("offline" in low or "internet" in low) and ("32-bit" in low or "wine32" in low)
        return ok, f"ok={res.ok} reply={res.reply}"
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _case_win32_permission_off_refusal(td: Path) -> tuple[bool, str]:
    from sios.opener.resolve import Opener
    from sios.opener.system import SimulatedSystem
    from sios.security.priv_helper import APP_INSTALL_REVOKED_SENTINEL

    old = {k: os.environ.get(k) for k in ("SIOS_HOME", "SIOS_SIMULATE", "SIOS_OFFLINE")}
    os.environ["SIOS_HOME"] = str(td)
    os.environ["SIOS_SIMULATE"] = "1"
    os.environ["SIOS_OFFLINE"] = "0"
    try:
        (td / APP_INSTALL_REVOKED_SENTINEL).write_text("revoked\n", encoding="utf-8")
        sys_sim = SimulatedSystem()
        st = sys_sim._state()
        st["wine"] = True
        st["wine32"] = False
        sys_sim._save(st)
        exe32 = _make_pe(td / "legacy32_perm.exe", is_64=False)
        res = Opener(system=sys_sim, assume_yes=True).open(str(exe32))
        low = res.reply.lower()
        ok = (not res.ok) and ("control center" in low or "turned off" in low or "automatic" in low) and ("32-bit" in low or "wine32" in low)
        return ok, f"ok={res.ok} reply={res.reply}"
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _case_priv_helper_allowlist_wine32(_td: Path) -> tuple[bool, str]:
    from sios.security.priv_helper import is_allowlisted_app_package

    ok = is_allowlisted_app_package("wine32") and is_allowlisted_app_package("wine32:i386")
    return ok, f"wine32={is_allowlisted_app_package('wine32')} wine32:i386={is_allowlisted_app_package('wine32:i386')}"


def _case_opener_creates_space_metadata(td: Path) -> tuple[bool, str]:
    from sios.opener.resolve import Opener
    from sios.opener.system import SimulatedSystem

    old = {k: os.environ.get(k) for k in ("SIOS_HOME", "SIOS_SIMULATE", "SIOS_OFFLINE")}
    os.environ["SIOS_HOME"] = str(td)
    os.environ["SIOS_SIMULATE"] = "1"
    os.environ["SIOS_OFFLINE"] = "0"
    try:
        sys_sim = SimulatedSystem()
        st = sys_sim._state()
        st["wine"] = True
        sys_sim._save(st)
        exe64 = _make_pe(td / "sample64.exe", is_64=True)
        res = Opener(system=sys_sim, assume_yes=True).open(str(exe64))
        space_json = td / "opener" / "wine" / "sample64" / "space.json"
        ok = res.ok and space_json.is_file() and (td / "opener" / "wine" / "_bases").is_dir()
        return ok, f"ok={res.ok} space_json={space_json.is_file()}"
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


CASES: list[tuple[str, Callable[[Path], tuple[bool, str]]]] = [
    ("overlay_selected_when_bwrap_overlay_supported", _case_overlay_selected),
    ("reflink_selected_when_overlay_unavailable", _case_reflink_fallback),
    ("hardlink_selected_when_overlay_and_reflink_unavailable", _case_hardlink_fallback),
    ("copy_fallback_when_all_cow_unavailable", _case_copy_fallback),
    ("per_app_isolation_hardlink_mode", _case_per_app_isolation),
    ("undo_preserves_base_and_peers", _case_undo_preserves_base_and_peers),
    ("legacy_full_prefix_preserved", _case_legacy_full_prefix_preserved),
    ("separate_base_per_arch_and_version", _case_separate_base_per_arch_and_version),
    ("prewarm_allowed_idle_ac", _case_prewarm_allowed_idle_ac),
    ("prewarm_blocked_weak_active", _case_prewarm_blocked_weak_active),
    ("prewarm_blocked_battery_low", _case_prewarm_blocked_battery_low),
    ("prewarm_blocked_user_active", _case_prewarm_blocked_user_active),
    ("prewarm_skipped_when_ready", _case_prewarm_skipped_when_ready),
    ("prewarm_nice_ionice_cmd", _case_prewarm_nice_ionice_cmd),
    ("pe_arch_detection_32_vs_64", _case_pe_arch_detection),
    ("win32_installs_via_approved_path", _case_win32_installs_via_approved_path),
    ("win32_declined_no_install", _case_win32_declined),
    ("win32_offline_refusal", _case_win32_offline_refusal),
    ("win32_permission_off_refusal", _case_win32_permission_off_refusal),
    ("priv_helper_allowlist_wine32", _case_priv_helper_allowlist_wine32),
    ("opener_creates_space_metadata", _case_opener_creates_space_metadata),
]


def run_bench() -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    passed = 0
    for name, fn in CASES:
        td = Path(tempfile.mkdtemp(prefix="sios_u125_bench_"))
        try:
            ok, detail = fn(td)
        except Exception as exc:  # noqa: BLE001
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        finally:
            shutil.rmtree(td, ignore_errors=True)
        if ok:
            passed += 1
        results.append({"name": name, "ok": bool(ok), "detail": detail})
    return {"passed": passed, "total": len(CASES), "results": results}


if __name__ == "__main__":
    report = run_bench()
    print(f"U125 wine_spaces bench: {report['passed']}/{report['total']}")
    for r in report["results"]:
        mark = "PASS" if r["ok"] else "FAIL"
        print(f"  [{mark}] {r['name']}: {r['detail']}")
    sys.exit(0 if report["passed"] == report["total"] else 1)
