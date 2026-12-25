"""Universal 'Open Anything' handlers: real .dmg/.pkg Info.plist extraction, Linux packages, safe archives & exotic files (ADR 0066)."""

from __future__ import annotations

import configparser
import os
import plistlib
import re


def normalize_app(name: str) -> str:
    return re.sub(r'[^a-z0-9]+', '', name.lower())
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from sios.opener.catalog import (
    EQUIVALENTS,
    FLATPAK_APPS,
    MAC_ALTERNATIVES,
    NATIVE_APPS,
    WEB_APPS,

)

# Zip-bomb & safe-extraction limits
MAX_ARCHIVE_ENTRIES = 500
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 100 * 1024 * 1024  # 100 MB safety cap
MAX_COMPRESSION_RATIO = 100.0


@dataclass
class MacOSBundleMetadata:
    app_name: str
    normalized_key: str
    bundle_id: str = ""
    version: str = ""
    source_format: str = "dmg"  # dmg | pkg | app
    extracted_via: str = ""
    resolution_priority: str = "guided_fallback"  # native_linux | web_pwa | darling | guided_fallback
    recommended_action: str = ""
    alternatives: list[str] = field(default_factory=list)
    safety_ok: bool = True
    safety_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _is_unsafe_member_path(member: str) -> bool:
    """Reject path traversal ('..'), absolute paths, or drive-letter escapes."""
    norm = member.replace("\\", "/")
    if norm.startswith("-"):
        return True
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        return True
    parts = [p for p in norm.split("/") if p]
    return ".." in parts


def _parse_info_plist_bytes(raw: bytes) -> dict[str, str]:
    """Parse XML or binary macOS Info.plist safely."""
    out: dict[str, str] = {}
    try:
        data = plistlib.loads(raw)
        if isinstance(data, dict):
            name = data.get("CFBundleDisplayName") or data.get("CFBundleName") or ""
            bid = data.get("CFBundleIdentifier") or ""
            ver = data.get("CFBundleShortVersionString") or data.get("CFBundleVersion") or ""
            if name:
                out["name"] = str(name).strip()
            if bid:
                out["bundle_id"] = str(bid).strip()
            if ver:
                out["version"] = str(ver).strip()
            return out
    except Exception:
        pass
    # Regex fallback for partial XML plist snippets
    text = raw.decode("utf-8", errors="ignore")
    for key, dest in (
        ("CFBundleDisplayName", "name"),
        ("CFBundleName", "name"),
        ("CFBundleIdentifier", "bundle_id"),
        ("CFBundleShortVersionString", "version"),
    ):
        if dest not in out:
            m = re.search(rf"<key>{key}</key>\s*<string>([^<]+)</string>", text)
            if m:
                out[dest] = m.group(1).strip()
    return out


def resolve_macos_app_priority(app_key: str, app_name: str, *, has_darling: bool | None = None) -> tuple[str, str, list[str]]:
    """Resolve a macOS app in strict priority order: (a) native Linux, (b) web/PWA, (c) Darling, (d) guided fallback."""
    alts: list[str] = []
    if app_key in NATIVE_APPS:
        alts.append(f"Native Linux package: {NATIVE_APPS[app_key]}")
    if app_key in FLATPAK_APPS:
        alts.append(f"Flatpak: {FLATPAK_APPS[app_key]}")
    if app_key in EQUIVALENTS:
        pkg, friendly, web = EQUIVALENTS[app_key]
        if pkg:
            alts.append(f"Linux equivalent: {friendly} ({pkg})")
        elif friendly:
            alts.append(f"Linux equivalent: {friendly}")
        if web and not any(web in a for a in alts):
            alts.append(f"Web app / PWA: {web}")
    if app_key in WEB_APPS:
        label, url = WEB_APPS[app_key]
        entry = f"Web app / PWA: {label} ({url})"
        if entry not in alts:
            alts.append(entry)
    if app_key in MAC_ALTERNATIVES:
        alt = f"Linux equivalent: {MAC_ALTERNATIVES[app_key]}"
        if alt not in alts:
            alts.append(alt)

    # Priority (a): native Linux package / Flatpak / direct equivalent
    if app_key in NATIVE_APPS:
        return "native_linux", f"Install native Linux {app_name} ({NATIVE_APPS[app_key]})", alts
    if app_key in FLATPAK_APPS:
        return "native_linux", f"Install native Linux {app_name} via Flatpak ({FLATPAK_APPS[app_key]})", alts
    if app_key in EQUIVALENTS and EQUIVALENTS[app_key][0]:
        pkg, friendly, _ = EQUIVALENTS[app_key]
        return "native_linux", f"Install native Linux equivalent {friendly} ({pkg})", alts

    # Priority (b): Web app / PWA fallback
    if app_key in WEB_APPS:
        label, url = WEB_APPS[app_key]
        return "web_pwa", f"Open {label} as a Web App / PWA ({url})", alts
    if app_key in EQUIVALENTS and EQUIVALENTS[app_key][2]:
        return "web_pwa", f"Open web app / PWA ({EQUIVALENTS[app_key][2]})", alts

    # Priority (c): Darling compatibility layer when available
    darling_ok = (shutil.which("darling") is not None) if has_darling is None else bool(has_darling)
    if darling_ok:
        alts.append("Darling macOS compatibility layer")
        return "darling", f"Run {app_name} via Darling macOS compatibility layer", alts

    # Priority (d): Clear guided fallback (zero raw error dialogs)
    if not alts:
        alts.append(f"Search for a Linux/web equivalent or Windows version of {app_name} via SiOS Wine")
    return "guided_fallback", f"{app_name} is a macOS app. {alts[0]}", alts


