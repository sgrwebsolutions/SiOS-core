"""Fast first Windows app: shipped Wine base seeding and background readiness (ADR 0199).

The ISO ships Wine (64-bit and 32-bit) plus a prepared, sanitized shared base
prefix under /usr/lib/sios/wine-base/<arch>/. On first use SiOS seeds the
per-user base from that shipped copy with hardlinks (no 770 MB copy, no
wineboot), so the first-ever Windows app does not pay for base initialization.

When Wine is not present (for example it was removed), SiOS can prepare
Windows app support in the background through the existing approved
app-install consent model, respecting the comfort budget, weak-tier and
battery guards. A foreground open joins in-progress work instead of starting
a second install. Progress is written to a small local state file that the
Control Center and chat read on demand (no eager fetches, no network).
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable

SHIPPED_BASE_ROOT = Path("/usr/lib/sios/wine-base")
STATE_NAME = "windows_support.json"
_ACTIVE_LOCK = threading.Lock()
_ACTIVE: dict[str, threading.Event] = {}
_STARTED = False


def _state_path(home: Path) -> Path:
    return Path(home) / "opener" / STATE_NAME


def write_windows_support_state(home: Path, *, phase: str, percent: int, detail: str = "") -> None:
    """Persist honest preparation progress locally (atomic replace)."""
    path = _state_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "phase": str(phase),
        "percent": max(0, min(100, int(percent))),
        "detail": str(detail)[:200],
        "updated_at": time.time(),
        "pid": os.getpid(),
    }
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_windows_support_state(home: Path) -> dict[str, Any]:
    try:
        data = json.loads(_state_path(home).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _wine_present_default() -> bool:
    return bool(shutil.which("wine") or shutil.which("wine64"))


def _permission_default() -> bool:
    try:
        from sios.security.priv_helper import is_app_install_permission_granted

        return bool(is_app_install_permission_granted())
    except Exception:
        return False


def _base_ready_any(home: Path) -> bool:
    from sios.opener import wine_spaces as ws

    root = Path(home) / "opener" / "wine" / "_bases"
    if not root.is_dir():
        return False
    for child in root.iterdir():
        if child.name.startswith("win64-") and ws.is_base_ready(child):
            return True
    return False


def windows_support_status(
    home: Path,
    *,
    wine_present: Callable[[], bool] | None = None,
    permission: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Return local Windows-app readiness for Control Center and chat."""
    present = (wine_present or _wine_present_default)()
    if not present and wine_present is None:
        try:
            from sios.opener import addon_packs

            present = addon_packs.addon_installed(Path(home))
        except Exception:
            pass
    allowed = (permission or _permission_default)()
    state = read_windows_support_state(home)
    phase = str(state.get("phase") or "")
    percent = int(state.get("percent") or 0)
    base_ready = _base_ready_any(home)
    out: dict[str, Any] = {
        "wine_installed": present,
        "base_ready": base_ready,
        "install_permission": allowed,
        "phase": phase or ("ready" if present and base_ready else "not_prepared"),
        "percent": percent,
        "ready": False,
    }
    if phase in {"downloading", "installing", "preparing_base"} and not (present and base_ready):
        shown = max(1, min(99, percent))
        out["percent"] = shown
        out["message"] = f"Getting Windows app support ready\u2026 {shown}%"
        return out
    if present and (base_ready or phase == "ready"):
        out["ready"] = True
        out["phase"] = "ready"
        out["percent"] = 100
        out["message"] = "Windows app support is ready."
        return out
    if not present and not allowed:
        out["phase"] = "permission_off"
        out["message"] = (
            "Windows app support isn't installed, and 'Let SiOS install and set up apps for me' "
            "is turned off, so SiOS won't install it in the background."
        )
        return out
    if present:
        out["message"] = "Wine is installed; the Windows compatibility base will be prepared when the PC is idle."
        return out
    out["message"] = "Windows app support is not prepared yet."
    return out


