"""Double-click handlers for every major executable/package format (ADR 0024).

Always prefers Linux-native software first, hides Wine complexity behind
per-app prefixes with automatic winetricks dependency detection, keeps a
manual escape hatch, and delegates unknown types to the Goal Engine.
"""

from __future__ import annotations


class _LazySubprocess:
    """Load subprocess on first attribute access (ADR 0202)."""

    def __getattr__(self, name: str):
        import subprocess as _mod

        return getattr(_mod, name)


subprocess = _LazySubprocess()

import os
import re
import shutil
import stat
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from sios import journal
from sios.opener.catalog import EQUIVALENTS, MAC_ALTERNATIVES
from sios.opener.detect import Target, detect, normalize_app
from sios.paths import ensure_home, sios_home

ConfirmFn = Callable[[str], bool]


@dataclass
class DoubleClickResult:
    ok: bool
    kind: str
    strategy: str
    reply: str
    manual_hint: str = ""
    wine_prefix: str = ""
    winetricks_deps: list[str] = field(default_factory=list)
    installed_packages: list[str] = field(default_factory=list)
    alternatives: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "app").lower()).strip("-") or "app"


def detect_winetricks_deps(path: Path) -> list[str]:
    """Heuristically inspect a PE (.exe/.msi) binary for common Windows runtime dependencies."""
    if not path.is_file():
        return []
    try:
        data = path.read_bytes()[: 4 * 1024 * 1024].lower()
    except OSError:
        return []
    deps: list[str] = []
    if any(tok in data for tok in (b"vcruntime140", b"msvcp140", b"api-ms-win-crt")):
        deps.append("vcrun2019")
    if any(tok in data for tok in (b"mscoree.dll", b".net framework", b"clr.dll")):
        deps.append("dotnet48")
    if any(tok in data for tok in (b"d3dx9_", b"d3dcompiler_47")):
        deps.append("d3dx9")
    if b"arial" in data or b"segoe ui" in data:
        deps.append("corefonts")
    return deps


def _run(cmd: list[str], *, env: dict[str, str] | None = None, cwd: Path | None = None, timeout: float = 60.0) -> tuple[int, str]:
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    try:
        p = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=full_env,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)


def _check_linux_native_equivalent(target: Target) -> tuple[str, str] | None:
    """Return (linux_pkg, human_note) if a known native Linux equivalent exists."""
    key = normalize_app(target.app or (target.path.stem if target.path else ""))
    if key in EQUIVALENTS:
        eq = EQUIVALENTS[key]
        if isinstance(eq, (list, tuple)) and eq:
            return str(eq[0]), f"Native Linux equivalent available: {eq[0]}"
        if isinstance(eq, dict):
            return str(eq.get("package") or eq.get("name") or ""), str(eq.get("note") or "")
        return str(eq), f"Native Linux equivalent available: {eq}"
    return None


def _ensure_pkg_via_goal_system(pkgs: list[str], *, simulate: bool) -> tuple[bool, str]:
    from sios.goals.system import get_goal_system

    gs = get_goal_system(simulate=simulate)
    ok, msg, undo = gs.execute_action("apt_install", {"packages": pkgs})
    if ok and undo:
        journal.record("double_click_install", f"Installed {', '.join(pkgs)}", undo=undo)
    return ok, msg