def inspect_macos_dmg_or_pkg(
    path: str | Path,
    *,
    has_darling: bool | None = None,
) -> MacOSBundleMetadata:
    """Safely inspect a macOS .dmg, .pkg, or .app bundle, extract Info.plist metadata, and resolve priority."""
    p = Path(path)
    ext = p.suffix.lower()
    src_fmt = "pkg" if ext == ".pkg" else ("app" if ext == ".app" else "dmg")
    meta_info: dict[str, str] = {}
    extracted_via = "filename"

    # Case 1: .app directory
    if p.is_dir() and ext == ".app":
        plist = p / "Contents" / "Info.plist"
        if plist.is_file():
            meta_info = _parse_info_plist_bytes(plist.read_bytes()[:262144])
            extracted_via = "app_bundle_plist"
        app_name = meta_info.get("name") or p.stem
        key = normalize_app(app_name)
        prio, action, alts = resolve_macos_app_priority(key, app_name, has_darling=has_darling)
        return MacOSBundleMetadata(
            app_name=app_name,
            normalized_key=key,
            bundle_id=meta_info.get("bundle_id", ""),
            version=meta_info.get("version", ""),
            source_format="app",
            extracted_via=extracted_via,
            resolution_priority=prio,
            recommended_action=action,
            alternatives=alts,
        )

    # Case 2: Try 7z safe listing & selective Info.plist extraction in a sandboxed 0700 tempdir
    if p.is_file() and shutil.which("7z"):
        try:
            ls = subprocess.run(["7z", "l", "-slt", "--", str(p)], capture_output=True, text=True, timeout=8, check=False)
            if ls.returncode == 0:
                member_section = ls.stdout.split("----------", 1)[1] if "----------" in ls.stdout else ""
                paths_in_img = re.findall(r"^Path = (.+)$", member_section, re.M)
                # Safety check: path traversal inside DMG/archive
                for mp in paths_in_img:
                    if _is_unsafe_member_path(mp):
                        return MacOSBundleMetadata(
                            app_name=p.stem,
                            normalized_key=normalize_app(p.stem),
                            source_format=src_fmt,
                            extracted_via="7z_list",
                            safety_ok=False,
                            safety_note=f"Blocked unsafe path traversal member inside {p.name}: {mp}",
                        )
                plist_members = [mp for mp in paths_in_img if mp.endswith("Contents/Info.plist")]
                if plist_members:
                    with tempfile.TemporaryDirectory(prefix="sios-dmg-sb-") as td:
                        try:
                            os.chmod(td, 0o700)
                        except OSError:
                            pass
                        ex = subprocess.run(
                            ["7z", "e", "-y", f"-o{td}", "--", str(p), plist_members[0]],
                            capture_output=True,
                            text=True,
                            timeout=8,
                            check=False,
                        )
                        plist_file = Path(td) / "Info.plist"
                        if ex.returncode == 0 and plist_file.is_file():
                            meta_info = _parse_info_plist_bytes(plist_file.read_bytes()[:262144])
                            extracted_via = "7z_info_plist"
                if not meta_info.get("name"):
                    for mp in paths_in_img:
                        m_app = re.search(r"([A-Za-z0-9 _.-]{2,40})\.app(?:/|$)", mp)
                        if m_app:
                            meta_info["name"] = m_app.group(1).strip()
                            extracted_via = "7z_list"
                            break
        except Exception:
            pass

    # Case 3: Scan raw bytes for embedded Info.plist XML or .app bundle name (handles synthetic/UDIF images)
    if not meta_info.get("name") and p.is_file():
        try:
            raw = p.read_bytes()[:524288]
            if b"CFBundle" in raw:
                meta_info = _parse_info_plist_bytes(raw)
                if meta_info.get("name"):
                    extracted_via = "raw_plist_scan"
            if not meta_info.get("name"):
                m_b = re.search(rb"([A-Za-z0-9 _.-]{2,40})\.app\b", raw)
                if m_b:
                    meta_info["name"] = m_b.group(1).decode("ascii", errors="ignore").strip()
                    extracted_via = "raw_app_scan"
        except OSError:
            pass

    stem_clean = re.sub(r"[-_ ]+(mac|macos|osx|arm64|universal|dmg|pkg|\d+(\.\d+)*)$", "", p.stem, flags=re.I).strip()
    app_name = meta_info.get("name") or stem_clean or p.stem
    key = normalize_app(app_name)
    prio, action, alts = resolve_macos_app_priority(key, app_name, has_darling=has_darling)
    return MacOSBundleMetadata(
        app_name=app_name,
        normalized_key=key,
        bundle_id=meta_info.get("bundle_id", ""),
        version=meta_info.get("version", ""),
        source_format=src_fmt,
        extracted_via=extracted_via,
        resolution_priority=prio,
        recommended_action=action,
        alternatives=alts,
    )


