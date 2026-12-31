"""Optional add-on packs (Upgrade 126, ADR 0199).

Wine is not shipped inside the lean ISO. Optional add-on packs are published
next to the ISO as release assets and listed in sios-addons.json with SHA-256:

- "wine-support": the wine64 core, a tar of the Wine .deb packages missing from
  the base system. Fetched in the background after install.
- "wine32": a tar of wine32 and its i386 .deb packages. Fetched only when a
  32-bit Windows program is opened.

The prepared base prefix is not downloaded: it is initialised locally in the
background (about 12-14 s) because the compressed base was ~332 MiB.

SiOS downloads packs only when Connected mode is on, the PC is online,
"Let SiOS install and set up apps for me" is on, and the comfort, weak-tier and
battery guards allow it (background), or after the user confirmed opening a
Windows program (foreground). Downloads are verified against the manifest
SHA-256 and fail closed. Packages are extracted with dpkg-deb -x into
$SIOS_HOME/addons/wine-support/root and used read-only through a bubblewrap
overlay, so nothing is installed system-wide and no root is needed.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import urllib.request
from pathlib import Path
from typing import Any, Callable

ADDON_NAME = "wine-support"
WINE32_PACK = "wine32"
MANIFEST_NAME = "sios-addons.json"
DEFAULT_RELEASE_BASE = "https://github.com/sgrwebsolutions/SiOS-core/releases/download"
MAX_PACK_BYTES = 1500 * 1024 * 1024
MAX_EXTRACT_BYTES = 6 * 1024 * 1024 * 1024


def addon_dir(home: Path) -> Path:
    return Path(home) / "addons" / ADDON_NAME


def addon_root(home: Path) -> Path:
    return addon_dir(home) / "root"


def addon_installed(home: Path) -> bool:
    root = addon_root(home)
    marker = addon_dir(home) / "installed.json"
    return marker.is_file() and (root / "usr" / "lib" / "wine").is_dir()


def addon_wine_bin(home: Path) -> str | None:
    root = addon_root(home)
    for rel in ("usr/bin/wine", "usr/lib/wine/wine64"):
        p = root / rel
        if p.is_file():
            return str(p)
    return None


def addon_wine32_available(home: Path) -> bool:
    root = addon_root(home)
    return (root / "usr/lib/i386-linux-gnu/wine/i386-windows").is_dir() or (root / "usr/lib/wine/wine").is_file()


def addon_base_root(home: Path) -> Path:
    return addon_dir(home) / "wine-base"


def addon_wine_version(home: Path) -> str:
    """Wine version recorded from the libwine .deb in the core pack."""
    try:
        meta = json.loads((addon_dir(home) / "installed.json").read_text(encoding="utf-8"))
        return str(meta.get("wine_version") or "")
    except (OSError, ValueError):
        return ""


def release_base_url() -> str:
    override = os.environ.get("SIOS_ADDON_BASE_URL", "").strip()
    if override:
        return override.rstrip("/")
    from sios import __version__

    return f"{DEFAULT_RELEASE_BASE}/v{__version__}-beta"


def parse_addon_manifest(data: bytes | str) -> dict[str, Any]:
    obj = json.loads(data)
    if not isinstance(obj, dict) or not isinstance(obj.get("packs"), list):
        raise ValueError("invalid add-on manifest")
    return obj


def find_pack(manifest: dict[str, Any], name: str) -> dict[str, Any] | None:
    for pack in manifest.get("packs", []):
        if isinstance(pack, dict) and pack.get("name") == name:
            fname = str(pack.get("file") or "")
            digest = str(pack.get("sha256") or "")
            if "/" in fname or fname.startswith(".") or len(digest) != 64:
                return None
            return pack
    return None


def _download(url: str, dest: Path, limit: int) -> None:
    local_http = url.startswith("http://127.0.0.1:") or url.startswith("http://localhost:") or url.startswith("http://10.0.2.2:")
    if not (url.startswith("https://") or local_http):
        raise ValueError("add-on downloads must use https")
    req = urllib.request.Request(url, headers={"User-Agent": "SiOS-addon"})
    total = 0
    with urllib.request.urlopen(req, timeout=60) as resp, dest.open("wb") as fh:
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ValueError("add-on download exceeds size limit")
            fh.write(chunk)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_pack(name: str, *, base_url: str | None = None, dest_dir: Path) -> dict[str, Any]:
    """Download manifest + pack and verify SHA-256. Fail closed: bad files are removed."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    base = (base_url or release_base_url()).rstrip("/")
    part: Path | None = None
    try:
        mpath = dest_dir / MANIFEST_NAME
        _download(f"{base}/{MANIFEST_NAME}", mpath, 1024 * 1024)
        manifest = parse_addon_manifest(mpath.read_bytes())
        pack = find_pack(manifest, name)
        if not pack:
            return {"ok": False, "reason": "pack not listed in manifest"}
        fname = str(pack["file"])
        part = dest_dir / (fname + ".part")
        final = dest_dir / fname
        _download(f"{base}/{fname}", part, MAX_PACK_BYTES)
        got = _sha256(part)
        if got != str(pack["sha256"]).lower():
            return {"ok": False, "reason": "SHA-256 mismatch; download discarded"}
        os.replace(part, final)
        return {"ok": True, "path": str(final), "sha256": str(pack["sha256"]), "pack": pack}
    except Exception as exc:  # network, parse, IO
        return {"ok": False, "reason": str(exc)[:200]}
    finally:
        if part is not None:
            part.unlink(missing_ok=True)