def handle_windows_binary(
    target: Target,
    *,
    confirm: ConfirmFn | None = None,
    simulate: bool = False,
    manual: bool = False,
) -> DoubleClickResult:
    """Handle .exe / .msi: Linux-native check first, then automatic per-app Wine prefix."""
    assert target.path is not None
    path = target.path
    app_slug = _slug(target.app or path.stem)
    ensure_home()
    prefix = sios_home() / "wine-prefixes" / app_slug
    manual_hint = f"Manual override: WINEPREFIX={prefix} wine {path}"

    # 1. Linux-native equivalent check first (unless user requested manual Wine)
    if not manual:
        native = _check_linux_native_equivalent(target)
        if native and native[0]:
            return DoubleClickResult(
                ok=True,
                kind=target.kind,
                strategy="linux_native_equivalent",
                reply=f"There's a native Linux version ({native[0]}) so you don't even need Wine. {native[1]}",
                manual_hint=manual_hint,
                wine_prefix=str(prefix),
                alternatives=[native[0]],
            )

    deps = detect_winetricks_deps(path)
    if confirm and not confirm(f"Run Windows program '{path.name}' in an isolated Wine prefix?"):
        return DoubleClickResult(
            ok=False,
            kind=target.kind,
            strategy="cancelled",
            reply=f"Cancelled running {path.name}.",
            manual_hint=manual_hint,
            wine_prefix=str(prefix),
            winetricks_deps=deps,
        )

    prefix.mkdir(parents=True, exist_ok=True)
    installed: list[str] = []

    if simulate:
        return DoubleClickResult(
            ok=True,
            kind=target.kind,
            strategy="wine_prefix",
            reply=f"Opened {path.name} in its own isolated Wine prefix (simulated).",
            manual_hint=manual_hint,
            wine_prefix=str(prefix),
            winetricks_deps=deps,
            installed_packages=["wine"] if not shutil.which("wine") else [],
            details={"subsystem": target.detail.get("subsystem", "gui")},
        )

    # 2. Install Wine automatically on first need
    wine_bin = shutil.which("wine") or shutil.which("wine64")
    if not wine_bin:
        ok_i, msg_i = _ensure_pkg_via_goal_system(["wine"], simulate=False)
        if not ok_i:
            return DoubleClickResult(
                ok=False,
                kind=target.kind,
                strategy="wine_install_failed",
                reply=f"Couldn't install Windows compatibility layer (Wine): {msg_i}",
                manual_hint=manual_hint,
                wine_prefix=str(prefix),
                winetricks_deps=deps,
            )
        installed.append("wine")
        wine_bin = shutil.which("wine") or shutil.which("wine64") or "wine"

    # 3. Install detected winetricks deps if winetricks is available
    env = {"WINEPREFIX": str(prefix), "WINEDEBUG": "-all"}
    if deps and shutil.which("winetricks"):
        _run(["winetricks", "-q", *deps], env=env, timeout=180.0)

    # 4. Run .msi via msiexec or .exe directly
    cmd = [wine_bin, "msiexec", "/i", str(path)] if target.kind == "windows_msi" else [wine_bin, str(path)]
    rc, out = _run(cmd, env=env, cwd=path.parent, timeout=60.0)
    ok = rc == 0
    return DoubleClickResult(
        ok=ok,
        kind=target.kind,
        strategy="wine_prefix",
        reply=(
            f"Ran {path.name} in its own Wine prefix (no Wine setup needed)."
            if ok
            else f"Tried running {path.name} under Wine (exit {rc})."
        ),
        manual_hint=manual_hint,
        wine_prefix=str(prefix),
        winetricks_deps=deps,
        installed_packages=installed,
        details={"exit_code": rc, "output": out[:400]},
    )