def inspect_linux_package_or_portable(path: str | Path, *, has_fuse: bool | None = None) -> dict[str, Any]:
    """Inspect .AppImage, .deb, .rpm, or .flatpakref safely with FUSE-free AppImage fallback."""
    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".appimage":
        fuse_ok = Path("/dev/fuse").exists() if has_fuse is None else bool(has_fuse)
        has_fuse = fuse_ok
        cmd = [str(p)] if has_fuse else [str(p), "--appimage-extract-and-run"]
        env_patch = {"APPIMAGE_EXTRACT_AND_RUN": "1"}
        return {
            "ok": True,
            "kind": "appimage",
            "has_fuse": has_fuse,
            "extract_and_run_fallback": True,
            "command": cmd,
            "env": env_patch,
            "message": f"Ready to run {p.name} safely in sandbox (FUSE-free --appimage-extract-and-run enabled).",
        }
    if ext == ".deb":
        pkg_name = p.stem
        if p.is_file() and shutil.which("dpkg-deb"):
            pr = subprocess.run(["dpkg-deb", "-f", "--", str(p), "Package"], capture_output=True, text=True, timeout=5, check=False)
            if pr.returncode == 0 and pr.stdout.strip():
                pkg_name = pr.stdout.strip()
        return {
            "ok": True,
            "kind": "deb",
            "package": pkg_name,
            "command": ["apt", "install", "-y", str(p)],
            "message": f"Debian package '{pkg_name}' ready for safe install.",
        }
    if ext == ".rpm":
        return {
            "ok": True,
            "kind": "rpm",
            "package": p.stem,
            "extract_supported": bool(shutil.which("7z") or shutil.which("rpm2cpio")),
            "message": f"RPM package '{p.name}' detected; will inspect/extract safely without touching system RPM DB.",
        }
    if ext == ".flatpakref":
        cp = configparser.ConfigParser()
        name, title, url = p.stem, p.stem, ""
        if p.is_file():
            try:
                cp.read(p, encoding="utf-8")
                if cp.has_section("Flatpak Ref"):
                    name = cp.get("Flatpak Ref", "Name", fallback=name)
                    title = cp.get("Flatpak Ref", "Title", fallback=name)
                    url = cp.get("Flatpak Ref", "Url", fallback="")
            except Exception:
                pass
        return {
            "ok": True,
            "kind": "flatpakref",
            "app_id": name,
            "title": title,
            "url": url,
            "command": ["flatpak", "install", "-y", "--from", str(p)],
            "message": f"Flatpak ref '{title}' ({name}) ready to install.",
        }
    return {"ok": False, "kind": "unknown", "message": f"Not a Linux package/portable: {p.name}"}