def _safe_members(tf: tarfile.TarFile, dest: Path) -> list[tarfile.TarInfo]:
    members = []
    total = 0
    dest_r = dest.resolve()
    for m in tf.getmembers():
        name = m.name
        if name.startswith("/") or ".." in Path(name).parts:
            raise ValueError(f"unsafe path in add-on pack: {name}")
        if m.islnk():
            raise ValueError("hardlinks not allowed in add-on pack")
        if m.issym():
            target = Path(m.linkname)
            if not target.is_absolute():
                resolved = (dest_r / Path(name).parent / target).resolve()
                if not str(resolved).startswith(str(dest_r)):
                    raise ValueError(f"unsafe symlink in add-on pack: {name}")
        if not (m.isfile() or m.isdir() or m.issym()):
            raise ValueError(f"unsupported entry in add-on pack: {name}")
        total += max(0, m.size)
        if total > MAX_EXTRACT_BYTES:
            raise ValueError("add-on pack too large to extract")
        members.append(m)
    return members


def _extract_debs(deb_dir: Path, root: Path) -> str:
    """Extract .deb packages into root with dpkg-deb -x. Returns the libwine version."""
    dpkg_deb = shutil.which("dpkg-deb") or "/usr/bin/dpkg-deb"
    version = ""
    debs = sorted(deb_dir.glob("*.deb"))
    if not debs:
        raise ValueError("pack contains no .deb packages")
    root.mkdir(parents=True, exist_ok=True)
    for deb in debs:
        proc = subprocess.run([dpkg_deb, "-x", str(deb), str(root)], capture_output=True, text=True, timeout=600, check=False)
        if proc.returncode != 0:
            raise ValueError(f"could not extract {deb.name}: {(proc.stderr or '').strip()[:120]}")
        if deb.name.startswith("libwine_") and not version:
            fields = subprocess.run([dpkg_deb, "-f", str(deb), "Version"], capture_output=True, text=True, check=False)
            version = fields.stdout.strip()
    _fix_wine_links(root)
    return version


_WINE_WRAPPER = """#!/bin/sh
# Debian's wine launcher, reproduced for the add-on tree (ADR 0199).
# Calling /usr/lib/wine/wine64 through a /usr/bin/wine symlink fails with
# "could not exec the wine loader"; the launcher sets WINELOADER instead.
wine32=/usr/lib/wine/wine
wine64=/usr/lib/wine/wine64
if [ -x "$wine32" ]; then
    wine=$wine32
elif [ -x "$wine64" ]; then
    wine=$wine64
    if [ -z "$WINELOADER" ]; then
        export WINELOADER=$wine64
    fi
else
    echo "error: unable to find wine executable." >&2
    exit 1
fi
exec "$wine" "$@"
"""


def _fix_wine_links(root: Path) -> None:
    bindir = root / "usr" / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    wine = bindir / "wine"
    stable = bindir / "wine-stable"
    if stable.exists() or stable.is_symlink():
        if wine.is_symlink() and os.readlink(wine) in ("../lib/wine/wine64", "wine-stable"):
            wine.unlink()
        if not wine.exists() and not wine.is_symlink():
            wine.symlink_to("wine-stable")
    elif (root / "usr/lib/wine/wine64").exists():
        if wine.is_symlink() or wine.exists():
            # Replace a direct symlink to the loader; keep an existing launcher script.
            if wine.is_symlink():
                wine.unlink()
            elif wine.is_file() and wine.read_bytes()[:2] == b"#!":
                _install_zlib_builtins(root)
                return
            else:
                wine.unlink()
        wine.write_text(_WINE_WRAPPER, encoding="utf-8")
        wine.chmod(0o755)
    _install_zlib_builtins(root)