def handle_appimage(
    target: Target,
    *,
    simulate: bool = False,
) -> DoubleClickResult:
    """Handle .AppImage: chmod +x and run, with automatic --appimage-extract FUSE fallback."""
    assert target.path is not None
    path = target.path
    manual_hint = f"Manual: chmod +x {path} && {path} (or {path} --appimage-extract)"

    try:
        mode = path.stat().st_mode
        if not (mode & stat.S_IXUSR):
            path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP)
    except OSError as exc:
        return DoubleClickResult(ok=False, kind="appimage", strategy="chmod_failed", reply=f"Could not mark {path.name} executable: {exc}", manual_hint=manual_hint)

    if simulate:
        has_fuse = Path("/dev/fuse").exists()
        return DoubleClickResult(
            ok=True,
            kind="appimage",
            strategy="appimage_direct" if has_fuse else "appimage_extract_fallback",
            reply=f"Launched {path.name} ({'direct' if has_fuse else 'extracted without FUSE'} — simulated).",
            manual_hint=manual_hint,
        )

    # Try direct execution first if /dev/fuse exists
    if Path("/dev/fuse").exists():
        rc, out = _run([str(path)], cwd=path.parent, timeout=15.0)
        if rc == 0:
            return DoubleClickResult(ok=True, kind="appimage", strategy="appimage_direct", reply=f"Launched {path.name}.", manual_hint=manual_hint, details={"output": out[:300]})
        if "fuse" not in out.lower():
            return DoubleClickResult(ok=False, kind="appimage", strategy="appimage_direct", reply=f"{path.name} exited with status {rc}.", manual_hint=manual_hint, details={"output": out[:300]})

    # FUSE fallback: --appimage-extract into cache dir and run AppRun
    ensure_home()
    cache_dir = sios_home() / "appimage-cache" / _slug(path.stem)
    cache_dir.mkdir(parents=True, exist_ok=True)
    rc_e, out_e = _run([str(path), "--appimage-extract"], cwd=cache_dir, timeout=60.0)
    apprun = cache_dir / "squashfs-root" / "AppRun"
    if rc_e == 0 and apprun.is_file():
        rc_r, out_r = _run([str(apprun)], cwd=cache_dir / "squashfs-root", timeout=15.0)
        return DoubleClickResult(
            ok=rc_r == 0,
            kind="appimage",
            strategy="appimage_extract_fallback",
            reply=f"Launched {path.name} via FUSE-free extract fallback.",
            manual_hint=manual_hint,
            details={"extracted_to": str(apprun), "exit_code": rc_r, "output": out_r[:300]},
        )
    return DoubleClickResult(
        ok=False,
        kind="appimage",
        strategy="appimage_extract_fallback",
        reply=f"Could not extract {path.name} without FUSE: {out_e[:200]}",
        manual_hint=manual_hint,
    )


def handle_package(
    target: Target,
    *,
    confirm: ConfirmFn | None = None,
    simulate: bool = False,
) -> DoubleClickResult:
    """Handle .deb, .rpm, and .flatpakref packages."""
    assert target.path is not None
    path = target.path
    kind = target.kind

    if confirm and not confirm(f"Install package '{path.name}'?"):
        return DoubleClickResult(ok=False, kind=kind, strategy="cancelled", reply=f"Cancelled installing {path.name}.")

    if kind == "deb":
        manual_hint = f"Manual: sudo apt install {path}"
        if simulate:
            return DoubleClickResult(ok=True, kind=kind, strategy="apt_deb", reply=f"Installed Debian package {path.name} (simulated).", manual_hint=manual_hint)
        ok_i, msg_i = _ensure_pkg_via_goal_system([str(path.resolve())], simulate=False)
        return DoubleClickResult(ok=ok_i, kind=kind, strategy="apt_deb", reply=msg_i, manual_hint=manual_hint)

    if kind == "flatpakref":
        manual_hint = f"Manual: flatpak install --from {path}"
        if simulate:
            return DoubleClickResult(ok=True, kind=kind, strategy="flatpak_ref", reply=f"Installed Flatpak from {path.name} (simulated).", manual_hint=manual_hint)
        if not shutil.which("flatpak"):
            _ensure_pkg_via_goal_system(["flatpak"], simulate=False)
        rc, out = _run(["flatpak", "install", "-y", "--from", str(path)], timeout=300.0)
        return DoubleClickResult(ok=rc == 0, kind=kind, strategy="flatpak_ref", reply=f"Installed Flatpak {path.name}." if rc == 0 else out[:300], manual_hint=manual_hint)

    # .rpm -> convert with alien or inspect with rpm2cpio
    manual_hint = f"Manual: alien -d {path} && sudo apt install ./*.deb"
    if simulate:
        return DoubleClickResult(
            ok=True,
            kind=kind,
            strategy="rpm_convert",
            reply=f"Converted and installed RPM package {path.name} via alien (simulated).",
            manual_hint=manual_hint,
        )
    if not shutil.which("alien"):
        _ensure_pkg_via_goal_system(["alien"], simulate=False)
    if shutil.which("alien"):
        rc, out = _run(["alien", "-i", str(path)], timeout=180.0)
        return DoubleClickResult(ok=rc == 0, kind=kind, strategy="rpm_convert", reply=f"Installed {path.name} via alien." if rc == 0 else out[:300], manual_hint=manual_hint)
    return DoubleClickResult(
        ok=False,
        kind=kind,
        strategy="rpm_unavailable",
        reply=f"{path.name} is an RPM package (Fedora/Red Hat format). Install 'alien' or use the Debian (.deb) / Flatpak version instead.",
        manual_hint=manual_hint,
    )


