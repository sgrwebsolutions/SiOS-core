"""Lightweight Wine spaces: shared base prefix + per-app copy-on-write layers (ADR 0198).

Instead of initializing a ~770 MB Wine prefix per Windows app, SiOS initializes
one shared read-only base prefix per (arch, wine_version) under:
    $SIOS_HOME/opener/wine/_bases/<arch>-<wine_version>/prefix

Each app gets a thin per-app layer under $SIOS_HOME/opener/wine/<slug>/ using
the strongest copy-on-write backend available on the current filesystem:
1. overlay: unprivileged user-namespace overlayfs via bubblewrap
   (--overlay-src <base> --overlay <upper> <work> <prefix>).
2. reflink: filesystem CoW clone via cp --reflink=always (btrfs/xfs).
3. hardlink: hardlink-farm for read-only Windows system binaries/fonts
   (mode 0444) with independent per-app copies for mutable registry/user files.
4. copy: full copy of the pre-initialized base prefix (still skips wineboot).

Existing full prefixes without space.json are left working untouched as
legacy. Removing an app removes only its managed folder, never _bases/.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

_WINE_VER_CACHE: dict[str, str] = {}
_OVERLAY_DEV_CACHE: dict[int, bool] = {}
_REFLINK_DEV_CACHE: dict[int, bool] = {}
_HARDLINK_DEV_CACHE: dict[int, bool] = {}
_PREWARM_LOCK = threading.Lock()
_PREWARM_ACTIVE: set[str] = set()

_IMMUTABLE_PREFIXES = (
    "drive_c/windows/system32/",
    "drive_c/windows/syswow64/",
    "drive_c/windows/winsxs/",
    "drive_c/windows/fonts/",
    "drive_c/windows/globalization/",
    "drive_c/windows/mono/",
    "drive_c/windows/gecko/",
    "drive_c/windows/inf/",
    "drive_c/windows/nls/",
)
_MUTABLE_EXTS = frozenset({".reg", ".ini", ".log", ".dat", ".cfg", ".tmp", ".lnk"})


@dataclass
class CoWProbes:
    """Dependency-injected CoW capability probes (no test-mode branches)."""

    overlay_ok: Callable[[str | None, Path], bool] | None = None
    reflink_ok: Callable[[Path, Path], bool] | None = None
    reflink_copy: Callable[[Path, Path], bool] | None = None
    hardlink_ok: Callable[[Path, Path], bool] | None = None


@dataclass
class SpaceInfo:
    """Resolved per-app Wine compatibility space."""

    managed: Path
    prefix: Path
    base_dir: Path
    base_prefix: Path
    mode: str  # overlay | reflink | hardlink | copy | legacy
    arch: str
    upper: Path | None = None
    work: Path | None = None

    def unique_bytes(self) -> int:
        return measure_space_unique_bytes(self.managed, self.base_prefix)


def _slug_tag(text: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9._-]+", "-", (text or "").strip().lower()).strip("-.")
    return clean[:48] or "default"


def detect_pe_arch(path: Path) -> dict[str, str]:
    """Inspect PE32 vs PE32+ headers of a Windows binary."""
    out = {"arch": "x86-64", "pe_format": "PE32+", "wine_arch": "win64"}
    try:
        with path.open("rb") as fh:
            data = fh.read(4096)
    except OSError:
        return out
    if len(data) < 0x40 or data[:2] != b"MZ":
        return out
    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_off + 26 > len(data) or data[pe_off : pe_off + 4] != b"PE\0\0":
        return out
    machine = struct.unpack_from("<H", data, pe_off + 4)[0]
    opt_magic = struct.unpack_from("<H", data, pe_off + 24)[0]
    if machine == 0x014C or opt_magic == 0x010B:
        return {"arch": "x86", "pe_format": "PE32", "wine_arch": "win32"}
    if machine == 0xAA64:
        return {"arch": "arm64", "pe_format": "PE32+", "wine_arch": "win64"}
    return {"arch": "x86-64", "pe_format": "PE32+", "wine_arch": "win64"}


def detect_wine_version(wine_bin: str = "wine") -> str:
    """Return a short normalized Wine version string (cached per binary)."""
    key = str(wine_bin or "wine")
    if key in _WINE_VER_CACHE:
        return _WINE_VER_CACHE[key]
    ver = "wine"
    try:
        proc = subprocess.run(
            [key, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        first = (proc.stdout or proc.stderr or "").strip().splitlines()
        if first:
            token = first[0].strip().split()[0]
            ver = token or first[0].strip()
    except (OSError, subprocess.SubprocessError):
        pass
    _WINE_VER_CACHE[key] = ver
    return ver


def base_prefix_dir(home: Path, *, arch: str = "win64", wine_version: str = "wine") -> Path:
    """Return the shared base prefix directory for (arch, wine_version)."""
    arch_tag = "win32" if arch == "win32" else "win64"
    ver_tag = _slug_tag(wine_version)
    return Path(home) / "opener" / "wine" / "_bases" / f"{arch_tag}-{ver_tag}"


def is_base_ready(base_dir: Path) -> bool:
    """Return True if base_dir has a completed, initialized base prefix."""
    meta = base_dir / "meta.json"
    pfx = base_dir / "prefix"
    if not (meta.is_file() and pfx.is_dir()):
        return False
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
        return bool(data.get("ready"))
    except (OSError, ValueError):
        return False


def build_low_priority_cmd(
    argv: list[str],
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> list[str]:
    """Wrap argv with idle I/O (ionice -c 3) and lowest CPU priority (nice -n 19)."""
    prefix: list[str] = []
    ionice = which_fn("ionice")
    if ionice:
        prefix += [ionice, "-c", "3"]
    nice = which_fn("nice")
    if nice:
        prefix += [nice, "-n", "19"]
    return prefix + list(argv)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def ensure_base_prefix(
    base_dir: Path,
    *,
    arch: str = "win64",
    wine_version: str = "wine",
    wine_bin: str = "wine",
    run_fn: Callable[..., tuple[int, str]] | None = None,
    bwrap_prefix: list[str] | None = None,
    low_priority: bool = False,
    nonblocking: bool = False,
) -> tuple[bool, str]:
    """Initialize the shared base prefix once under a file lock."""
    if is_base_ready(base_dir):
        return True, "ready"
    base_dir.parent.mkdir(parents=True, exist_ok=True)
    lock_path = base_dir.with_name(base_dir.name + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
        try:
            fcntl.flock(lock_fh.fileno(), flags)
        except BlockingIOError:
            return False, "busy"
        try:
            if is_base_ready(base_dir):
                return True, "ready"
            pfx = base_dir / "prefix"
            pfx.mkdir(parents=True, exist_ok=True)
            env = {
                "WINEPREFIX": str(pfx),
                "WINEARCH": "win32" if arch == "win32" else "win64",
                "WINEDEBUG": "-all",
                "WINEDLLOVERRIDES": "mscoree,mshtml=",
            }
            cmd = (
                (list(bwrap_prefix) + ["--", wine_bin, "wineboot", "-i"])
                if bwrap_prefix
                else [wine_bin, "wineboot", "-i"]
            )
            if low_priority:
                cmd = build_low_priority_cmd(cmd)
            if run_fn is not None:
                code, out = run_fn(cmd, timeout=300, env=env)
            else:
                full_env = os.environ.copy()
                full_env.update(env)
                try:
                    proc = subprocess.run(
                        cmd, capture_output=True, text=True, timeout=300, check=False, env=full_env
                    )
                    code, out = proc.returncode, (proc.stdout or "") + (proc.stderr or "")
                except (OSError, subprocess.SubprocessError) as exc:
                    code, out = 1, str(exc)
            if code != 0 and not (pfx / "system.reg").is_file():
                return False, out.strip()[-200:] or f"wineboot failed (exit {code})"
            ws_bin = shutil.which("wineserver")
            if ws_bin and run_fn is None:
                full_env = os.environ.copy()
                full_env.update(env)
                try:
                    subprocess.run([ws_bin, "-w"], capture_output=True, timeout=30, check=False, env=full_env)
                except (OSError, subprocess.SubprocessError):
                    pass
            _write_json_atomic(
                base_dir / "meta.json",
                {
                    "arch": "win32" if arch == "win32" else "win64",
                    "wine_version": wine_version,
                    "ready": True,
                    "created_at": time.time(),
                },
            )
            return True, "initialized"
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def probe_bwrap_overlay(bwrap_bin: str | None, probe_root: Path) -> bool:
    """Return True if bubblewrap supports unprivileged --overlay on probe_root."""
    if not bwrap_bin:
        return False
    probe_root.mkdir(parents=True, exist_ok=True)
    try:
        dev = os.stat(probe_root).st_dev
    except OSError:
        return False
    if dev in _OVERLAY_DEV_CACHE:
        return _OVERLAY_DEV_CACHE[dev]
    ok = False
    td = Path(tempfile.mkdtemp(prefix=".sios_ovl_probe_", dir=str(probe_root)))
    try:
        for sub in ("lower", "upper", "work", "merged"):
            (td / sub).mkdir()
        (td / "lower" / "ok").write_text("1", encoding="utf-8")
        cmd = [
            bwrap_bin,
            "--unshare-user",
            "--ro-bind", "/", "/",
            "--bind", str(td), str(td),
            "--overlay-src", str(td / "lower"),
            "--overlay", str(td / "upper"), str(td / "work"), str(td / "merged"),
            "--", "true",
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=15, check=False)
        ok = proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    finally:
        shutil.rmtree(td, ignore_errors=True)
    _OVERLAY_DEV_CACHE[dev] = ok
    return ok


def probe_reflink(base_prefix: Path, managed: Path) -> bool:
    """Return True if cp --reflink=always works between base_prefix and managed."""
    managed.mkdir(parents=True, exist_ok=True)
    try:
        dev = os.stat(managed).st_dev
        if os.stat(base_prefix).st_dev != dev:
            return False
    except OSError:
        return False
    if dev in _REFLINK_DEV_CACHE:
        return _REFLINK_DEV_CACHE[dev]
    ok = False
    src = managed / f".sios_reflink_src_{os.getpid()}"
    dst = managed / f".sios_reflink_dst_{os.getpid()}"
    try:
        src.write_bytes(b"sios-reflink-probe")
        proc = subprocess.run(["cp", "--reflink=always", str(src), str(dst)], capture_output=True, timeout=10, check=False)
        ok = proc.returncode == 0 and dst.is_file()
    except (OSError, subprocess.SubprocessError):
        ok = False
    finally:
        src.unlink(missing_ok=True)
        dst.unlink(missing_ok=True)
    _REFLINK_DEV_CACHE[dev] = ok
    return ok


def _default_reflink_copy(base_prefix: Path, app_prefix: Path) -> bool:
    app_prefix.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(
            ["cp", "--reflink=always", "-a", f"{base_prefix}/.", str(app_prefix)],
            capture_output=True,
            timeout=120,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def probe_hardlink(base_prefix: Path, managed: Path) -> bool:
    """Return True if hardlinks work between base_prefix and managed."""
    managed.mkdir(parents=True, exist_ok=True)
    try:
        dev = os.stat(managed).st_dev
        if os.stat(base_prefix).st_dev != dev:
            return False
    except OSError:
        return False
    if dev in _HARDLINK_DEV_CACHE:
        return _HARDLINK_DEV_CACHE[dev]
    ok = False
    src = managed / f".sios_hl_src_{os.getpid()}"
    dst = managed / f".sios_hl_dst_{os.getpid()}"
    try:
        src.write_bytes(b"hl")
        os.link(src, dst)
        ok = os.stat(src).st_ino == os.stat(dst).st_ino
    except OSError:
        ok = False
    finally:
        src.unlink(missing_ok=True)
        dst.unlink(missing_ok=True)
    _HARDLINK_DEV_CACHE[dev] = ok
    return ok


def _is_immutable_wine_rel(rel_posix: str) -> bool:
    low = rel_posix.lower()
    if any(low.endswith(ext) for ext in _MUTABLE_EXTS):
        return False
    return any(low.startswith(pref) for pref in _IMMUTABLE_PREFIXES)


def _build_hardlink_farm(base_prefix: Path, app_prefix: Path) -> None:
    """Hardlink immutable system files (0444) and copy mutable registry/user files."""
    app_prefix.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(base_prefix, followlinks=False):
        rel_dir = Path(root).relative_to(base_prefix)
        dst_dir = app_prefix / rel_dir
        dst_dir.mkdir(parents=True, exist_ok=True)
        for dname in dirs:
            src_sub = Path(root) / dname
            dst_sub = dst_dir / dname
            if src_sub.is_symlink():
                if not dst_sub.exists() and not dst_sub.is_symlink():
                    os.symlink(os.readlink(src_sub), dst_sub)
        for fname in files:
            src_f = Path(root) / fname
            dst_f = dst_dir / fname
            if src_f.is_symlink():
                if not dst_f.exists() and not dst_f.is_symlink():
                    os.symlink(os.readlink(src_f), dst_f)
                continue
            rel_posix = (rel_dir / fname).as_posix()
            if _is_immutable_wine_rel(rel_posix):
                try:
                    os.chmod(src_f, 0o444)
                except OSError:
                    pass
                try:
                    os.link(src_f, dst_f)
                    continue
                except OSError:
                    pass
            shutil.copy2(src_f, dst_f)
            try:
                cur = stat.S_IMODE(os.stat(dst_f).st_mode)
                os.chmod(dst_f, cur | 0o200)
            except OSError:
                pass


def prepare_app_space(
    managed: Path,
    base_dir: Path,
    *,
    arch: str = "win64",
    bwrap_bin: str | None = None,
    probes: CoWProbes | None = None,
) -> SpaceInfo:
    """Prepare or load a lightweight per-app Wine space backed by base_dir."""
    base_prefix = base_dir / "prefix"
    app_prefix = managed / "prefix"
    meta_path = managed / "space.json"

    if app_prefix.is_dir() and not meta_path.is_file():
        return SpaceInfo(
            managed=managed, prefix=app_prefix, base_dir=base_dir,
            base_prefix=base_prefix, mode="legacy", arch=arch,
        )

    if meta_path.is_file():
        try:
            saved = json.loads(meta_path.read_text(encoding="utf-8"))
            mode = str(saved.get("mode") or "copy")
            if mode == "overlay":
                for sub in ("upper", "work", "prefix"):
                    (managed / sub).mkdir(parents=True, exist_ok=True)
                return SpaceInfo(
                    managed=managed, prefix=app_prefix, base_dir=base_dir,
                    base_prefix=base_prefix, mode="overlay",
                    arch=str(saved.get("arch") or arch),
                    upper=managed / "upper", work=managed / "work",
                )
            app_prefix.mkdir(parents=True, exist_ok=True)
            return SpaceInfo(
                managed=managed, prefix=app_prefix, base_dir=base_dir,
                base_prefix=base_prefix, mode=mode, arch=str(saved.get("arch") or arch),
            )
        except (OSError, ValueError):
            pass

    managed.mkdir(parents=True, exist_ok=True)
    p = probes or CoWProbes()
    ovl_check = p.overlay_ok or probe_bwrap_overlay
    ref_check = p.reflink_ok or probe_reflink
    ref_copy = p.reflink_copy or _default_reflink_copy
    hl_check = p.hardlink_ok or probe_hardlink

    mode = "copy"
    upper: Path | None = None
    work: Path | None = None
    if ovl_check(bwrap_bin, managed):
        mode = "overlay"
        upper = managed / "upper"
        work = managed / "work"
        for sub in (upper, work, app_prefix):
            sub.mkdir(parents=True, exist_ok=True)
    elif base_prefix.is_dir() and ref_check(base_prefix, managed) and ref_copy(base_prefix, app_prefix):
        mode = "reflink"
    elif base_prefix.is_dir() and hl_check(base_prefix, managed):
        mode = "hardlink"
        _build_hardlink_farm(base_prefix, app_prefix)
    else:
        mode = "copy"
        if base_prefix.is_dir():
            shutil.copytree(base_prefix, app_prefix, symlinks=True, dirs_exist_ok=True)
        else:
            app_prefix.mkdir(parents=True, exist_ok=True)

    _write_json_atomic(
        meta_path,
        {
            "version": 1,
            "mode": mode,
            "arch": arch,
            "base_id": base_dir.name,
            "created_at": time.time(),
        },
    )
    return SpaceInfo(
        managed=managed, prefix=app_prefix, base_dir=base_dir,
        base_prefix=base_prefix, mode=mode, arch=arch, upper=upper, work=work,
    )


def overlay_bwrap_args(info: SpaceInfo) -> list[str]:
    """Return bubblewrap arguments to mount the CoW overlay for info, if applicable."""
    if info.mode != "overlay" or info.upper is None or info.work is None:
        return []
    return [
        "--overlay-src", str(info.base_prefix),
        "--overlay", str(info.upper), str(info.work), str(info.prefix),
    ]


def measure_space_unique_bytes(managed: Path, base_prefix: Path | None = None) -> int:
    """Measure unique disk bytes owned by managed (excluding hardlinks shared with base)."""
    base_inodes: set[tuple[int, int]] = set()
    if base_prefix is not None and base_prefix.is_dir():
        for root, _dirs, files in os.walk(base_prefix, followlinks=False):
            for fname in files:
                try:
                    st = os.lstat(Path(root) / fname)
                    if stat.S_ISREG(st.st_mode):
                        base_inodes.add((st.st_dev, st.st_ino))
                except OSError:
                    pass
    seen: set[tuple[int, int]] = set()
    total = 0
    if not managed.is_dir():
        return 0
    for root, _dirs, files in os.walk(managed, followlinks=False):
        for fname in files:
            try:
                st = os.lstat(Path(root) / fname)
                if not stat.S_ISREG(st.st_mode):
                    continue
                key = (st.st_dev, st.st_ino)
                if key in base_inodes or key in seen:
                    continue
                seen.add(key)
                total += st.st_size
            except OSError:
                pass
    return total


def should_prewarm_wine_base(
    home: Path,
    *,
    arch: str = "win64",
    wine_version: str = "wine",
    reading: Any | None = None,
    mode: str | None = None,
    wine_available: bool | None = None,
) -> tuple[bool, str]:
    """Decide whether background pre-warming of the Wine base prefix is allowed now."""
    if os.environ.get("SIOS_WINE_PREWARM", "").strip().lower() in {"0", "off", "false", "no"}:
        return False, "pre-warm disabled by SIOS_WINE_PREWARM"
    if wine_available is None:
        wine_available = bool(shutil.which("wine") or shutil.which("wine64"))
    if not wine_available:
        return False, "Wine is not installed"
    bdir = base_prefix_dir(home, arch=arch, wine_version=wine_version)
    if is_base_ready(bdir):
        return False, "base prefix already ready"

    from sios.comfort.budget import compute, get_mode
    from sios.comfort.sensors import sample

    cur_reading = reading if reading is not None else sample()
    cur_mode = mode if mode is not None else get_mode(home)
    if cur_reading.on_battery and cur_reading.battery_percent is not None and cur_reading.battery_percent < 20:
        return False, "paused: battery is low"
    weak_tier = int(cur_reading.cores or 1) <= 2 or float(cur_reading.mem_total_mb or 0) < 4096
    if weak_tier and cur_reading.user_active:
        return False, "paused: weak hardware tier while user is active"
    budget = compute(cur_reading, cur_mode)
    if not budget.background_allowed:
        return False, "paused by comfort budget: " + (", ".join(budget.reasons) or "system busy")
    return True, "idle and comfortable"


def prewarm_wine_base_async(
    home: Path,
    *,
    arch: str = "win64",
    wine_bin: str | None = None,
    reading: Any | None = None,
    mode: str | None = None,
) -> bool:
    """Start a low-priority background thread to pre-warm the Wine base prefix if allowed."""
    resolved_wine = wine_bin or shutil.which("wine") or shutil.which("wine64")
    if not resolved_wine:
        return False
    ver = detect_wine_version(resolved_wine)
    ok, _why = should_prewarm_wine_base(
        home, arch=arch, wine_version=ver, reading=reading, mode=mode, wine_available=True,
    )
    if not ok:
        return False
    bdir = base_prefix_dir(home, arch=arch, wine_version=ver)
    key = str(bdir)
    with _PREWARM_LOCK:
        if key in _PREWARM_ACTIVE:
            return False
        _PREWARM_ACTIVE.add(key)

    def _worker() -> None:
        try:
            ensure_base_prefix(
                bdir, arch=arch, wine_version=ver, wine_bin=resolved_wine,
                low_priority=True, nonblocking=True,
            )
        finally:
            with _PREWARM_LOCK:
                _PREWARM_ACTIVE.discard(key)

    t = threading.Thread(target=_worker, name=f"sios-wine-prewarm-{arch}", daemon=True)
    t.start()
    return True