def _wine_builtin_dll(src: Path, dest: Path) -> None:
    """Same transform as Debian libwine postinst: mark the mingw DLL as a Wine builtin."""
    data = src.read_bytes()
    if len(data) < 97:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data[:64] + b"Wine builtin DLL" + b"\0" * 16 + data[96:])


def _install_zlib_builtins(root: Path) -> None:
    """dpkg-deb -x skips maintainer scripts, and libwine's postinst copies zlib1.dll
    from libz-mingw-w64 into the Wine DLL directories. Without it user32 fails to load.
    """
    for mingw_arch, wine_arch in (("i686", "i386"), ("x86_64", "x86_64")):
        src = root / "usr" / f"{mingw_arch}-w64-mingw32" / "lib" / "zlib1.dll"
        if not src.is_file():
            continue
        for libdir in ("x86_64-linux-gnu", "i386-linux-gnu"):
            wine_lib = root / "usr" / "lib" / libdir / "wine"
            if not wine_lib.is_dir():
                continue
            dest_dir = wine_lib / f"{wine_arch}-windows"
            _wine_builtin_dll(src, dest_dir / "zlib1.dll")


def _unpack_into(pack_path: Path, root: Path) -> str:
    """Unpack a verified pack (deb-tar or extracted-tree tar) into root."""
    tmp = root.parent / (root.name + f".unpack.{os.getpid()}")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(pack_path, "r:*") as tf:
            members = _safe_members(tf, tmp)
            tf.extractall(tmp, members=members, filter="tar")
        if (tmp / "debs").is_dir():
            return _extract_debs(tmp / "debs", root)
        if (tmp / "root").is_dir():
            shutil.copytree(tmp / "root", root, symlinks=True, dirs_exist_ok=True)
            if (tmp / "wine-base").is_dir():
                shutil.copytree(tmp / "wine-base", root.parent / "wine-base", symlinks=True, dirs_exist_ok=True)
            return ""
        raise ValueError("unrecognised add-on pack layout")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def install_pack(home: Path, pack_path: Path) -> tuple[bool, str]:
    """Install a verified core pack into $SIOS_HOME/addons/wine-support atomically."""
    target = addon_dir(home)
    tmp = target.with_name(target.name + f".extracting.{os.getpid()}")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        version = _unpack_into(Path(pack_path), tmp / "root")
        if not (tmp / "root" / "usr" / "lib" / "wine").is_dir():
            return False, "pack does not contain Wine"
        (tmp / "installed.json").write_text(json.dumps({
            "name": ADDON_NAME, "sha256": _sha256(Path(pack_path)), "wine_version": _wine_tag(version),
        }) + "\n")
        target.parent.mkdir(parents=True, exist_ok=True)
        old = target.with_name(target.name + ".old")
        if target.exists():
            os.replace(target, old)
        os.replace(tmp, target)
        shutil.rmtree(old, ignore_errors=True)
        return True, "installed"
    except Exception as exc:
        return False, str(exc)[:200]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _wine_tag(version: str) -> str:
    # Debian version "10.0~repack-6" -> "wine-10.0" (same tag detect_wine_version reports).
    core = version.split("~")[0].split("-")[0]
    return f"wine-{core}" if core else ""


def install_wine32_pack(home: Path, pack_path: Path) -> tuple[bool, str]:
    """Add the verified wine32 pack to the installed core add-on."""
    if not addon_installed(home):
        return False, "core Windows support add-on is not installed"
    root = addon_root(home)
    try:
        _unpack_into(Path(pack_path), root)
    except Exception as exc:
        return False, str(exc)[:200]
    if not addon_wine32_available(home):
        return False, "wine32 pack did not provide 32-bit Wine"
    (addon_dir(home) / "wine32.json").write_text(json.dumps({"sha256": _sha256(Path(pack_path))}) + "\n")
    return True, "installed"


def addon_bwrap_args(home: Path) -> list[str]:
    """Read-only overlay of the extracted add-on over /usr inside the sandbox."""
    if not addon_installed(home):
        return []
    root = addon_root(home)
    try:
        _fix_wine_links(root)
    except OSError:
        pass
    src = root / "usr"
    return ["--overlay-src", "/usr", "--overlay-src", str(src), "--ro-overlay", "/usr"]