def _shipped_meta_ok(bdir: Path) -> bool:
    try:
        data = json.loads((bdir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(data.get("ready")) and (bdir / "prefix" / "system.reg").is_file()


def _link_tree(src: Path, dst: Path) -> None:
    """Hardlink files (copying across filesystems), recreate symlinks and dirs."""
    dst.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(src, followlinks=False):
        rel = Path(root).relative_to(src)
        for d in dirs:
            s = Path(root) / d
            t = dst / rel / d
            if s.is_symlink():
                if not t.is_symlink() and not t.exists():
                    t.symlink_to(os.readlink(s))
            else:
                t.mkdir(exist_ok=True)
        for f in files:
            s = Path(root) / f
            t = dst / rel / f
            if t.exists() or t.is_symlink():
                continue
            if s.is_symlink():
                t.symlink_to(os.readlink(s))
                continue
            try:
                os.link(s, t)
            except OSError:
                shutil.copy2(s, t)


def _relocate_user_links(prefix: Path) -> None:
    """Point per-user folder links (Documents, Downloads, ...) at this user's home."""
    users = prefix / "drive_c" / "users"
    if not users.is_dir():
        return
    home = str(Path.home())
    me = Path.home().name
    for udir in users.iterdir():
        if not udir.is_dir() or udir.is_symlink():
            continue
        for link in udir.iterdir():
            if not link.is_symlink():
                continue
            target = os.readlink(link)
            parts = Path(target).parts
            if len(parts) >= 4 and parts[0] == "/" and parts[1] == "home" and parts[2] != me:
                new = str(Path(home, *parts[3:]))
                link.unlink()
                link.symlink_to(new)


def seed_base_from_shipped(
    home: Path,
    *,
    arch: str = "win64",
    wine_version: str = "wine",
    shipped_root: Path | None = None,
) -> bool:
    """Seed the per-user shared base from the ISO-shipped prepared base, if usable.

    Never overwrites an existing base. Returns True if the base is ready afterwards
    because of the shipped copy.
    """
    from sios.opener import wine_spaces as ws

    root = Path(shipped_root) if shipped_root is not None else SHIPPED_BASE_ROOT
    arch_tag = "win32" if arch == "win32" else "win64"
    shipped = root / arch_tag
    bdir = ws.base_prefix_dir(home, arch=arch_tag, wine_version=wine_version)
    if bdir.exists() or bdir.is_symlink():
        return False
    if not _shipped_meta_ok(shipped):
        return False
    try:
        meta = json.loads((shipped / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    shipped_ver = str(meta.get("wine_version") or "")
    if shipped_ver and wine_version and shipped_ver != wine_version and wine_version != "wine":
        return False
    lock_path = bdir.with_name(bdir.name + ".seedlock")
    bdir.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            if bdir.exists():
                return ws.is_base_ready(bdir) and (bdir / "meta.json").is_file() and _seeded_marker(bdir)
            tmp = bdir.with_name(f".{bdir.name}.seeding.{os.getpid()}")
            shutil.rmtree(tmp, ignore_errors=True)
            _link_tree(shipped / "prefix", tmp / "prefix")
            _relocate_user_links(tmp / "prefix")
            (tmp / "meta.json").write_text(
                json.dumps({"arch": arch_tag, "wine_version": wine_version, "ready": True,
                            "created_at": time.time(), "source": "shipped"}),
                encoding="utf-8",
            )
            os.replace(tmp, bdir)
            return ws.is_base_ready(bdir)
        except OSError:
            return False
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _seeded_marker(bdir: Path) -> bool:
    try:
        return json.loads((bdir / "meta.json").read_text(encoding="utf-8")).get("source") == "shipped"
    except (OSError, ValueError):
        return False


def _comfort_allows(reading: Any | None, mode: str | None, home: Path) -> tuple[bool, str]:
    from sios.comfort.budget import compute, get_mode
    from sios.comfort.sensors import sample

    cur = reading if reading is not None else sample()
    cur_mode = mode if mode is not None else get_mode(home)
    if cur.on_battery and cur.battery_percent is not None and cur.battery_percent < 20:
        return False, "paused: battery is low"
    weak = int(cur.cores or 1) <= 2 or float(cur.mem_total_mb or 0) < 4096
    if weak and cur.user_active:
        return False, "paused: weak hardware tier while user is active"
    budget = compute(cur, cur_mode)
    if not budget.background_allowed:
        return False, "paused by comfort budget"
    return True, "ok"


def _default_installer(pkg: str) -> tuple[bool, str]:
    from sios.opener.system import RealSystem

    return RealSystem().install(pkg)


def _default_base_init(home: Path) -> bool:
    from sios.opener import wine_spaces as ws

    wine = shutil.which("wine") or shutil.which("wine64")
    if not wine:
        return False
    ver = ws.detect_wine_version(wine)
    if seed_base_from_shipped(home, arch="win64", wine_version=ver):
        return True
    bdir = ws.base_prefix_dir(home, arch="win64", wine_version=ver)
    ok, _why = ws.ensure_base_prefix(bdir, arch="win64", wine_version=ver, wine_bin=wine, low_priority=True)
    return ok


def _lock_file(home: Path) -> Path:
    p = Path(home) / "opener" / "windows_support.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def prepare_windows_support(
    home: Path,
    *,
    background: bool = True,
    wine_present: Callable[[], bool] | None = None,
    installer: Callable[[str], tuple[bool, str]] | None = None,
    permission: Callable[[], bool] | None = None,
    online: Callable[[], bool] | None = None,
    reading: Any | None = None,
    mode: str | None = None,
    base_init: Callable[[], bool] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Prepare Windows app support (install Wine if allowed, then base prefix).

    background=True applies idle/comfort guards; a foreground join passes force.
    """
    home = Path(home)
    present_fn = wine_present or _wine_present_default
    perm_fn = permission or _permission_default
    key = str(home.resolve())
    done = threading.Event()
    with _ACTIVE_LOCK:
        if key in _ACTIVE:
            return {"started": False, "reason": "already in progress"}
        _ACTIVE[key] = done

    def _run() -> dict[str, Any]:
        lock_fh = _lock_file(home).open("a+", encoding="utf-8")
        try:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                return {"started": False, "reason": "joined other process"}
            present = present_fn()
            if not present and installer is None:
                # Add-on pack path (ADR 0199): Connected mode + online + consent + comfort guards.
                from sios.opener import addon_packs

                if addon_packs.addon_installed(home):
                    present = True
                else:
                    ok, why = addon_packs.should_fetch_addon(
                        home, permission=perm_fn, online=online, reading=reading, mode=mode,
                        installed=lambda: False,
                    )
                    if not ok:
                        return {"started": False, "reason": why}
                    if not force:
                        cok, cwhy = _comfort_allows(reading, mode, home)
                        if not cok:
                            return {"started": False, "reason": cwhy}
                    fok, fwhy = addon_packs.fetch_and_install(home)
                    return {"started": True, "ok": fok, "reason": fwhy}
            if not present:
                if not perm_fn() and os.environ.get("SIOS_EXPLICIT_INSTALL_APPROVED") != "1":
                    write_windows_support_state(home, phase="permission_off", percent=0)
                    return {"started": False, "reason": "permission off"}
                if online is not None:
                    is_on = online()
                else:
                    from sios.opener.reliability import is_offline

                    is_on = not is_offline()
                if not is_on:
                    write_windows_support_state(home, phase="offline", percent=0)
                    return {"started": False, "reason": "offline"}
            if not force:
                ok, why = _comfort_allows(reading, mode, home)
                if not ok:
                    return {"started": False, "reason": why}
            if not present:
                write_windows_support_state(home, phase="installing", percent=10)
                ok, why = (installer or _default_installer)("wine")
                if not ok or not present_fn():
                    write_windows_support_state(home, phase="failed", percent=0, detail=why)
                    return {"started": True, "ok": False, "reason": why}
            write_windows_support_state(home, phase="preparing_base", percent=70)
            bok = (base_init or (lambda: _default_base_init(home)))()
            write_windows_support_state(home, phase="ready" if bok else "failed", percent=100 if bok else 70)
            return {"started": True, "ok": bool(bok)}
        finally:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            finally:
                lock_fh.close()
            with _ACTIVE_LOCK:
                _ACTIVE.pop(key, None)
            done.set()

    if background:
        result: dict[str, Any] = {"started": True, "background": True}
        threading.Thread(target=_run, name="sios-windows-support", daemon=True).start()
        return result
    return _run()


def windows_support_in_progress(home: Path) -> bool:
    key = str(Path(home).resolve())
    with _ACTIVE_LOCK:
        if key in _ACTIVE:
            return True
    p = Path(home) / "opener" / "windows_support.lock"
    if not p.exists():
        return False
    try:
        with p.open("a+", encoding="utf-8") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        return False
    return False


def join_windows_support(home: Path, *, timeout: float = 1800.0) -> bool:
    """Wait for in-progress preparation (this or another process). True if something was joined."""
    home = Path(home)
    key = str(home.resolve())
    with _ACTIVE_LOCK:
        ev = _ACTIVE.get(key)
    if ev is not None:
        ev.wait(timeout)
        return True
    p = home / "opener" / "windows_support.lock"
    if not p.exists():
        return False
    deadline = time.monotonic() + timeout
    joined = False
    while time.monotonic() < deadline:
        try:
            with p.open("a+", encoding="utf-8") as fh:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    return joined
                except BlockingIOError:
                    joined = True
        except OSError:
            return joined
        time.sleep(0.5)
    return joined


def start_session_windows_support(home: Path | None = None) -> bool:
    """Session-start hook: seed shipped base or prepare in background when allowed."""
    global _STARTED
    if _STARTED or os.environ.get("SIOS_WINDOWS_SUPPORT_BACKGROUND", "").lower() in {"0", "off", "false"}:
        return False
    _STARTED = True
    if os.environ.get("SIOS_OPENER_SIMULATE") == "1":
        return False
    from sios.paths import sios_home

    h = Path(home) if home is not None else sios_home()

    def _later() -> None:
        time.sleep(20.0)
        try:
            if _wine_present_default():
                from sios.opener import wine_spaces as ws

                wine = shutil.which("wine") or shutil.which("wine64") or "wine"
                ver = ws.detect_wine_version(wine)
                seed_base_from_shipped(h, arch="win64", wine_version=ver)
                if Path("/usr/lib/sios/wine-base/win32").is_dir():
                    seed_base_from_shipped(h, arch="win32", wine_version=ver)
            prepare_windows_support(h, background=True)
        except Exception:
            pass

    threading.Thread(target=_later, name="sios-windows-support-start", daemon=True).start()
    return True


def _main() -> int:
    """Detached session helper: wait briefly, then prepare Windows app support if allowed."""
    from sios.paths import sios_home

    time.sleep(float(os.environ.get("SIOS_WINDOWS_SUPPORT_DELAY", "25") or 25))
    h = sios_home()
    try:
        if _wine_present_default():
            from sios.opener import wine_spaces as ws

            wine = shutil.which("wine") or shutil.which("wine64") or "wine"
            ver = ws.detect_wine_version(wine)
            seed_base_from_shipped(h, arch="win64", wine_version=ver)
            if (SHIPPED_BASE_ROOT / "win32").is_dir():
                seed_base_from_shipped(h, arch="win32", wine_version=ver)
        if os.environ.get("SIOS_WINDOWS_SUPPORT_BACKGROUND", "").lower() in {"0", "off", "false"}:
            return 0
        # Retry later when paused by comfort/weak-tier/battery guards.
        for _ in range(12):
            res = prepare_windows_support(h, background=False)
            reason = str(res.get("reason") or "")
            if not reason.startswith("paused"):
                break
            time.sleep(300.0)
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