def handle_dmg(target: Target, *, simulate: bool = False) -> DoubleClickResult:
    """Handle .dmg honestly: inspect with 7z/dmg2img and suggest Linux/Windows equivalents."""
    assert target.path is not None
    path = target.path
    app_key = normalize_app(target.app or path.stem)
    alts: list[str] = []
    if app_key in MAC_ALTERNATIVES:
        val = MAC_ALTERNATIVES[app_key]
        alts.append(str(val))
    elif app_key in EQUIVALENTS:
        val = EQUIVALENTS[app_key]
        alts.append(str(val[0] if isinstance(val, (list, tuple)) else val))

    extracted_entries: list[str] = []
    if not simulate:
        if shutil.which("7z"):
            rc, out = _run(["7z", "l", "-slt", str(path)], timeout=20.0)
            if rc == 0:
                for line in out.splitlines():
                    if line.startswith("Path = ") and ".app" in line:
                        extracted_entries.append(line.split("=", 1)[1].strip())
        elif shutil.which("dmg2img"):
            extracted_entries.append("(dmg2img available for image inspection)")

    alt_text = f" Closest alternative on SiOS: {'; '.join(alts)}." if alts else " Look for a Linux (.AppImage/.deb/Flatpak), web, or Windows (.exe) version of this app."
    return DoubleClickResult(
        ok=True,
        kind="macos_dmg",
        strategy="macos_honest_alternative",
        reply=(
            f"'{path.name}' is a macOS disk image (.dmg) built for Apple Macs, so macOS binaries can't run directly on Linux."
            f"{alt_text}"
        ),
        manual_hint=f"Manual inspect: 7z l {path}",
        alternatives=alts,
        details={"inspected_entries": extracted_entries[:10]},
    )


def handle_apk(
    target: Target,
    *,
    confirm: ConfirmFn | None = None,
    simulate: bool = False,
) -> DoubleClickResult:
    """Handle .apk: offer Waydroid (on-demand install) or explain cleanly if unsupported."""
    assert target.path is not None
    path = target.path
    manual_hint = f"Manual: waydroid app install {path}"
    has_binder = Path("/dev/binder").exists() or Path("/dev/binderfs").exists()
    has_wayland = bool(os.environ.get("WAYLAND_DISPLAY"))

    if simulate:
        if confirm and not confirm(f"Install Waydroid Android compatibility layer to run '{path.name}'?"):
            return DoubleClickResult(ok=False, kind="android_apk", strategy="cancelled", reply="Skipped Waydroid setup.", manual_hint=manual_hint)
        return DoubleClickResult(
            ok=True,
            kind="android_apk",
            strategy="waydroid_offer",
            reply=f"Waydroid can run Android app '{path.name}' on SiOS (simulated).",
            manual_hint=manual_hint,
        )

    if not shutil.which("waydroid"):
        if not has_binder and not has_wayland:
            return DoubleClickResult(
                ok=False,
                kind="android_apk",
                strategy="waydroid_unsupported_env",
                reply=(
                    f"'{path.name}' is an Android app (.apk). Running Android apps on SiOS requires Waydroid "
                    "(Wayland session + Linux binder kernel module), which isn't active in this environment."
                ),
                manual_hint=manual_hint,
                alternatives=["Use the web version of this app in your browser"],
            )
        if confirm and not confirm(f"Install Waydroid to run Android app '{path.name}'?"):
            return DoubleClickResult(ok=False, kind="android_apk", strategy="cancelled", reply="Cancelled Waydroid install.", manual_hint=manual_hint)
        ok_w, msg_w = _ensure_pkg_via_goal_system(["waydroid"], simulate=False)
        if not ok_w:
            return DoubleClickResult(ok=False, kind="android_apk", strategy="waydroid_install_failed", reply=f"Could not install Waydroid: {msg_w}", manual_hint=manual_hint)

    rc, out = _run(["waydroid", "app", "install", str(path)], timeout=120.0)
    return DoubleClickResult(
        ok=rc == 0,
        kind="android_apk",
        strategy="waydroid",
        reply=f"Installed Android app {path.name} in Waydroid." if rc == 0 else f"Waydroid could not install {path.name}: {out[:250]}",
        manual_hint=manual_hint,
    )


