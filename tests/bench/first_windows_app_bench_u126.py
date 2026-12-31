"""Frozen benchmark for Upgrade 126 (ADR 0199): fast first Windows app.

Frozen BEFORE any src/ or ISO-script changes. Scores behaviour with fakes,
temporary directories and injected installers/sensors; real Wine timings on the
host and in the QEMU-installed ISO are recorded separately.

Target module (planned): sios.opener.wine_ready
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))


class _Env:
    def __init__(self, **kw: str) -> None:
        self.kw = kw
        self.old: dict[str, str | None] = {}

    def __enter__(self) -> "_Env":
        for k, v in self.kw.items():
            self.old[k] = os.environ.get(k)
            os.environ[k] = v
        return self

    def __exit__(self, *exc: object) -> None:
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _reading(**kw: object) -> object:
    from sios.comfort.sensors import Reading

    base = dict(cores=8, mem_total_mb=16384, mem_available_mb=12000, user_active=False,
                idle_seconds=300.0, on_battery=False)
    base.update(kw)
    return Reading(**base)  # type: ignore[arg-type]


def _wr():  # type: ignore[no-untyped-def]
    from sios.opener import wine_ready

    return wine_ready


# ---------------------------------------------------------------- ISO shipping
def _case_iso_ships_wine64(td: Path) -> tuple[bool, str]:
    txt = (ROOT / "scripts" / "build_iso.sh").read_text(encoding="utf-8")
    pkgs = re.findall(r"apt-get install[^\n]*(?:\\\n[^\n]*)*", txt)
    joined = " ".join(pkgs)
    ok = bool(re.search(r"(^|\s)wine64(\s|$)", joined)) and bool(re.search(r"(^|\s)wine(\s|$)", joined))
    return ok, "wine/wine64 in ISO package install lists" if ok else "ISO does not install wine/wine64"


def _case_iso_ships_wine32(td: Path) -> tuple[bool, str]:
    txt = (ROOT / "scripts" / "build_iso.sh").read_text(encoding="utf-8")
    ok = "wine32:i386" in txt and "add-architecture i386" in txt
    return ok, "wine32:i386 + i386 multiarch in ISO build" if ok else "ISO does not ship wine32:i386"


def _case_iso_ships_prepared_base(td: Path) -> tuple[bool, str]:
    txt = (ROOT / "scripts" / "build_iso.sh").read_text(encoding="utf-8")
    ok = "wine-base" in txt and "wineboot" in txt
    return ok, "ISO build prepares a Wine base prefix" if ok else "ISO build does not prepare a base prefix"


# ---------------------------------------------------------------- shipped base seeding
def _fake_shipped_base(root: Path) -> Path:
    b = root / "usr-lib-sios" / "wine-base" / "win64"
    p = b / "prefix"
    (p / "drive_c" / "windows" / "system32").mkdir(parents=True)
    (p / "drive_c" / "users" / "sios").mkdir(parents=True)
    (p / "dosdevices").mkdir()
    (p / "drive_c" / "windows" / "system32" / "kernel32.dll").write_bytes(b"K" * 2048)
    (p / "system.reg").write_text("WINE REGISTRY Version 2\n", encoding="utf-8")
    (p / "user.reg").write_text("WINE REGISTRY Version 2\n", encoding="utf-8")
    (b / "meta.json").write_text(json.dumps({"arch": "win64", "wine_version": "wine-10.0", "ready": True}))
    return root / "usr-lib-sios" / "wine-base"


def _case_shipped_base_seeds_home(td: Path) -> tuple[bool, str]:
    wr = _wr()
    from sios.opener import wine_spaces as ws

    shipped = _fake_shipped_base(td / "ship")
    home = td / "home"
    home.mkdir()
    ok_seed = wr.seed_base_from_shipped(home, arch="win64", wine_version="wine-10.0", shipped_root=shipped)
    bdir = ws.base_prefix_dir(home, arch="win64", wine_version="wine-10.0")
    ready = ws.is_base_ready(bdir)
    has = (bdir / "prefix" / "drive_c" / "windows" / "system32" / "kernel32.dll").is_file()
    return bool(ok_seed and ready and has), f"seeded={ok_seed} ready={ready} files={has}"


def _case_shipped_base_never_overwrites_existing(td: Path) -> tuple[bool, str]:
    wr = _wr()
    from sios.opener import wine_spaces as ws

    shipped = _fake_shipped_base(td / "ship")
    home = td / "home"
    bdir = ws.base_prefix_dir(home, arch="win64", wine_version="wine-10.0")
    (bdir / "prefix").mkdir(parents=True)
    (bdir / "prefix" / "marker.txt").write_text("mine", encoding="utf-8")
    (bdir / "meta.json").write_text(json.dumps({"arch": "win64", "wine_version": "wine-10.0", "ready": True}))
    wr.seed_base_from_shipped(home, arch="win64", wine_version="wine-10.0", shipped_root=shipped)
    kept = (bdir / "prefix" / "marker.txt").is_file()
    return kept, f"existing base kept={kept}"


def _case_no_shipped_base_is_noop(td: Path) -> tuple[bool, str]:
    wr = _wr()
    from sios.opener import wine_spaces as ws

    home = td / "home"
    home.mkdir()
    res = wr.seed_base_from_shipped(home, arch="win64", wine_version="wine-10.0", shipped_root=td / "absent")
    bdir = ws.base_prefix_dir(home, arch="win64", wine_version="wine-10.0")
    return (not res) and not ws.is_base_ready(bdir), f"result={res}"


# ---------------------------------------------------------------- background readiness
def _case_background_prepare_installs_when_allowed(td: Path) -> tuple[bool, str]:
    wr = _wr()
    calls: list[str] = []
    state = {"wine": False}

    def installer(pkg: str) -> tuple[bool, str]:
        calls.append(pkg)
        state["wine"] = True
        return True, "ok"

    res = wr.prepare_windows_support(
        td, background=False, wine_present=lambda: state["wine"], installer=installer,
        permission=lambda: True, online=lambda: True, reading=_reading(), mode="balanced",
        base_init=lambda: True,
    )
    return bool(calls) and state["wine"], f"calls={calls} res={res}"


def _case_background_prepare_respects_permission_off(td: Path) -> tuple[bool, str]:
    wr = _wr()
    calls: list[str] = []

    def installer(pkg: str) -> tuple[bool, str]:
        calls.append(pkg)
        return True, "ok"

    wr.prepare_windows_support(
        td, background=False, wine_present=lambda: False, installer=installer,
        permission=lambda: False, online=lambda: True, reading=_reading(), mode="balanced",
        base_init=lambda: True,
    )
    st = wr.windows_support_status(td, wine_present=lambda: False, permission=lambda: False)
    text = json.dumps(st).lower()
    explained = "turned off" in text or "install and set up apps" in text
    return (not calls) and explained, f"calls={calls} status={st}"


def _case_background_prepare_offline_noop(td: Path) -> tuple[bool, str]:
    wr = _wr()
    calls: list[str] = []
    wr.prepare_windows_support(
        td, background=False, wine_present=lambda: False,
        installer=lambda p: (calls.append(p), (True, "ok"))[1],
        permission=lambda: True, online=lambda: False, reading=_reading(), mode="balanced",
        base_init=lambda: True,
    )
    return not calls, f"calls={calls}"


def _case_background_prepare_weak_active_paused(td: Path) -> tuple[bool, str]:
    wr = _wr()
    calls: list[str] = []
    wr.prepare_windows_support(
        td, background=False, wine_present=lambda: False,
        installer=lambda p: (calls.append(p), (True, "ok"))[1],
        permission=lambda: True, online=lambda: True,
        reading=_reading(cores=2, mem_total_mb=2048, user_active=True, idle_seconds=2.0), mode="turbo",
        base_init=lambda: True,
    )
    return not calls, f"calls={calls}"


def _case_background_prepare_low_battery_paused(td: Path) -> tuple[bool, str]:
    wr = _wr()
    calls: list[str] = []
    wr.prepare_windows_support(
        td, background=False, wine_present=lambda: False,
        installer=lambda p: (calls.append(p), (True, "ok"))[1],
        permission=lambda: True, online=lambda: True,
        reading=_reading(on_battery=True, battery_percent=12.0), mode="balanced",
        base_init=lambda: True,
    )
    return not calls, f"calls={calls}"


def _case_background_prepare_wine_present_only_base(td: Path) -> tuple[bool, str]:
    wr = _wr()
    calls: list[str] = []
    inits: list[int] = []
    wr.prepare_windows_support(
        td, background=False, wine_present=lambda: True,
        installer=lambda p: (calls.append(p), (True, "ok"))[1],
        permission=lambda: True, online=lambda: True, reading=_reading(), mode="balanced",
        base_init=lambda: (inits.append(1), True)[1],
    )
    return (not calls) and bool(inits), f"calls={calls} inits={len(inits)}"


def _case_status_progress_message(td: Path) -> tuple[bool, str]:
    wr = _wr()
    wr.write_windows_support_state(td, phase="installing", percent=60)
    st = wr.windows_support_status(td, wine_present=lambda: False, permission=lambda: True)
    msg = str(st.get("message", ""))
    ok = "Getting Windows app support ready" in msg and "60%" in msg
    return ok, f"message={msg!r}"


def _case_status_ready_message(td: Path) -> tuple[bool, str]:
    wr = _wr()
    wr.write_windows_support_state(td, phase="ready", percent=100)
    st = wr.windows_support_status(td, wine_present=lambda: True, permission=lambda: True)
    msg = str(st.get("message", ""))
    ok = bool(st.get("ready")) and "ready" in msg.lower() and "Getting" not in msg
    return ok, f"status={st}"


def _case_join_in_progress_no_second_install(td: Path) -> tuple[bool, str]:
    wr = _wr()
    calls: list[str] = []
    started = threading.Event()
    release = threading.Event()
    state = {"wine": False}

    def slow_install(pkg: str) -> tuple[bool, str]:
        calls.append(pkg)
        started.set()
        release.wait(10)
        state["wine"] = True
        return True, "ok"

    t = threading.Thread(target=lambda: wr.prepare_windows_support(
        td, background=False, wine_present=lambda: state["wine"], installer=slow_install,
        permission=lambda: True, online=lambda: True, reading=_reading(), mode="balanced",
        base_init=lambda: True, force=True,
    ))
    t.start()
    started.wait(5)
    joined: dict[str, object] = {}

    def joiner() -> None:
        joined["r"] = wr.join_windows_support(td, timeout=10)

    j = threading.Thread(target=joiner)
    j.start()
    time.sleep(0.3)
    still_waiting = j.is_alive()
    release.set()
    t.join(15)
    j.join(15)
    ok = still_waiting and len(calls) == 1 and not j.is_alive()
    return ok, f"waited={still_waiting} calls={calls} joined={joined}"


def _case_foreground_open_joins_background(td: Path) -> tuple[bool, str]:
    """resolve.py must join an in-progress background preparation instead of installing twice."""
    src = (ROOT / "src" / "sios" / "opener" / "resolve.py").read_text(encoding="utf-8")
    ok = "join_windows_support" in src
    return ok, "resolve joins background preparation" if ok else "resolve.py does not join background work"


def _case_session_starts_preparation(td: Path) -> tuple[bool, str]:
    hits = []
    for rel in ("scripts/sios-session", "src/sios/ui/session.py", "src/sios/ui/app.py", "src/sios/cli.py"):
        p = ROOT / rel
        if p.is_file() and "windows_support" in p.read_text(encoding="utf-8", errors="ignore"):
            hits.append(rel)
    return bool(hits), f"startup hooks={hits}"


def _case_status_exposed_in_control_center(td: Path) -> tuple[bool, str]:
    hits = []
    for p in (ROOT / "src" / "sios" / "ui").glob("*.py"):
        if "windows_support_status" in p.read_text(encoding="utf-8", errors="ignore"):
            hits.append(p.name)
    return bool(hits), f"ui files={hits}"


CASES = [
    ("iso_ships_wine64", _case_iso_ships_wine64),
    ("iso_ships_wine32", _case_iso_ships_wine32),
    ("iso_ships_prepared_base", _case_iso_ships_prepared_base),
    ("shipped_base_seeds_home", _case_shipped_base_seeds_home),
    ("shipped_base_never_overwrites_existing", _case_shipped_base_never_overwrites_existing),
    ("no_shipped_base_is_noop", _case_no_shipped_base_is_noop),
    ("background_prepare_installs_when_allowed", _case_background_prepare_installs_when_allowed),
    ("background_prepare_respects_permission_off", _case_background_prepare_respects_permission_off),
    ("background_prepare_offline_noop", _case_background_prepare_offline_noop),
    ("background_prepare_weak_active_paused", _case_background_prepare_weak_active_paused),
    ("background_prepare_low_battery_paused", _case_background_prepare_low_battery_paused),
    ("background_prepare_wine_present_only_base", _case_background_prepare_wine_present_only_base),
    ("status_progress_message", _case_status_progress_message),
    ("status_ready_message", _case_status_ready_message),
    ("join_in_progress_no_second_install", _case_join_in_progress_no_second_install),
    ("foreground_open_joins_background", _case_foreground_open_joins_background),
    ("session_starts_preparation", _case_session_starts_preparation),
    ("status_exposed_in_control_center", _case_status_exposed_in_control_center),
]


def main() -> int:
    results = []
    passed = 0
    for name, fn in CASES:
        with tempfile.TemporaryDirectory(prefix="u126bench-") as d:
            try:
                ok, detail = fn(Path(d))
            except Exception as exc:  # noqa: BLE001
                ok, detail = False, f"{type(exc).__name__}: {exc}"
        passed += int(bool(ok))
        results.append({"case": name, "ok": bool(ok), "detail": str(detail)[:300]})
    out = {"bench": "first_windows_app_bench_u126", "passed": passed, "total": len(CASES), "results": results}
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
