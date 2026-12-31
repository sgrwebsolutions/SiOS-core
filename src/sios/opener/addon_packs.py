"""Optional add-on packs (Upgrade 126, ADR 0199).

Wine is not shipped inside the lean ISO. Instead an optional "wine-support"
add-on pack (the Wine .deb dependency closure extracted for unprivileged use,
plus sanitized prepared base prefixes) is published next to the ISO as a
release asset and listed in sios-addons.json with SHA-256.

SiOS downloads the pack in the background only when Connected mode is on, the
PC is online, "Let SiOS install and set up apps for me" is on, and the comfort,
weak-tier and battery guards allow it. Downloads are verified against the
manifest SHA-256 and fail closed. The extracted tree is used read-only through
a bubblewrap overlay, so nothing is installed system-wide and no root is needed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tarfile
import urllib.request
from pathlib import Path
from typing import Any, Callable

ADDON_NAME = "wine-support"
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
    local_http = url.startswith("http://127.0.0.1:") or url.startswith("http://localhost:")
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
        try:
            _download(f"{base}/{fname}", part, MAX_PACK_BYTES)
            got = _sha256(part)
            if got != str(pack["sha256"]).lower():
                return {"ok": False, "reason": "SHA-256 mismatch; download discarded"}
            os.replace(part, final)
        finally:
            part.unlink(missing_ok=True)
        return {"ok": True, "path": str(final), "sha256": str(pack["sha256"]), "pack": pack}
    except Exception as exc:  # network, parse, IO
        return {"ok": False, "reason": str(exc)[:200]}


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


def install_pack(home: Path, pack_path: Path) -> tuple[bool, str]:
    """Extract a verified pack into $SIOS_HOME/addons/wine-support atomically."""
    target = addon_dir(home)
    tmp = target.with_name(target.name + f".extracting.{os.getpid()}")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(pack_path, "r:*") as tf:
            members = _safe_members(tf, tmp)
            tf.extractall(tmp, members=members)
        if not (tmp / "root" / "usr" / "lib" / "wine").is_dir():
            return False, "pack does not contain Wine"
        (tmp / "installed.json").write_text(json.dumps({"name": ADDON_NAME, "sha256": _sha256(Path(pack_path))}) + "\n")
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


def addon_bwrap_args(home: Path) -> list[str]:
    """Read-only overlay of the extracted add-on over /usr inside the sandbox."""
    if not addon_installed(home):
        return []
    src = addon_root(home) / "usr"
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
    if not ok:
        wr.write_windows_support_state(home, phase="failed", percent=60, detail=why)
        return False, why
    Path(str(res["path"])).unlink(missing_ok=True)
    wr.write_windows_support_state(home, phase="preparing_base", percent=80)
    seed_addon_bases(home)
    wr.write_windows_support_state(home, phase="ready", percent=100)
    return True, "ready"


def seed_addon_bases(home: Path) -> None:
    from sios.opener import wine_ready as wr
    from sios.opener import wine_spaces as ws

    root = addon_base_root(home)
    if not root.is_dir():
        return
    wine = addon_wine_bin(home)
    ver = "wine"
    meta = root / "win64" / "meta.json"
    try:
        ver = str(json.loads(meta.read_text(encoding="utf-8")).get("wine_version") or "wine")
    except (OSError, ValueError):
        pass
    if wine and ver == "wine":
        ver = ws.detect_wine_version(wine)
    for arch in ("win64", "win32"):
        wr.seed_base_from_shipped(home, arch=arch, wine_version=ver, shipped_root=root)