def handle_jar(target: Target, *, simulate: bool = False) -> DoubleClickResult:
    """Handle .jar: install Java runtime on demand if missing, then run java -jar."""
    assert target.path is not None
    path = target.path
    manual_hint = f"Manual: java -jar {path}"
    installed: list[str] = []

    if simulate:
        return DoubleClickResult(
            ok=True,
            kind="java_jar",
            strategy="java_jar",
            reply=f"Ran Java application {path.name} (simulated).",
            manual_hint=manual_hint,
            installed_packages=[] if shutil.which("java") else ["default-jre"],
        )

    if not shutil.which("java"):
        ok_j, msg_j = _ensure_pkg_via_goal_system(["default-jre"], simulate=False)
        if not ok_j:
            return DoubleClickResult(ok=False, kind="java_jar", strategy="java_install_failed", reply=f"Could not install Java runtime: {msg_j}", manual_hint=manual_hint)
        installed.append("default-jre")

    rc, out = _run(["java", "-jar", str(path)], cwd=path.parent, timeout=30.0)
    return DoubleClickResult(
        ok=rc == 0,
        kind="java_jar",
        strategy="java_jar",
        reply=f"Ran {path.name} with Java." if rc == 0 else f"Java exited with status {rc}: {out[:250]}",
        manual_hint=manual_hint,
        installed_packages=installed,
    )


def double_click_open(
    target_str: str,
    *,
    confirm: ConfirmFn | None = None,
    simulate: bool | None = None,
    manual: bool = False,
) -> DoubleClickResult:
    """Unified 'any app from a double-click' dispatcher."""
    if simulate is None:
        simulate = os.environ.get("SIOS_OPEN") == "simulate" or os.environ.get("SIOS_GOALS_SIMULATE", "1") != "0"

    target = detect(target_str)
    if target.path and target.path.is_file():
        from sios.opener.security import scan_file_safety
        _verdict = scan_file_safety(target.path, detected_kind=target.kind)
        if _verdict.action == "refuse":
            return DoubleClickResult(
                ok=False,
                kind=target.kind,
                strategy="refused_safety",
                reply=_verdict.explanation,
                details={"safety": _verdict.to_dict()},
            )
    if target.path is not None:
        if target.kind in ("windows_exe", "windows_msi"):
            return handle_windows_binary(target, confirm=confirm, simulate=simulate, manual=manual)
        if target.kind == "appimage":
            return handle_appimage(target, simulate=simulate)
        if target.kind in ("deb", "rpm", "flatpakref"):
            return handle_package(target, confirm=confirm, simulate=simulate)
        if target.kind in ("macos_dmg", "macos_pkg"):
            return handle_dmg(target, simulate=simulate)
        if target.kind == "android_apk":
            return handle_apk(target, confirm=confirm, simulate=simulate)
        if target.kind == "java_jar":
            return handle_jar(target, simulate=simulate)
        if target.kind == "unknown":
            # Delegate unknown types to the Goal Engine so SiOS never dead-ends
            from sios.goals.engine import GoalEngine
            from sios.goals.system import get_goal_system

            eng = GoalEngine(system=get_goal_system(simulate=simulate))
            plan = eng.resolve(f"open {target.path}")
            return DoubleClickResult(
                ok=True,
                kind="unknown",
                strategy="goal_engine_fallback",
                reply=f"Handed unknown file '{target.path.name}' to the Goal Engine ({len(plan.steps)} step(s) planned).",
                details={"goal_id": plan.intent.goal_id, "steps": [s.title for s in plan.steps]},
            )

    # All standard files/apps go through the existing open-anything ladder
    from sios.opener.resolve import open_anything

    res = open_anything(target_str, confirm=confirm)
    return DoubleClickResult(
        ok=res.ok,
        kind=target.kind,
        strategy=res.strategy or "open_anything",
        reply=res.reply,
        details=res.details,
    )