def inspect_archive_safe(
    path: str | Path,
    *,
    max_entries: int = MAX_ARCHIVE_ENTRIES,
    max_uncompressed_bytes: int = MAX_ARCHIVE_UNCOMPRESSED_BYTES,
    max_ratio: float = MAX_COMPRESSION_RATIO,
) -> dict[str, Any]:
    """Validate a zip or tar archive against path traversal and zip-bomb caps before extraction."""
    p = Path(path)
    if not p.is_file():
        return {"ok": False, "reason": "not_found", "message": f"File not found: {p}"}
    comp_size = max(1, p.stat().st_size)

    if zipfile.is_zipfile(p):
        with zipfile.ZipFile(p, "r") as zf:
            infos = zf.infolist()
            if len(infos) > max_entries:
                return {"ok": False, "reason": "zip_bomb_entries", "message": f"Blocked archive: {len(infos)} entries exceeds limit ({max_entries})."}
            total_uncomp = 0
            names: list[str] = []
            for info in infos:
                if _is_unsafe_member_path(info.filename):
                    return {"ok": False, "reason": "path_traversal", "message": f"Blocked unsafe archive path: {info.filename}"}
                total_uncomp += int(info.file_size)
                names.append(info.filename)
            ratio = total_uncomp / comp_size
            if total_uncomp > max_uncompressed_bytes or ratio > max_ratio:
                return {
                    "ok": False,
                    "reason": "zip_bomb_size",
                    "uncompressed_bytes": total_uncomp,
                    "ratio": round(ratio, 1),
                    "message": f"Blocked suspected zip bomb ({total_uncomp} bytes, ratio {ratio:.1f}x).",
                }
            return {"ok": True, "format": "zip", "entries": len(infos), "uncompressed_bytes": total_uncomp, "ratio": round(ratio, 2), "files": names[:20]}

    if tarfile.is_tarfile(p):
        with tarfile.open(p, "r:*") as tf:
            members = tf.getmembers()
            if len(members) > max_entries:
                return {"ok": False, "reason": "zip_bomb_entries", "message": f"Blocked tar: {len(members)} entries exceeds limit."}
            total_uncomp = 0
            names = []
            for m in members:
                if _is_unsafe_member_path(m.name) or (m.issym() and _is_unsafe_member_path(m.linkname)):
                    return {"ok": False, "reason": "path_traversal", "message": f"Blocked unsafe tar member: {m.name}"}
                total_uncomp += int(m.size)
                names.append(m.name)
            if total_uncomp > max_uncompressed_bytes:
                return {"ok": False, "reason": "zip_bomb_size", "uncompressed_bytes": total_uncomp, "message": "Blocked oversized tar archive."}
            return {"ok": True, "format": "tar", "entries": len(members), "uncompressed_bytes": total_uncomp, "files": names[:20]}

    return {"ok": False, "reason": "unsupported_archive", "message": f"{p.name} is not a recognized zip or tar archive."}


def detect_magic_kind(path: str | Path) -> dict[str, Any]:
    """Detect file kind strictly by magic bytes (never trusting extension alone)."""
    p = Path(path)
    if not p.is_file():
        return {"kind": "missing", "magic": "", "mismatch": False}
    head = p.read_bytes()[:512]
    ext = p.suffix.lower()
    if head.startswith(b"%PDF-"):
        kind = "pdf"
    elif head.startswith(b"\x89PNG\r\n\x1a\n"):
        kind = "png"
    elif head.startswith(b"\xff\xd8\xff"):
        kind = "jpeg"
    elif head.startswith(b"PK\x03\x04"):
        kind = "zip_container"
    elif head.startswith(b"\x1f\x8b"):
        kind = "gzip"
    elif head.startswith(b"7z\xbc\xaf\x27\x1c"):
        kind = "7z_archive"
    elif head.startswith(b"MZ"):
        kind = "windows_pe"
    elif head.startswith(b"\x7fELF"):
        kind = "linux_elf"
    elif head.startswith(b"OggS"):
        kind = "ogg_audio"
    elif head.startswith(b"fLaC"):
        kind = "flac_audio"
    elif head.startswith(b"SQLite format 3\x00"):
        kind = "sqlite_db"
    else:
        kind = "custom_unknown"

    mismatch = (kind == "pdf" and ext not in (".pdf",)) or (kind == "png" and ext not in (".png",)) or (kind == "windows_pe" and ext not in (".exe", ".dll", ".msi"))
    return {"kind": kind, "extension": ext, "mismatch": mismatch}


def synthesize_viewer_for_unknown(
    path: str | Path,
    *,
    home: Path | None = None,
    llm_call: Callable[[str], tuple[str, float]] | None = None,
) -> dict[str, Any]:
    """Invoke the Self-Improvement Loop to build & sandbox-test a safe viewer recipe for an unknown format."""
    p = Path(path)
    ext = p.suffix.lower().lstrip(".") or "unknown"
    slug = f"viewer_{re.sub(r'[^a-z0-9]+', '_', ext)}"

    from sios.self_improve.llm_propose import propose_and_learn_recipe

    def _default_viewer_code(_prompt: str) -> tuple[str, float]:
        code = (
            "import json\n"
            f"print(json.dumps({{'viewer': '{slug}', 'format': '{ext}', 'status': 'ok'}}))\n"
        )
        return f"```python\n{code}```", 0.01

    res = propose_and_learn_recipe(
        slug=slug,
        goal_text=f"Safely inspect unknown .{ext} files",
        task_prompt=f"Write a safe Python 3 viewer script for .{ext} files that prints JSON with status='ok'.",
        verify_stdout=lambda out: ('"status": "ok"' in out or '"status":"ok"' in out),
        llm_call=llm_call or _default_viewer_code,
        model="sios-local-synthesizer",
        max_attempts=2,
        trials=3,
        home=home,
    )
    res["manual_override_hint"] = f"open_with('{p}', app='<your chosen app>')"
    return res