def _connected_default() -> bool:
    try:
        from sios.modes import current_mode

        return current_mode() == "connected"
    except Exception:
        return False


def should_fetch_addon(
    home: Path,
    *,
    connected: Callable[[], bool] | None = None,
    online: Callable[[], bool] | None = None,
    permission: Callable[[], bool] | None = None,
    reading: Any | None = None,
    mode: str | None = None,
    installed: Callable[[], bool] | None = None,
) -> tuple[bool, str]:
    """Decide whether the background add-on download is allowed right now."""
    if (installed or (lambda: addon_installed(home) or bool(shutil.which("wine"))))():
        return False, "Windows app support already available"
    if not (connected or _connected_default)():
        return False, "Local mode: SiOS does not download add-ons in the background"
    if online is not None:
        is_on = online()
    else:
        from sios.opener.reliability import is_offline

        is_on = not is_offline()
    if not is_on:
        return False, "offline: add-on download postponed"
    if permission is not None:
        allowed = permission()
    else:
        from sios.opener.wine_ready import _permission_default

        allowed = _permission_default()
    if not allowed:
        return False, "'Let SiOS install and set up apps for me' is turned off"
    from sios.opener.wine_ready import _comfort_allows

    return _comfort_allows(reading, mode, Path(home))


def addon_unavailable_message(*, reason: str) -> str:
    if reason == "offline":
        return (
            "This is a Windows program, and Windows app support isn't on this PC yet. "
            "This PC is offline, so I can't download it now. Nothing was run. "
            "Next step: connect to the internet and I'll fetch it later, or ask me to try again."
        )
    if reason == "local_mode":
        return (
            "This is a Windows program, and Windows app support isn't on this PC yet. "
            "Local mode is on, so I don't download add-ons. Nothing was run. "
            "Next step: switch to Connected mode, or add the Windows support add-on from the USB stick."
        )
    if reason == "permission_off":
        return (
            "This is a Windows program, and Windows app support isn't on this PC yet. "
            "'Let SiOS install and set up apps for me' is turned off, so nothing was downloaded. "
            "Next step: turn that on in Control Center and open the file again."
        )
    return "Windows app support isn't available yet. Nothing was run."


def _addon_base_bwrap(home: Path, bdir: Path) -> list[str] | None:
    """Minimal sandbox for local base initialisation with the add-on overlaid."""
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return None
    args = [bwrap, "--ro-bind", "/", "/"] + addon_bwrap_args(home) + ["--dev", "/dev", "--proc", "/proc"]
    for hidden in ("/home", "/root", "/tmp", "/workspace"):
        if Path(hidden).is_dir() and not Path(hidden).is_symlink():
            args += ["--tmpfs", hidden]
    # Wine's wineserver creates $XDG_RUNTIME_DIR/wine. On the installed desktop
    # that is /run/user/<uid>, which is read-only inside this sandbox unless we
    # give it a private writable tmpfs (same rule as the app launcher).
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    rt = Path(runtime)
    if rt == Path(f"/run/user/{os.getuid()}") and rt.is_dir() and not rt.is_symlink():
        args += ["--perms", "0700", "--tmpfs", str(rt)]
    args += ["--bind", str(bdir), str(bdir), "--unshare-user", "--unshare-pid", "--die-with-parent",
             "--setenv", "HOME", str(bdir), "--chdir", str(bdir)]
    return args


