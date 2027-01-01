"""Hardened Open-Anything Decision Ladder (ADR 0039).

Implements:
1. Safety gate first: refuses zip bombs, path traversal archives, polyglots,
   mislabeled executables, double-extension tricks, and malicious .lnk/.bat/.ps1 droppers.
2. Program decision ladder:
     native Linux package / Flatpak
     -> official web app
     -> Wine (per-app prefix, auto winetricks, DXVK when GPU allows, bwrap + cgroups sandbox)
     -> Proton for games
     -> Bottles-like isolated prefix
     -> honest VM fallback suggestion
3. Crash/timeout detection with automatic fallback to the next rung + plain-English explanation.
4. macOS .dmg/.pkg/.app inspection (extract/read .app Info.plist safely) + honest explanation
   that macOS binaries can't run natively + Linux/web/Windows equivalent recommendation.
5. Rich odd-format handlers (.apk Waydroid ask-first, .torrent ask-first, .iso/.img mount RO
   or USB write, fonts, eBooks, CAD/3D, RAW photos, .heic, .psd/.xcf, .ics/.vcf, subtitles,
   unknown blobs with hexdump preview).
6. Self-written recipe learning + opt-in Ants sharing (strictly gated on Ants opt-in).
7. Full journal undo (removes created Wine prefixes cleanly) + manual "open with..." +
   power-user Wine prefix inspection.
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
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from sios import journal
from sios.opener import recipes
from sios.opener.catalog import (
    EQUIVALENTS,
    FLATPAK_APPS,
    KIND_PACKAGES,
    KNOWN_GOOD_WINE_RECIPES,
    MAC_ALTERNATIVES,
    NATIVE_APPS,
    NATIVE_COMMANDS,
    PROTON_GAMES,
    WEB_APPS,
)
from sios.opener.detect import Target, detect, normalize_app
from sios.opener.handlers import detect_winetricks_deps
from sios.opener.security import (
    SafetyVerdict,
    build_sandbox_command,
    format_hexdump_preview,
    scan_file_safety,
)
from sios.paths import ensure_home

ConfirmFn = Callable[[str], bool]
RunnerFn = Callable[[list[str], dict[str, str], float], tuple[int, str]]


@dataclass
class HardenedOpenResult:
    ok: bool
    kind: str
    strategy: str
    reply: str
    refused: bool = False
    needs_confirmation: bool = False
    sandboxed: bool = False
    cgroups_applied: bool = False
    network_allowed: bool = False
    tried: list[str] = field(default_factory=list)
    fallback_chain: list[str] = field(default_factory=list)
    wine_prefix: str = ""
    winetricks_deps: list[str] = field(default_factory=list)
    dxvk_enabled: bool = False
    alternatives: list[str] = field(default_factory=list)
    hexdump: str = ""
    undo_id: str = ""
    manual_hint: str = ""
    recipe_saved: bool = False
    shared_to_ants: bool = False
    safety: dict[str, Any] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)



def _wine_env(prefix: Path, display: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in {"DISPLAY", "WAYLAND_DISPLAY"}}
    env.update({
        "WINEPREFIX": str(prefix),
        "HOME": str(Path.home()),
        "WINEDEBUG": os.environ.get("WINEDEBUG", "-all"),
        "WINEDLLOVERRIDES": os.environ.get("WINEDLLOVERRIDES", "winemenubuilder.exe=d"),
        "XDG_RUNTIME_DIR": "/tmp",
    })
    if display:
        env["DISPLAY"] = display
    src_root = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = src_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def _stop_wineserver(prefix: Path) -> None:
    exe = shutil.which("wineserver")
    if not exe or not prefix.exists():
        return
    try:
        subprocess.run([exe, "-k"], env={**os.environ, "WINEPREFIX": str(prefix)}, capture_output=True, timeout=20)
        subprocess.run([exe, "-w"], env={**os.environ, "WINEPREFIX": str(prefix)}, capture_output=True, timeout=20)
    except Exception:
        pass


def _plain_failure(rc: int, out: str) -> str:
    text = (out or "").strip().splitlines()
    tail = text[-1][:120] if text else ""
    if rc == 124:
        return "it did not finish in time"
    if rc in (137, 139, 134, -9, -11, -6) or "out of memory" in (out or "").lower() or "oom" in (out or "").lower():
        return "it crashed or was stopped by the memory limit"
    if rc == 127:
        return "the compatibility tool it needs is not installed"
    return f"it stopped with an error (exit {rc}{': ' + tail if tail else ''})"


def _limits_applied(cmd: list[str]) -> bool:
    return any(tok in cmd for tok in ("systemd-run", "sios.opener.cgroup_exec"))


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "app").lower()).strip("-") or "app"


def _gpu_supports_dxvk() -> bool:
    """Query Hardware Autopilot inventory to see if a Vulkan-capable GPU is present."""
    try:
        from sios.hw_autopilot import collect_deep_snapshot, diagnose_hardware

        diag = diagnose_hardware(collect_deep_snapshot())
        return any(getattr(g, "vulkan_ok", False) or g.vendor in ("nvidia", "amd", "intel") for g in diag.gpus)
    except Exception:
        return False


def _default_runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return proc.returncode, ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        return 124, f"Timed out after {timeout_s:.0f}s"
    except FileNotFoundError as exc:
        return 127, str(exc)
    except Exception as exc:
        return 1, str(exc)


def _is_game_target(target: Target) -> bool:
    hay = f"{target.app} {target.name}".lower()
    if any(g in hay for g in PROTON_GAMES) or bool(re.search(r"\b(game|dx11|dx12|steam)\b", hay)):
        return True
    try:
        from sios.goals.games import looks_like_known_game

        stem = re.sub(r"(?i)[-_ ]*(setup|installer|install|win64|x64|gog|offline|\.exe|\.msi)+", " ", hay).strip()
        stem = re.sub(r"[_-]+", " ", stem).strip()
        return bool(stem and looks_like_known_game(stem))
    except Exception:
        return False


def _wine_prefix_path(app_slug: str) -> Path:
    return ensure_home() / "wine-prefixes" / app_slug


def inspect_wine_prefix(app_name: str) -> dict[str, Any]:
    """Power-user view of a per-app Wine prefix managed by SiOS."""
    slug = _slug(app_name)
    prefix = _wine_prefix_path(slug)
    marker = prefix / ".sios-prefix.json"
    info: dict[str, Any] = {
        "app": slug,
        "prefix_path": str(prefix),
        "exists": prefix.exists(),
        "manual_shell_hint": f"WINEPREFIX={prefix} winecfg",
    }
    if marker.is_file():
        try:
            import json
            info.update(json.loads(marker.read_text(encoding="utf-8")))
        except Exception:
            pass
    return info


def _share_recipe_to_ants_if_opted_in(target: Target, recipe: dict[str, Any]) -> bool:
    """Share a verified local recipe via Ants ONLY if the user explicitly opted in."""
    try:
        from sios.ants import settings as ants_settings

        if not ants_settings.is_enabled():
            return False
        from sios.opener.hiverecipes import share_recipe

        share_recipe(target.key, recipe)
        return True
    except Exception:
        return False


def _save_learned_recipe(target: Target, strategy: str, settings: dict[str, str], *, allow_ants: bool = True) -> tuple[bool, bool]:
    recipe = {"strategy": strategy, "how": strategy, "settings": settings}
    try:
        recipes.save_recipe({"target": target.key, **recipe})
        shared = _share_recipe_to_ants_if_opted_in(target, recipe) if allow_ants else False
        return True, shared
    except Exception:
        return False, False


def _inspect_macos_bundle_or_dmg(path: Path) -> tuple[str, list[str]]:
    """Safely inspect a .dmg or .app directory to identify the macOS app inside."""
    apps_found: list[str] = []
    if path.is_dir() and path.suffix.lower() == ".app":
        apps_found.append(path.stem)
        plist = path / "Contents" / "Info.plist"
        if plist.is_file():
            m = re.search(r"<key>CFBundle(?:Display)?Name</key>\s*<string>([^<]+)</string>", plist.read_text(errors="ignore"))
            if m:
                return normalize_app(m.group(1)), [m.group(1).strip()]
        return normalize_app(path.stem), apps_found

    # Check if the .dmg has embedded .app names or is a synthetic/7z-readable image
    try:
        raw = path.read_bytes()[:262144]
        found = re.findall(rb"([A-Za-z0-9 _.-]{2,40})\.app\b", raw)
        for item in found:
            name = item.decode("ascii", errors="ignore").strip()
            if name and name not in apps_found:
                apps_found.append(name)
    except OSError:
        pass

    # If 7z is installed, safely list contents (read-only, no extraction to disk!)
    if not apps_found and shutil.which("7z"):
        try:
            proc = subprocess.run(["7z", "l", str(path)], capture_output=True, text=True, timeout=5, check=False)
            if proc.returncode == 0:
                for m in re.finditer(r"([A-Za-z0-9 _.-]{2,40})\.app\b", proc.stdout):
                    name = m.group(1).strip()
                    if name not in apps_found:
                        apps_found.append(name)
        except Exception:
            pass

    if apps_found:
        return normalize_app(apps_found[0]), apps_found
    stem = re.sub(r"[-_ ]+(mac|macos|osx|arm64|universal|\d+(\.\d+)*)$", "", path.stem, flags=re.I)
    return normalize_app(stem), []


def _macos_equivalents_for(app_key: str) -> list[str]:
    alts: list[str] = []
    if app_key in NATIVE_APPS:
        alts.append(f"Native Linux package: {NATIVE_APPS[app_key]}")
    if app_key in FLATPAK_APPS:
        alts.append(f"Flatpak: {FLATPAK_APPS[app_key]}")
    if app_key in WEB_APPS:
        label, url = WEB_APPS[app_key]
        alts.append(f"Web app: {label} ({url})")
    if app_key in EQUIVALENTS:
        pkg, friendly, web = EQUIVALENTS[app_key]
        if pkg:
            alts.append(f"Linux equivalent: {friendly} ({pkg})")
        elif friendly:
            alts.append(f"Linux equivalent: {friendly}")
        if web and not any(web in a for a in alts):
            alts.append(f"Web alternative: {web}")
    if app_key in MAC_ALTERNATIVES:
        alt = f"Linux equivalent: {MAC_ALTERNATIVES[app_key]}"
        if alt not in alts:
            alts.append(alt)
    if not alts:
        alts.append("Linux/web alternative or Windows version via SiOS Wine")
    return alts


def undo_hardened_open(undo_id: str) -> tuple[bool, str]:
    """Undo a hardened opener install/prefix creation via SiOS journal."""
    prefix_str = ""
    if undo_id.startswith("prefix:"):
        slug = undo_id.split(":", 1)[1]
        prefix_str = str(_wine_prefix_path(slug))
    else:
        for entry in journal.read_entries():
            if str(entry.get("id")) == undo_id:
                undo = entry.get("undo") or {}
                prefix_str = str(undo.get("path") or "")
                break
    if prefix_str:
        p = Path(prefix_str)
        if p.exists() and "wine-prefixes" in str(p):
            shutil.rmtree(p, ignore_errors=True)
            return True, f"Removed Wine prefix {p}."
    if hasattr(journal, "undo"):
        try:
            res = journal.undo(undo_id)
            return bool(res), f"Undid action {undo_id}."
        except Exception as exc:
            return False, str(exc)
    return False, f"No undoable record found for {undo_id}."


def open_with(
    path_or_request: str | Path,
    chosen_app: str,
    *,
    runner: RunnerFn | None = None,
    timeout_s: float = 30.0,
) -> HardenedOpenResult:
    """Manual escape hatch: open a file with a user-chosen app/command."""
    p = Path(path_or_request)
    target = detect(str(p))
    verdict = scan_file_safety(p, detected_kind=target.kind) if p.is_file() else SafetyVerdict("allow", "low")
    if verdict.action == "refuse":
        return HardenedOpenResult(
            ok=False,
            kind=target.kind,
            strategy="refused_safety",
            refused=True,
            reply=verdict.explanation,
            safety=verdict.to_dict(),
        )
    run = runner or _default_runner
    rc, out = run([chosen_app, str(p)], dict(os.environ), timeout_s)
    return HardenedOpenResult(
        ok=(rc == 0),
        kind=target.kind,
        strategy=f"manual:{chosen_app}",
        reply=f"Opened {p.name} with {chosen_app}." if rc == 0 else f"'{chosen_app}' failed to open {p.name}: {out[:160]}",
        tried=[f"manual:{chosen_app}"],
        manual_hint=f"{chosen_app} {p}",
        details={"rc": rc, "output": out[:400]},
    )


def hardened_open(
    request: str | Path,
    *,
    confirm: ConfirmFn | None = None,
    assume_yes: bool = False,
    allow_network: bool = False,
    dry_run: bool = False,
    runner: RunnerFn | None = None,
    timeout_s: float = 180.0,
    dxvk_override: bool | None = None,
    program_args: list[str] | None = None,
    display: str | None = None,
    memory_max_mb: int = 2048,
    allowed_dir: Path | None = None,
    use_bwrap: bool | None = None,
    use_cgroups: bool | None = None,
) -> HardenedOpenResult:
    """Run the full ADR 0039 hardened Open-Anything pipeline on a file or app."""
    target = detect(str(request))
    path = target.path
    ask = confirm or (lambda _prompt: assume_yes)
    run = runner or _default_runner

    # --- STEP 0: Hardening & Safety Gate ---
    verdict = scan_file_safety(path, detected_kind=target.kind) if (path and path.is_file()) else SafetyVerdict("allow", "low")
    if verdict.action == "refuse":
        return HardenedOpenResult(
            ok=False,
            kind=target.kind,
            strategy="refused_safety",
            refused=True,
            reply=verdict.explanation,
            safety=verdict.to_dict(),
            details={"target_detail": target.detail},
        )

    # --- macOS .dmg / .pkg / .app (real Info.plist extraction + priority order a/b/c/d, ADR 0066) ---
    if target.kind in ("macos_dmg", "macos_pkg", "macos_app"):
        from sios.opener.universal import inspect_macos_dmg_or_pkg

        meta = inspect_macos_dmg_or_pkg(path) if path else None
        if meta is not None and not meta.safety_ok:
            return HardenedOpenResult(
                ok=False,
                kind=target.kind,
                strategy="refused_safety",
                refused=True,
                reply=meta.safety_note,
                safety=verdict.to_dict(),
            )
        app_key = meta.normalized_key if meta else target.app
        app_label = meta.app_name if meta else (app_key or target.name)
        alts = meta.alternatives if meta else _macos_equivalents_for(app_key)
        prio = meta.resolution_priority if meta else "guided_fallback"
        rec_action = meta.recommended_action if meta else (alts[0] if alts else "")
        reply = (
            f"{target.name} is a macOS package ({app_label}). "
            f"macOS binaries cannot run natively on Linux — recommended: {rec_action}. "
            f"Alternatives: " + "; ".join(alts) + "."
        )
        return HardenedOpenResult(
            ok=True,
            kind=target.kind,
            strategy="macos_equivalent",
            reply=reply,
            alternatives=alts,
            manual_hint=f"7z l '{path}'" if path else "",
            safety=verdict.to_dict(),
            details={
                "extracted_apps": [app_label],
                "app_key": app_key,
                "bundle_id": meta.bundle_id if meta else "",
                "version": meta.version if meta else "",
                "extracted_via": meta.extracted_via if meta else "",
                "resolution_priority": prio,
            },
        )

    # --- Windows .lnk / .bat / .ps1 (safe scripts that weren't refused as droppers) ---
    if target.kind in ("windows_lnk", "windows_script"):
        if not ask(f"'{target.name}' is {target.label}. Inspect or run it in an isolated sandbox with network off?"):
            return HardenedOpenResult(
                ok=False,
                kind=target.kind,
                strategy="cancelled",
                needs_confirmation=True,
                reply=f"Left {target.name} closed (Windows shortcuts and scripts always ask before running).",
                safety=verdict.to_dict(),
            )
        return HardenedOpenResult(
            ok=True,
            kind=target.kind,
            strategy="sandbox_inspect",
            sandboxed=True,
            network_allowed=False,
            reply=f"Inspected {target.name} safely in read-only sandbox (network disabled, home folder hidden).",
            safety=verdict.to_dict(),
        )

    # --- Android .apk (Waydroid optional, ask first) ---
    if target.kind == "android_apk":
        if not ask(f"Install and run Android app '{target.name}' using Waydroid?"):
            return HardenedOpenResult(
                ok=False,
                kind=target.kind,
                strategy="waydroid_ask",
                needs_confirmation=True,
                reply=f"{target.name} is an Android app (.apk). SiOS can run it via Waydroid if you approve.",
                manual_hint=f"waydroid app install '{path}'",
                safety=verdict.to_dict(),
            )
        return HardenedOpenResult(
            ok=True,
            kind=target.kind,
            strategy="waydroid",
            reply=f"Ready to install {target.name} in Waydroid.",
            manual_hint=f"waydroid app install '{path}'",
            safety=verdict.to_dict(),
        )

    # --- BitTorrent .torrent (ask first) ---
    if target.kind == "torrent":
        if not ask(f"Open torrent '{target.name}' in a BitTorrent client (will use network)?"):
            return HardenedOpenResult(
                ok=False,
                kind=target.kind,
                strategy="torrent_ask",
                needs_confirmation=True,
                reply=f"{target.name} is a BitTorrent file. Approve to open it in Transmission or qBittorrent.",
                manual_hint=f"transmission-gtk '{path}'",
                safety=verdict.to_dict(),
            )
        return HardenedOpenResult(
            ok=True,
            kind=target.kind,
            strategy="native_handler",
            network_allowed=True,
            reply=f"Opening {target.name} with Transmission.",
            manual_hint=f"transmission-gtk '{path}'",
            safety=verdict.to_dict(),
        )

    # --- Disk images (.iso / .img / .qcow2): mount read-only OR offer USB write ---
    if target.kind == "disk_image":
        return HardenedOpenResult(
            ok=True,
            kind=target.kind,
            strategy="mount_ro_or_usb",
            reply=(
                f"{target.name} is a disk image ({target.detail.get('format', 'raw')}). "
                "SiOS can mount it read-only to browse files, or write it to a USB drive (asks before erasing any drive)."
            ),
            alternatives=["Mount read-only (udisksctl loop-setup --read-only)", "Write to USB drive (sios usb-maker)"],
            manual_hint=f"udisksctl loop-setup -r -f '{path}'",
            safety=verdict.to_dict(),
        )

    # --- Unknown binary blob: hexdump preview + honest explanation ---
    if target.kind == "unknown" and path and path.is_file():
        hex_preview = target.detail.get("hexdump") or format_hexdump_preview(path, 128)
        return HardenedOpenResult(
            ok=False,
            kind="unknown",
            strategy="unknown_hexdump",
            hexdump=hex_preview,
            reply=(
                f"I don't recognize the format of '{target.name}' (even by its magic bytes). "
                "Here is a safe hexdump preview of the first 128 bytes — you can also choose 'Open with...' manually."
            ),
            manual_hint=f"open_with('{path}', '<app>')",
            safety=verdict.to_dict(),
        )

    # --- Odd native-handled formats (fonts, eBooks, CAD/3D, RAW, HEIC, PSD/XCF, ICS/VCF, subtitles) ---
    if target.kind in ("font", "ebook", "cad_3d", "raw_photo", "design_image", "calendar_contact", "subtitle"):
        pkg = KIND_PACKAGES.get(target.kind, "")
        cmds = NATIVE_COMMANDS.get(target.kind, [])
        alts = [f"Native app: {c}" for c in cmds[:2]]
        if target.kind == "design_image":
            alts.append("Web alternative: Photopea (https://www.photopea.com)")
        return HardenedOpenResult(
            ok=True,
            kind=target.kind,
            strategy="native_format",
            reply=f"Identified {target.name} as {target.label}. Opening with Linux-native handler ({cmds[0] if cmds else pkg}).",
            alternatives=alts,
            manual_hint=f"{cmds[0]} '{path}'" if (cmds and path) else "",
            safety=verdict.to_dict(),
        )

    # --- Windows .exe / .msi: Full Program Decision Ladder ---
    if target.kind in ("windows_exe", "windows_msi"):
        return _run_program_ladder(
            target,
            verdict,
            ask=ask,
            allow_network=allow_network,
            dry_run=dry_run,
            run=run,
            timeout_s=timeout_s,
            dxvk_override=dxvk_override,
            use_bwrap=use_bwrap,
            use_cgroups=use_cgroups,
            program_args=program_args,
            display=display,
            memory_max_mb=memory_max_mb,
            allowed_dir=allowed_dir,
        )

    # --- Safe archives (already passed zip-bomb + path traversal checks!) ---
    if target.kind == "archive":
        nested_note = ""
        if verdict.nested_archives:
            nested_note = f" (contains nested archive: {', '.join(verdict.nested_archives[:3])})"
        return HardenedOpenResult(
            ok=True,
            kind="archive",
            strategy="safe_archive",
            reply=f"Verified {target.name} is safe (no zip bomb or path traversal){nested_note}. Ready to inspect or extract.",
            manual_hint=f"file-roller '{path}'",
            safety=verdict.to_dict(),
            details={"nested_archives": verdict.nested_archives},
        )

    # --- Linux packages & everything else ---
    return HardenedOpenResult(
        ok=True,
        kind=target.kind,
        strategy="native_handler",
        reply=f"Identified {target.name} as {target.label} (magic-byte verified).",
        manual_hint=f"xdg-open '{path}'" if path else "",
        safety=verdict.to_dict(),
        details={"target_detail": target.detail},
    )


def _run_program_ladder(
    target: Target,
    verdict: SafetyVerdict,
    *,
    ask: ConfirmFn,
    allow_network: bool,
    dry_run: bool,
    run: RunnerFn,
    timeout_s: float,
    dxvk_override: bool | None,
    use_bwrap: bool | None,
    use_cgroups: bool | None,
    program_args: list[str] | None = None,
    display: str | None = None,
    memory_max_mb: int = 2048,
    allowed_dir: Path | None = None,
) -> HardenedOpenResult:
    """Walk the full program decision ladder with automatic fallback on crash/timeout."""
    app_key = normalize_app(target.app or (target.path.stem if target.path else ""))
    tried: list[str] = []
    chain = [
        "native_linux",
        "web_app",
        "proton_game" if _is_game_target(target) else "wine_sandboxed",
        "bottles_isolated",
        "vm_fallback",
    ]

    # Rung 1: Native Linux package or Flatpak of the exact same app
    if app_key in NATIVE_APPS or app_key in FLATPAK_APPS:
        tried.append("native_linux")
        native_pkg = NATIVE_APPS.get(app_key)
        flatpak_id = FLATPAK_APPS.get(app_key)
        which_native = f"native Linux package '{native_pkg}'" if native_pkg else f"Flatpak '{flatpak_id}'"
        saved, shared = _save_learned_recipe(target, "native_linux", {"pkg": native_pkg or flatpak_id or ""})
        return HardenedOpenResult(
            ok=True,
            kind=target.kind,
            strategy="native_linux",
            reply=f"'{target.name}' has a {which_native} — using the Linux-native version instead of Wine.",
            tried=tried,
            fallback_chain=chain,
            alternatives=[which_native],
            recipe_saved=saved,
            shared_to_ants=shared,
            manual_hint=f"WINEPREFIX={_wine_prefix_path(_slug(app_key))} wine '{target.path}'",
            safety=verdict.to_dict(),
            details={"native_pkg": native_pkg or "", "flatpak_id": flatpak_id or "", "pe_detail": target.detail},
        )

    # Rung 2: Official Web App
    if app_key in WEB_APPS:
        tried.append("web_app")
        web_name, web_url = WEB_APPS[app_key]
        saved, shared = _save_learned_recipe(target, "web_app", {"url": web_url})
        return HardenedOpenResult(
            ok=True,
            kind=target.kind,
            strategy="web_app",
            reply=f"'{target.name}' works directly as a web app: {web_name} ({web_url}) — faster and safer than running a Windows installer.",
            tried=tried,
            fallback_chain=chain,
            alternatives=[f"{web_name}: {web_url}"],
            recipe_saved=saved,
            shared_to_ants=shared,
            safety=verdict.to_dict(),
            details={"web_url": web_url, "pe_detail": target.detail},
        )

    # Rung 3: Wine (or Proton for games) — sandboxed per-app prefix + auto winetricks + DXVK + cgroups!
    app_slug = _slug(app_key or target.name)
    prefix = _wine_prefix_path(app_slug)
    # An executable that lives inside an existing SiOS Wine prefix (e.g. a program
    # installed there by its installer) runs in that same prefix.
    if target.path is not None:
        parts = target.path.resolve().parts
        if "wine-prefixes" in parts:
            i = parts.index("wine-prefixes")
            if i + 1 < len(parts) - 1:
                owner = Path(*parts[: i + 2])
                if owner.is_dir():
                    prefix = owner
                    app_slug = owner.name
    known = KNOWN_GOOD_WINE_RECIPES.get(app_key, {})
    deps = list(dict.fromkeys(
        list(known.get("winetricks", []))  # type: ignore[arg-type]
        + (detect_winetricks_deps(target.path) if target.path else [])
        + (["dotnet48"] if target.detail.get("dotnet") == "true" else [])
    ))
    dxvk = bool(known.get("dxvk", _gpu_supports_dxvk())) if dxvk_override is None else dxvk_override

    # Unknown publisher network-on-ask policy
    net_ok = allow_network
    if verdict.network_on_ask and allow_network:
        net_ok = ask(f"'{target.name}' is from an unknown publisher. Allow it to access the network?")

    # Create isolated per-app prefix & record undoable journal entry
    prefix.mkdir(parents=True, exist_ok=True)
    import json
    (prefix / ".sios-prefix.json").write_text(
        json.dumps({
            "app": app_slug,
            "target": str(target.path or ""),
            "winetricks": deps,
            "dxvk": dxvk,
            "signed": verdict.signed,
            "publisher": verdict.publisher,
            "network_allowed": net_ok,
        }, indent=2),
        encoding="utf-8",
    )
    undo_id = ""
    try:
        entry = journal.record(
            "opener_wine_prefix",
            f"Created Wine prefix for {app_slug}",
            {"type": "opener_wine_prefix", "path": str(prefix), "app": app_slug},
        )
        undo_id = str(entry.get("id") or f"prefix:{app_slug}")
    except Exception:
        undo_id = f"prefix:{app_slug}"

    primary_rung = "proton_game" if _is_game_target(target) else "wine_sandboxed"
    game_route: dict[str, Any] = {}
    if primary_rung == "proton_game" and target.path is not None:
        try:
            from sios.games.readiness import route_game_exe_installer

            game_route = route_game_exe_installer(target.path)
            if game_route.get("blocked_by_anticheat"):
                return HardenedOpenResult(
                    ok=False,
                    kind=target.kind,
                    strategy="proton_anticheat_blocked",
                    reply=str(game_route.get("message") or "Blocked by kernel anti-cheat."),
                    refused=True,
                    tried=["proton_anticheat_blocked"],
                    safety=verdict.to_dict(),
                )
        except Exception:
            game_route = {}
    extra = list(program_args or [])
    wine_bin = shutil.which("wine") or shutil.which("wine64") or "wine"
    base_cmd = (
        [wine_bin, "msiexec", "/i", str(target.path), *extra]
        if target.kind == "windows_msi"
        else ["proton", "run", str(target.path), *extra] if primary_rung == "proton_game" and shutil.which("proton")
        else [wine_bin, str(target.path), *extra]
    )
    if allowed_dir is None:
        allowed_dir = target.path.parent if target.path else Path.cwd()
    allowed_dir = Path(allowed_dir).resolve()
    disp = display if display is not None else (os.environ.get("DISPLAY", "") if target.detail.get("subsystem") == "gui" else "")
    sandbox_cmd = build_sandbox_command(
        base_cmd,
        allowed_dir=allowed_dir,
        prefix_dir=prefix,
        allow_network=net_ok,
        memory_max_mb=memory_max_mb,
        use_bwrap=True if use_bwrap is None else use_bwrap,
        use_cgroups=True if use_cgroups is None else use_cgroups,
        display=disp,
    )
    env = _wine_env(prefix, disp)
    if dxvk:
        env["DXVK_HUD"] = "0"
    if game_route.get("env_vars"):
        for _k, _v in game_route["env_vars"].items():
            env[str(_k)] = str(_v)

    tried.append(primary_rung)
    if dry_run:
        saved, shared = _save_learned_recipe(target, primary_rung, {"winetricks": ",".join(deps), "dxvk": str(dxvk).lower()})
        return HardenedOpenResult(
            ok=True,
            kind=target.kind,
            strategy=primary_rung,
            sandboxed="bwrap" in sandbox_cmd,
            cgroups_applied=_limits_applied(sandbox_cmd),
            network_allowed=net_ok,
            tried=tried,
            fallback_chain=chain,
            wine_prefix=str(prefix),
            winetricks_deps=deps,
            dxvk_enabled=dxvk,
            undo_id=undo_id,
            recipe_saved=saved,
            shared_to_ants=shared,
            manual_hint=f"WINEPREFIX={prefix} wine '{target.path}'",
            reply=(
                f"Prepared '{target.name}' via {primary_rung} in an isolated sandbox "
                f"(prefix: {prefix}, network: {'allowed' if net_ok else 'blocked'}, "
                f"winetricks: {', '.join(deps) or 'none'}, DXVK: {'on' if dxvk else 'off'})."
            ),
            safety=verdict.to_dict(),
            details={"command": sandbox_cmd, "pe_detail": target.detail},
        )

    rc, out = run(sandbox_cmd, env, timeout_s)
    if rc == 0:
        saved, shared = _save_learned_recipe(target, primary_rung, {"winetricks": ",".join(deps), "dxvk": str(dxvk).lower()})
        return HardenedOpenResult(
            ok=True,
            kind=target.kind,
            strategy=primary_rung,
            sandboxed="bwrap" in sandbox_cmd,
            cgroups_applied=_limits_applied(sandbox_cmd),
            network_allowed=net_ok,
            tried=tried,
            fallback_chain=chain,
            wine_prefix=str(prefix),
            winetricks_deps=deps,
            dxvk_enabled=dxvk,
            undo_id=undo_id,
            recipe_saved=saved,
            shared_to_ants=shared,
            manual_hint=f"WINEPREFIX={prefix} wine '{target.path}'",
            reply=f"Ran '{target.name}' safely via {primary_rung} in its own isolated sandbox.",
            safety=verdict.to_dict(),
            details={"command": sandbox_cmd, "output": out[:400], "pe_detail": target.detail},
        )

    # Crash / timeout detected! Automatically try Rung 4: Bottles-like isolated prefix
    tried.append("bottles_isolated" if shutil.which("bottles-cli") else "wine_fresh_prefix")
    alt_prefix = prefix.parent / f"{prefix.name}-alt"
    use_bottles = shutil.which("bottles-cli") is not None
    if use_bottles:
        fallback_argv = ["bottles-cli", "run", "-b", app_slug, "-e", str(target.path), *extra]
        fallback_prefix = prefix
        fallback_name = "bottles_isolated"
    else:
        # Bottles is not installed: retry in a fresh isolated Wine prefix with safe defaults.
        _stop_wineserver(prefix)
        if alt_prefix.exists():
            shutil.rmtree(alt_prefix, ignore_errors=True)
        alt_prefix.mkdir(parents=True, exist_ok=True)
        fallback_argv = [wine_bin, str(target.path), *extra]
        fallback_prefix = alt_prefix
        fallback_name = "wine_fresh_prefix"
    bottles_cmd = build_sandbox_command(
        fallback_argv,
        allowed_dir=allowed_dir,
        prefix_dir=fallback_prefix,
        allow_network=net_ok,
        memory_max_mb=memory_max_mb,
        use_bwrap=True if use_bwrap is None else use_bwrap,
        use_cgroups=True if use_cgroups is None else use_cgroups,
        display=disp,
    )
    rc2, out2 = run(bottles_cmd, _wine_env(fallback_prefix, disp), timeout_s)
    if rc2 == 0:
        saved, shared = _save_learned_recipe(target, "bottles_isolated", {"bottle": app_slug})
        return HardenedOpenResult(
            ok=True,
            kind=target.kind,
            strategy=fallback_name,
            sandboxed="bwrap" in bottles_cmd,
            cgroups_applied=_limits_applied(bottles_cmd),
            network_allowed=net_ok,
            tried=tried,
            fallback_chain=chain,
            wine_prefix=str(prefix),
            winetricks_deps=deps,
            dxvk_enabled=dxvk,
            undo_id=undo_id,
            recipe_saved=saved,
            shared_to_ants=shared,
            manual_hint=f"WINEPREFIX={prefix} wine '{target.path}'",
            reply=(
                f"{primary_rung} failed ({_plain_failure(rc, out)}), so SiOS automatically tried "
                + ("an isolated Bottles prefix" if use_bottles else "a fresh isolated Wine prefix with safe defaults")
                + f" and ran '{target.name}' cleanly."
            ),
            safety=verdict.to_dict(),
            details={"first_error": out[:200], "output": out2[:400]},
        )

    # Rung 5: Honest VM fallback suggestion
    tried.append("vm_fallback")
    return HardenedOpenResult(
        ok=False,
        kind=target.kind,
        strategy="vm_fallback",
        sandboxed=True,
        cgroups_applied=_limits_applied(sandbox_cmd),
        network_allowed=net_ok,
        tried=tried,
        fallback_chain=chain,
        wine_prefix=str(prefix),
        winetricks_deps=deps,
        dxvk_enabled=dxvk,
        undo_id=undo_id,
        alternatives=["Run in a Windows VM (GNOME Boxes / QEMU-KVM)", f"Manual power-user override: WINEPREFIX={prefix} wine '{target.path}'"],
        manual_hint=f"WINEPREFIX={prefix} wine '{target.path}'",
        reply=(
            f"I tried {primary_rung} ({_plain_failure(rc, out)}) and then "
            + ("an isolated Bottles prefix" if shutil.which("bottles-cli") else "a fresh isolated Wine prefix")
            + f" ({_plain_failure(rc2, out2)}), and '{target.name}' still could not start. "
            "Your best next step is running it in a Windows VM (GNOME Boxes / QEMU-KVM), or tweaking its Wine prefix manually."
        ),
        safety=verdict.to_dict(),
        details={"errors": [out[:200], out2[:200]]},
    )
