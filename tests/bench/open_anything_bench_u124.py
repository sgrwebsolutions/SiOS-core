"""Frozen Open Anything v2 + Real Offline Detection bench (Upgrade 124, ADR 0197).

Frozen BEFORE implementation. Checks meaning (not awkward punctuation) for the
Wine-missing + installs-off reply, and exercises real offline detection with
injected probes (NM state, default route, Local vs Connected mode, caching,
latency bound <= 300 ms, and explicit flag/setting overrides).

Run:
    SIOS_LLM=mock SIOS_COMFORT=off PYTHONPATH=src:tests \
      python3 tests/bench/open_anything_bench_u124.py [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import struct
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

RAW_ERRORS = (
    "traceback (most recent call last)",
    "errno",
    "filenotfounderror",
    "permissionerror",
    "calledprocesserror",
    "keyerror:",
    "attributeerror:",
)


def _pe_bytes(machine: int = 0x8664, extra: bytes = b"") -> bytes:
    dos = bytearray(0x80)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, 0x80)
    pe = b"PE\x00\x00" + struct.pack("<H", machine) + b"\x00" * 64 + extra
    return bytes(dos) + pe


def _no_raw_error(text: str) -> bool:
    low = (text or "").lower()
    return bool(low.strip()) and not any(tok in low for tok in RAW_ERRORS)


def _has_any(text: str, *words: str) -> bool:
    low = (text or "").lower()
    return any(w.lower() in low for w in words)


def _setup_sandbox(sim_state: dict[str, Any] | None = None) -> tuple[Path, Path, dict[str, Path]]:
    tmp = Path(tempfile.mkdtemp(prefix="sios-u124-bench-"))
    home = tmp / "home"
    dl = home / "Downloads"
    dl.mkdir(parents=True)
    base = tmp / "sios_home"
    (base / "opener").mkdir(parents=True)

    os.environ["HOME"] = str(home)
    os.environ["SIOS_HOME"] = str(base)
    os.environ["SIOS_LLM"] = "mock"
    os.environ["SIOS_COMFORT"] = "off"
    os.environ["SIOS_PACKAGES"] = "simulate"
    os.environ["SIOS_OPENER_SIMULATE"] = "1"
    os.environ["SIOS_EXPLICIT_INSTALL_APPROVED"] = "0"
    os.environ.pop("SIOS_OFFLINE", None)

    state: dict[str, Any] = {
        "installed": ["libreoffice"],
        "available": ["wine", "gimp", "vlc", "mousepad", "evince"],
        "flatpak": True,
        "flatpaks_installed": [],
        "flatpaks_available": [],
        "display": True,
        "wine": False,
        "bwrap": True,
        "fail": [],
    }
    if sim_state:
        state.update(sim_state)
    (base / "opener" / "sim.json").write_text(json.dumps(state), encoding="utf-8")

    setup_exe = dl / "setup.exe"
    setup_exe.write_bytes(_pe_bytes(0x8664, b"NullsoftInst"))
    portable_exe = dl / "ProjectAlpha.exe"
    portable_exe.write_bytes(_pe_bytes(0x8664))
    spaced_exe = dl / "My Setup (2).exe"
    spaced_exe.write_bytes(_pe_bytes(0x8664))
    zip_bundle = dl / "bundle.zip"
    with zipfile.ZipFile(zip_bundle, "w") as zf:
        zf.writestr("ProjectAlpha/setup.exe", _pe_bytes(0x8664))
        zf.writestr("ProjectAlpha/readme.txt", "hello")
    return dl, base, {
        "tmp": tmp,
        "setup": setup_exe,
        "portable": portable_exe,
        "spaced": spaced_exe,
        "zip": zip_bundle,
    }


def _chat(msg: str) -> str:
    from sios.ui.native_chat import handle_native_chat

    res = handle_native_chat(msg, input_style="text")
    return str(res.get("reply") or "")


def run_bench() -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    temps: list[Path] = []

    def record(name: str, category: str, fn: Any) -> None:
        t0 = time.monotonic()
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, f"EXCEPTION: {type(exc).__name__}: {exc}"
        dt_ms = round((time.monotonic() - t0) * 1000.0, 2)
        results.append({
            "name": name,
            "category": category,
            "ok": bool(ok),
            "ms": dt_ms,
            "detail": detail,
        })

    def fresh(sim_state: dict[str, Any] | None = None) -> tuple[Path, Path, dict[str, Path]]:
        dl, base, fx = _setup_sandbox(sim_state)
        temps.append(fx["tmp"])
        return dl, base, fx

    # --- 1. Natural Wine-missing + installs-off wording (checks meaning, not awkward punctuation)
    def c_wine_missing_permission_off_natural() -> tuple[bool, Any]:
        _dl, base, _fx = fresh({"wine": False})
        from sios.security.priv_helper import set_app_install_permission

        set_app_install_permission(False, base)
        rep = _chat("open setup.exe")
        state = json.loads((base / "opener" / "sim.json").read_text(encoding="utf-8"))
        installed = "wine" in state.get("installed", [])
        natural = ("should i leave it until then" not in rep.lower()) and ("you can say yes later" not in rep.lower())
        meaning = (
            _has_any(rep, "wine", "windows compatibility")
            and _has_any(rep, "control center", "turn", "allow", "approve", "permission")
            and _has_any(rep, "setup.exe", "open")
        )
        ok = (not installed) and natural and meaning and _no_raw_error(rep)
        return ok, {"installed": installed, "natural": natural, "meaning": meaning, "reply": rep}

    # --- 2. Explicit overrides (SIOS_OFFLINE=1, SIOS_OFFLINE=0, OfflineSettings.offline_mode)
    def c_offline_env_override_true() -> tuple[bool, Any]:
        _dl, base, _fx = fresh({"wine": False})
        from sios.offline.connectivity import ConnectivityProbes, clear_connectivity_cache, is_offline, with_connectivity_probes

        clear_connectivity_cache()
        probes = ConnectivityProbes(
            nmcli_state=lambda _t: "connected",
            has_default_route=lambda: True,
            tcp_probe=lambda _h, _p, _t: True,
            mode_getter=lambda: "local",
        )
        os.environ["SIOS_OFFLINE"] = "1"
        try:
            with with_connectivity_probes(probes):
                off = is_offline(force_refresh=True)
                rep = _chat("open setup.exe")
        finally:
            os.environ.pop("SIOS_OFFLINE", None)
        state = json.loads((base / "opener" / "sim.json").read_text(encoding="utf-8"))
        ok = off and ("wine" not in state.get("installed", [])) and _has_any(rep, "offline", "internet", "connection") and _no_raw_error(rep)
        return ok, {"offline": off, "reply": rep}

    def c_offline_env_override_false() -> tuple[bool, Any]:
        _dl, _base, _fx = fresh({"wine": False})
        from sios.offline.connectivity import ConnectivityProbes, clear_connectivity_cache, is_offline

        clear_connectivity_cache()
        probes = ConnectivityProbes(
            nmcli_state=lambda _t: "disconnected",
            has_default_route=lambda: False,
            mode_getter=lambda: "local",
        )
        os.environ["SIOS_OFFLINE"] = "0"
        try:
            off = is_offline(probes=probes, force_refresh=True)
        finally:
            os.environ.pop("SIOS_OFFLINE", None)
        return (off is False), {"offline": off}

    def c_offline_setting_override() -> tuple[bool, Any]:
        _dl, base, _fx = fresh({"wine": False})
        from sios.offline.config import OfflineSettings, save_offline_settings
        from sios.offline.connectivity import ConnectivityProbes, clear_connectivity_cache, is_offline

        clear_connectivity_cache()
        save_offline_settings(OfflineSettings(offline_mode=True), base / "offline")
        probes = ConnectivityProbes(
            nmcli_state=lambda _t: "connected",
            has_default_route=lambda: True,
            mode_getter=lambda: "local",
        )
        off = is_offline(probes=probes, force_refresh=True)
        return (off is True), {"offline": off}

    # --- 3. Real offline detection via NetworkManager state
    def c_nm_disconnected_blocks_wine_install() -> tuple[bool, Any]:
        _dl, base, _fx = fresh({"wine": False})
        from sios.offline.connectivity import ConnectivityProbes, clear_connectivity_cache, with_connectivity_probes

        clear_connectivity_cache()
        net_calls: list[str] = []
        probes = ConnectivityProbes(
            nmcli_state=lambda _t: "disconnected",
            has_default_route=lambda: True,
            tcp_probe=lambda h, p, _t: (net_calls.append(f"{h}:{p}") or True),
            mode_getter=lambda: "connected",
        )
        with with_connectivity_probes(probes):
            rep = _chat("open setup.exe")
        state = json.loads((base / "opener" / "sim.json").read_text(encoding="utf-8"))
        ok = ("wine" not in state.get("installed", [])) and (not net_calls) and _has_any(rep, "offline", "internet", "network") and _no_raw_error(rep)
        return ok, {"net_calls": net_calls, "reply": rep}

    def c_nm_connected_reports_online() -> tuple[bool, Any]:
        _dl, _base, _fx = fresh({"wine": False})
        from sios.offline.connectivity import ConnectivityProbes, check_connectivity, clear_connectivity_cache

        clear_connectivity_cache()
        net_calls: list[str] = []
        probes = ConnectivityProbes(
            nmcli_state=lambda _t: "connected",
            has_default_route=lambda: False,
            tcp_probe=lambda h, p, _t: (net_calls.append(f"{h}:{p}") or False),
            mode_getter=lambda: "local",
        )
        st = check_connectivity(probes=probes, force_refresh=True)
        return (st.online is True and st.source == "nmcli" and not st.probed_network and not net_calls), st.__dict__

    def c_nm_local_only_is_offline() -> tuple[bool, Any]:
        _dl, _base, _fx = fresh({"wine": False})
        from sios.offline.connectivity import ConnectivityProbes, check_connectivity, clear_connectivity_cache

        clear_connectivity_cache()
        probes = ConnectivityProbes(
            nmcli_state=lambda _t: "connected (local only)",
            has_default_route=lambda: True,
            mode_getter=lambda: "local",
        )
        st = check_connectivity(probes=probes, force_refresh=True)
        return (st.online is False and st.source == "nmcli"), st.__dict__

    # --- 4. Fallback: default route + Local mode vs Connected mode
    def c_local_mode_no_route_is_offline_no_probe() -> tuple[bool, Any]:
        _dl, _base, _fx = fresh({"wine": False})
        from sios.offline.connectivity import ConnectivityProbes, check_connectivity, clear_connectivity_cache

        clear_connectivity_cache()
        net_calls: list[str] = []
        probes = ConnectivityProbes(
            nmcli_state=lambda _t: None,
            has_default_route=lambda: False,
            tcp_probe=lambda h, p, _t: (net_calls.append(f"{h}:{p}") or True),
            mode_getter=lambda: "local",
        )
        st = check_connectivity(probes=probes, force_refresh=True)
        return (st.online is False and not st.probed_network and not net_calls), {"status": st.__dict__, "net_calls": net_calls}

    def c_local_mode_with_route_online_no_probe() -> tuple[bool, Any]:
        _dl, _base, _fx = fresh({"wine": False})
        from sios.offline.connectivity import ConnectivityProbes, check_connectivity, clear_connectivity_cache

        clear_connectivity_cache()
        net_calls: list[str] = []
        probes = ConnectivityProbes(
            nmcli_state=lambda _t: None,
            has_default_route=lambda: True,
            tcp_probe=lambda h, p, _t: (net_calls.append(f"{h}:{p}") or False),
            mode_getter=lambda: "local",
        )
        st = check_connectivity(probes=probes, force_refresh=True)
        return (st.online is True and not st.probed_network and not net_calls), {"status": st.__dict__, "net_calls": net_calls}

    def c_connected_mode_probes_mother_host_unreachable() -> tuple[bool, Any]:
        _dl, _base, _fx = fresh({"wine": False})
        from sios.offline.connectivity import ConnectivityProbes, check_connectivity, clear_connectivity_cache

        clear_connectivity_cache()
        probed: list[tuple[str, int, float]] = []
        probes = ConnectivityProbes(
            nmcli_state=lambda _t: None,
            has_default_route=lambda: True,
            tcp_probe=lambda h, p, t: (probed.append((h, p, t)) or False),
            mode_getter=lambda: "connected",
            mother_host_getter=lambda: "github.com",
        )
        st = check_connectivity(probes=probes, force_refresh=True)
        ok = (st.online is False) and st.probed_network and bool(probed) and probed[0][0] == "github.com" and probed[0][2] <= 0.3
        return ok, {"status": st.__dict__, "probed": probed}

    def c_connected_mode_probes_mother_host_reachable() -> tuple[bool, Any]:
        _dl, _base, _fx = fresh({"wine": False})
        from sios.offline.connectivity import ConnectivityProbes, check_connectivity, clear_connectivity_cache

        clear_connectivity_cache()
        probed: list[tuple[str, int]] = []
        probes = ConnectivityProbes(
            nmcli_state=lambda _t: None,
            has_default_route=lambda: True,
            tcp_probe=lambda h, p, _t: (probed.append((h, p)) or True),
            mode_getter=lambda: "connected",
            mother_host_getter=lambda: "github.com",
        )
        st = check_connectivity(probes=probes, force_refresh=True)
        ok = (st.online is True) and st.probed_network and bool(probed) and probed[0][0] == "github.com"
        return ok, {"status": st.__dict__, "probed": probed}

    # --- 5. Caching & latency bound <= 300 ms
    def c_connectivity_cache_and_ttl() -> tuple[bool, Any]:
        _dl, _base, _fx = fresh({"wine": False})
        from sios.offline.connectivity import ConnectivityProbes, check_connectivity, clear_connectivity_cache

        clear_connectivity_cache()
        now = [100.0]
        calls = [0]

        def fake_nm(_t: float) -> str:
            calls[0] += 1
            return "connected" if calls[0] == 1 else "disconnected"

        probes = ConnectivityProbes(
            nmcli_state=fake_nm,
            clock=lambda: now[0],
            mode_getter=lambda: "local",
        )
        s1 = check_connectivity(probes=probes, cache_ttl_s=5.0)
        now[0] = 102.0
        s2 = check_connectivity(probes=probes, cache_ttl_s=5.0)
        now[0] = 106.0
        s3 = check_connectivity(probes=probes, cache_ttl_s=5.0)
        ok = (s1.online is True) and (s2.online is True) and (calls[0] == 2) and (s3.online is False)
        return ok, {"calls": calls[0], "s1": s1.online, "s2": s2.online, "s3": s3.online}

    def c_connectivity_latency_under_300ms() -> tuple[bool, Any]:
        _dl, _base, _fx = fresh({"wine": False})
        from sios.offline.connectivity import ConnectivityProbes, check_connectivity, clear_connectivity_cache

        clear_connectivity_cache()
        probes = ConnectivityProbes(
            nmcli_state=lambda _t: None,
            has_default_route=lambda: True,
            tcp_probe=lambda _h, _p, t: (time.sleep(min(t, 0.05)) or False),
            mode_getter=lambda: "connected",
            mother_host_getter=lambda: "github.com",
        )
        t0 = time.monotonic()
        st = check_connectivity(probes=probes, force_refresh=True, timeout_s=0.2)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        return (elapsed_ms <= 300.0 and st.online is False), {"elapsed_ms": round(elapsed_ms, 2)}

    # --- 6. Core Open Anything regression checks
    def c_archive_with_exe() -> tuple[bool, Any]:
        _dl, _base, _fx = fresh({"wine": True})
        rep = _chat("open bundle.zip")
        return (_has_any(rep, "setup.exe") and _has_any(rep, "run") and _no_raw_error(rep)), rep

    def c_spaced_exe_name() -> tuple[bool, Any]:
        _dl, _base, _fx = fresh({"wine": True})
        rep = _chat('open "My Setup (2).exe"')
        return (_has_any(rep, "my setup (2).exe") and _has_any(rep, "wine", "windows compatibility") and _no_raw_error(rep)), rep

    cases = [
        ("wine_missing_permission_off_natural", "wording", c_wine_missing_permission_off_natural),
        ("offline_env_override_true", "offline", c_offline_env_override_true),
        ("offline_env_override_false", "offline", c_offline_env_override_false),
        ("offline_setting_override", "offline", c_offline_setting_override),
        ("nm_disconnected_blocks_wine_install", "offline", c_nm_disconnected_blocks_wine_install),
        ("nm_connected_reports_online", "offline", c_nm_connected_reports_online),
        ("nm_local_only_is_offline", "offline", c_nm_local_only_is_offline),
        ("local_mode_no_route_is_offline_no_probe", "offline", c_local_mode_no_route_is_offline_no_probe),
        ("local_mode_with_route_online_no_probe", "offline", c_local_mode_with_route_online_no_probe),
        ("connected_mode_probes_mother_host_unreachable", "offline", c_connected_mode_probes_mother_host_unreachable),
        ("connected_mode_probes_mother_host_reachable", "offline", c_connected_mode_probes_mother_host_reachable),
        ("connectivity_cache_and_ttl", "offline", c_connectivity_cache_and_ttl),
        ("connectivity_latency_under_300ms", "offline", c_connectivity_latency_under_300ms),
        ("archive_with_exe", "regression", c_archive_with_exe),
        ("spaced_exe_name", "regression", c_spaced_exe_name),
    ]

    try:
        for name, cat, fn in cases:
            record(name, cat, fn)
    finally:
        for t in temps:
            shutil.rmtree(t, ignore_errors=True)

    passed = sum(1 for r in results if r["ok"])
    return {"passed": passed, "total": len(results), "cases": results}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", type=Path, default=None)
    args = ap.parse_args()
    out = run_bench()
    if args.json:
        args.json.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    print(f"u124_open_anything_bench: {out['passed']}/{out['total']}")
    for c in out["cases"]:
        mark = "PASS" if c["ok"] else "FAIL"
        print(f"  [{mark}] {c['name']} ({c['ms']} ms)")
    return 0 if out["passed"] == out["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