def _init_base_in_sandbox(home: Path, bdir: Path, arch: str, wine_version: str) -> tuple[bool, str]:
    """Run wineboot inside the add-on sandbox and wait for wineserver there.

    The sandbox has its own PID namespace, so its wineserver dies when the
    sandbox exits. Waiting for it inside the sandbox lets it save system.reg.
    """
    import time

    from sios.opener import wine_spaces as ws

    bwrap = _addon_base_bwrap(home, bdir)
    if not bwrap:
        return False, "bubblewrap not available"
    pfx = bdir / "prefix"
    pfx.mkdir(parents=True, exist_ok=True)
    lock_path = bdir.with_name(bdir.name + ".lock")
    code = (
        "import subprocess\n"
        "subprocess.run(['/usr/bin/wine', 'wineboot', '-i'])\n"
        "subprocess.run(['/usr/lib/wine/wineserver64', '-w'])\n"
    )
    env = dict(os.environ, WINEPREFIX=str(pfx), WINEARCH="win32" if arch == "win32" else "win64",
               WINEDEBUG="-all", WINEDLLOVERRIDES="mscoree,mshtml=")
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            try:
                proc = subprocess.run(bwrap + ["--", "/usr/bin/python3", "-c", code], env=env,
                                      capture_output=True, text=True, timeout=600, check=False)
            except (OSError, subprocess.SubprocessError) as exc:
                return False, str(exc)[:200]
            for _ in range(30):
                if (pfx / "system.reg").is_file():
                    break
                time.sleep(1)
            if not (pfx / "system.reg").is_file():
                return False, (proc.stderr or "").strip()[-200:] or "base prefix was not created"
            ws._write_json_atomic(bdir / "meta.json", {
                "arch": "win32" if arch == "win32" else "win64",
                "wine_version": wine_version, "ready": True, "created_at": time.time(),
            })
            return True, "initialized"
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def init_addon_bases(home: Path, *, arches: tuple[str, ...] = ("win64",)) -> dict[str, Any]:
    """Initialise shared base prefixes locally with the add-on Wine (no base download)."""
    from sios.opener import wine_spaces as ws

    home = Path(home)
    ver = addon_wine_version(home) or "wine"
    out: dict[str, Any] = {}
    for arch in arches:
        bdir = ws.base_prefix_dir(home, arch=arch, wine_version=ver)
        if ws.is_base_ready(bdir):
            out[arch] = "ready"
            continue
        if bdir.exists() and not (bdir / "prefix" / "system.reg").is_file():
            shutil.rmtree(bdir, ignore_errors=True)  # incomplete base from an interrupted init
        ok, why = _init_base_in_sandbox(home, bdir, arch, ver)
        out[arch] = "ready" if ok else f"failed: {why}"
    return out


def fetch_and_install(home: Path, *, base_url: str | None = None) -> tuple[bool, str]:
    from sios.opener import wine_ready as wr

    home = Path(home)
    wr.write_windows_support_state(home, phase="downloading", percent=5)
    dl = home / "addons" / "downloads"
    res = fetch_pack(ADDON_NAME, base_url=base_url, dest_dir=dl)
    if not res.get("ok"):
        wr.write_windows_support_state(home, phase="failed", percent=0, detail=str(res.get("reason")))
        return False, str(res.get("reason"))
    wr.write_windows_support_state(home, phase="installing", percent=60)
    ok, why = install_pack(home, Path(str(res["path"])))
    Path(str(res["path"])).unlink(missing_ok=True)
    if not ok:
        wr.write_windows_support_state(home, phase="failed", percent=60, detail=why)
        return False, why
    wr.write_windows_support_state(home, phase="preparing_base", percent=80)
    if addon_base_root(home).is_dir():
        seed_addon_bases(home)
        base_ok = True
        base_why = "seeded"
    else:
        bases = init_addon_bases(home, arches=("win64",))
        base_ok = bases.get("win64") == "ready"
        base_why = str(bases.get("win64") or "base prefix was not created")
    if not base_ok:
        wr.write_windows_support_state(home, phase="failed", percent=80, detail=base_why[:200])
        return False, base_why
    wr.write_windows_support_state(home, phase="ready", percent=100)
    return True, "ready"


def fetch_and_install_wine32(home: Path, *, base_url: str | None = None) -> tuple[bool, str]:
    """Fetch, verify and install the wine32 pack, then prepare the win32 base locally."""
    home = Path(home)
    if addon_wine32_available(home):
        return True, "ready"
    dl = home / "addons" / "downloads"
    res = fetch_pack(WINE32_PACK, base_url=base_url, dest_dir=dl)
    if not res.get("ok"):
        return False, str(res.get("reason"))
    ok, why = install_wine32_pack(home, Path(str(res["path"])))
    Path(str(res["path"])).unlink(missing_ok=True)
    if not ok:
        return False, why
    init_addon_bases(home, arches=("win32",))
    return True, "ready"


def seed_addon_bases(home: Path) -> None:
    from sios.opener import wine_ready as wr
    from sios.opener import wine_spaces as ws

    root = addon_base_root(home)
    if not root.is_dir():
        return
    ver = addon_wine_version(home) or "wine"
    for arch in ("win64", "win32"):
        wr.seed_base_from_shipped(home, arch=arch, wine_version=ver, shipped_root=root)
