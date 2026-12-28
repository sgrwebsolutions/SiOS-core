"""The open-anything ladder.

Walk strategies from cheapest and most native to last resort, verify that
each one really worked, and fall through on failure. Remember what worked
as a local recipe, and reuse it next time.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from sios import journal
from sios.opener import recipes
from sios.opener.catalog import (
    EQUIVALENTS,
    FLATPAK_APPS,
    HEADLESS_CHECKS,
    KIND_PACKAGES,
    MAC_ALTERNATIVES,
    NATIVE_APPS,
    NATIVE_COMMANDS,
    NATIVE_HANDLERS,
)
from sios.opener.detect import Target, detect, normalize_app
from sios.opener.system import RealSystem, get_system, opener_dir, simulated
from sios.paths import sios_home

VERIFY_WAIT = float(os.environ.get("SIOS_OPEN_WAIT", "4"))

STRATEGY_WORDS = {
    "installed": "an app already on this computer",
    "native_package": "a native Linux app",
    "equivalent": "a Linux alternative",
    "wine": "Windows compatibility (Wine)",
    "flatpak": "Flatpak",
    "alternative": "a suggestion",
}


@dataclass
class Outcome:
    ok: bool
    reason: str = ""
    how: str = ""
    isolation: str = ""
    packages: list[str] = field(default_factory=list)
    settings: dict[str, str] = field(default_factory=dict)


@dataclass
class Result:
    reply: str
    ok: bool
    strategy: str = ""
    target: Target | None = None
    tried: list[str] = field(default_factory=list)
    needs_confirmation: str = ""
    isolation: str = ""
    details: dict[str, Any] = field(default_factory=dict)


Confirm = Callable[[str], bool]


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "app").lower()).strip("-") or "app"


class Opener:
    def __init__(self, system: RealSystem | None = None, confirm: Confirm | None = None, assume_yes: bool = False) -> None:
        self.sys = system or get_system()
        self.confirm = confirm
        self.assume_yes = assume_yes

    # ------------------------------------------------------------ public
    def open(self, request: str, *, launch: bool = True) -> Result:
        target = detect(request)
        if target.kind == "missing":
            return Result(f"I couldn't find a file called {target.app}. Tell me where it is and I'll open it.", False, target=target)
        if target.kind == "app" and target.app in {"this", "that", "it", ""}:
            newest = self._newest_file()
            if newest is None:
                return Result("Which file should I open? Tell me its name.", False, target=target)
            target = detect(str(newest))
        if target.path:
            from sios.security.guard import is_secret_path

            blocked_sec, why_sec = is_secret_path(target.path)
            if blocked_sec:
                return Result(f"Refused: {why_sec}.", False, target=target)
        if target.path and target.path.is_file():
            from sios.opener.security import scan_file_safety
            _verdict = scan_file_safety(target.path, detected_kind=target.kind)
            if _verdict.action == "refuse":
                return Result(_verdict.explanation, False, strategy="refused_safety", target=target, details={"safety": _verdict.to_dict()})
        tried: list[str] = []
        notes: list[str] = []

        # 0. A recipe that worked before, or a sealed Hive recipe for this target.
        recipe = recipes.load_recipes().get(target.key)
        source = "remembered"
        if recipe is None:
            try:
                from sios.opener.hiverecipes import find_sealed_recipe

                recipe = find_sealed_recipe(target.key)
                source = "hive"
            except Exception:
                recipe = None
        if recipe:
            recipe = {k: v for k, v in recipe.items() if k not in {"saved", "hive_packet"}}
        if recipe and recipes.validate_recipe(recipe, check_repo=False)[0]:
            tried.append(f"recipe ({source}): {recipe['strategy']}")
            outcome = self._run_strategy(recipe["strategy"], target, recipe, launch=launch)
            if outcome.ok:
                return self._success(target, recipe["strategy"], outcome, tried, recipe_source=source, launch=launch)
            if source == "remembered":
                recipes.forget_recipe(target.key)

        for strategy in self._ladder(target):
            tried.append(strategy)
            outcome = self._run_strategy(strategy, target, None, launch=launch)
            if outcome.ok:
                return self._success(target, strategy, outcome, tried, launch=launch)
            if outcome.reason:
                notes.append(outcome.reason)
            if outcome.how == "declined":
                return Result("Okay, I won't run it.", False, target=target, tried=tried)
        return self._fallback(target, tried, notes)

    # ------------------------------------------------------------ ladder
    def _ladder(self, t: Target) -> list[str]:
        k = t.kind
        if k == "app":
            return ["installed", "native_package", "equivalent", "wine", "flatpak"]
        if k in {"windows_exe", "windows_msi"}:
            return ["equivalent", "wine"]
        if k in {"macos_dmg", "macos_pkg", "macos_app"}:
            return ["equivalent"]
        if k == "appimage":
            return ["installed"]
        if k in {"deb", "flatpakref", "rpm"}:
            return ["native_package"]
        if k in {"linux_elf", "shell_script"}:
            return ["installed"]
        return ["installed", "native_package"]

    def _run_strategy(self, strategy: str, t: Target, recipe: dict[str, Any] | None, *, launch: bool = True) -> Outcome:
        try:
            if strategy == "installed":
                return self._installed(t, launch=launch)
            if strategy == "native_package":
                return self._native_package(t, recipe, launch=launch)
            if strategy == "equivalent":
                return self._equivalent(t, recipe, launch=launch)
            if strategy == "wine":
                return self._wine(t, recipe)
            if strategy == "flatpak":
                return self._flatpak(t, launch=launch)
        except Exception as exc:  # never crash the chat
            return Outcome(False, f"{strategy} failed: {exc}")
        return Outcome(False, "")

    # ------------------------------------------------------------ helpers
    def _newest_file(self) -> Path | None:
        from sios.toolkit import user_home

        best: tuple[float, Path] | None = None
        for folder in (Path.cwd(), user_home() / "Downloads"):
            try:
                for p in folder.iterdir():
                    if p.is_file() and not p.name.startswith("."):
                        m = p.stat().st_mtime
                        if best is None or m > best[0]:
                            best = (m, p)
            except OSError:
                continue
        return best[1] if best else None

    def _launch_and_verify(self, argv: list[str], strategy: str, env: dict[str, str] | None = None, cwd: Path | None = None, wait: float | None = None) -> tuple[bool, str]:
        env = dict(env or {})
        env["SIOS_OPEN_STRATEGY"] = strategy
        before = self.sys.windows()
        logs = opener_dir() / "logs"
        logs.mkdir(exist_ok=True)
        handle = self.sys.launch(argv, env=env, cwd=cwd, log=logs / f"{strategy}.log")
        ok, why = self.sys.check_alive(handle, VERIFY_WAIT if wait is None else wait, before)
        return ok, why

    def _headless_ok(self, t: Target) -> tuple[bool, str]:
        assert t.path is not None
        if t.kind == "text":
            try:
                with t.path.open("rb") as fh:
                    fh.read(65536).decode("utf-8")
                return True, "the text is readable"
            except (OSError, UnicodeDecodeError):
                return False, "the text could not be read"
        for cmd in HEADLESS_CHECKS.get(t.kind, []):
            if self.sys.which(cmd):
                if simulated():
                    return True, f"checked with {cmd}"
                args = [cmd, str(t.path)] + (["-"] if cmd == "pdftotext" else ["-l"] if cmd == "unzip" and t.path.suffix.lower() == ".zip" else [])
                if cmd == "unzip" and t.path.suffix.lower() != ".zip":
                    continue
                code, _ = self.sys.run(args, timeout=60)
                if code == 0:
                    return True, f"checked with {cmd}"
        return False, ""

    # ------------------------------------------------------------ strategies
    def _installed(self, t: Target, *, launch: bool = True) -> Outcome:
        assert t.path is not None or t.kind == "app"
        if t.kind == "app":
            name = normalize_app(t.app)
            pkg = NATIVE_APPS.get(name, name.replace(" ", "-"))
            cmd = self.sys.which(pkg) or self.sys.which(name)
            if cmd and (self.sys.has_display() or simulated()):
                if not launch:
                    return Outcome(True, "already installed", how=pkg, settings={"already_installed": "true"})
                ok, why = self._launch_and_verify([cmd], "installed")
                return Outcome(ok, "" if ok else why, how=pkg)
            if self.sys.package_installed(pkg):
                if not launch:
                    return Outcome(True, "already installed", how=pkg, settings={"already_installed": "true"})
                if not self.sys.has_display():
                    return Outcome(False, f"{pkg} is installed but there is no screen to show it")
                ok, why = self._launch_and_verify([pkg], "installed")
                return Outcome(ok, "" if ok else why, how=pkg)
            fp_id = FLATPAK_APPS.get(name)
            if fp_id and self.sys.flatpak_installed(fp_id):
                if not launch:
                    return Outcome(True, "already installed", how=fp_id, settings={"already_installed": "true", "flatpak_id": fp_id})
                if not self.sys.has_display() and not simulated():
                    return Outcome(False, f"{fp_id} is installed but there is no screen to show it")
                ok, why = self._launch_and_verify(["flatpak", "run", fp_id], "installed")
                return Outcome(ok, "" if ok else why, how=fp_id, settings={"flatpak_id": fp_id})
            return Outcome(False, "")
        path = t.path
        assert path is not None
        if t.kind == "appimage":
            if not os.access(path, os.X_OK) and not simulated():
                try:
                    path.chmod(path.stat().st_mode | 0o100)
                except OSError:
                    return Outcome(False, "the AppImage could not be made runnable")
            ok, why = self._launch_and_verify([str(path)], "installed", cwd=path.parent)
            return Outcome(ok, "" if ok else why, how="AppImage")
        if t.kind in {"linux_elf", "shell_script"}:
            if not self._ask(f"{path.name} is a program from a download. May I run it?"):
                return Outcome(False, "", how="declined")
            if not os.access(path, os.X_OK):
                return Outcome(False, "the program is not marked as runnable")
            ok, why = self._launch_and_verify([str(path)], "installed", cwd=path.parent)
            return Outcome(ok, "" if ok else why, how="Linux")
        if not self.sys.has_display():
            ok, why = self._headless_ok(t)
            if ok:
                return Outcome(True, why, how="headless check")
            return Outcome(False, "there is no screen to open it on")
        # default app from the desktop, then known native handlers
        candidates: list[list[str]] = []
        if self.sys.which("xdg-open"):
            candidates.append(["xdg-open", str(path)])
        for cmd in NATIVE_COMMANDS.get(t.kind, []):
            if self.sys.which(cmd):
                candidates.append([cmd, str(path)])
        if simulated():
            candidates = [["xdg-open", str(path)]] if t.kind in NATIVE_HANDLERS else []
        for argv in candidates[:3]:
            ok, why = self._launch_and_verify(argv, "installed")
            if ok:
                default = self.sys.desktop_default(path) if argv[0] == "xdg-open" else None
                how = (default or argv[0]).replace(".desktop", "")
                return Outcome(True, why, how=how)
        return Outcome(False, "")

    def _native_package(self, t: Target, recipe: dict[str, Any] | None, *, launch: bool = True) -> Outcome:
        if t.kind == "deb" and t.path is not None:
            return self._install_deb(t)
        if t.kind in {"rpm", "flatpakref"}:
            return Outcome(False, "")
        if t.kind == "app":
            name = normalize_app(t.app)
            pkg = (recipe or {}).get("package") or NATIVE_APPS.get(name)
            if not pkg and re.fullmatch(r"[a-z0-9][a-z0-9.+-]*", name):
                pkg = name if self.sys.package_available(name) else None
            label = t.app
        else:
            pkg = (recipe or {}).get("package") or KIND_PACKAGES.get(t.kind)
            label = t.label
        if not pkg or self.sys.package_installed(pkg) or not self.sys.package_available(pkg):
            return Outcome(False, "")
        ok, why = self.sys.install(pkg)  # trusted: official distro repository
        if not ok:
            return Outcome(False, f"could not install {pkg}: {why}")
        if t.kind == "app":
            if not launch or not self.sys.has_display():
                return Outcome(True, "installed", how=pkg, packages=[pkg])
            ok, why = self._launch_and_verify([pkg], "native_package")
            return Outcome(ok, "" if ok else why, how=pkg, packages=[pkg])
        again = self._open_with_package(t, pkg)
        again.packages = [pkg]
        if again.ok and not again.how:
            again.how = pkg
        return again

    def _open_with_package(self, t: Target, pkg: str) -> Outcome:
        """Open a file with a package that was just installed."""
        assert t.path is not None
        if not self.sys.has_display():
            ok, why = self._headless_ok(t)
            return Outcome(ok, why, how="headless check" if ok else "")
        commands = [pkg] + [c for c in NATIVE_COMMANDS.get(t.kind, []) if c != pkg]
        last = ""
        for cmd in commands:
            if not simulated() and not self.sys.which(cmd):
                continue
            ok, why = self._launch_and_verify([cmd, str(t.path)], "native_package")
            if ok:
                return Outcome(True, why, how=pkg)
            last = why
        if self.sys.which("xdg-open") or simulated():
            ok, why = self._launch_and_verify(["xdg-open", str(t.path)], "native_package")
            if ok:
                return Outcome(True, why, how=pkg)
            last = why
        return Outcome(False, last)

    def _install_deb(self, t: Target) -> Outcome:
        assert t.path is not None
        question = f"{t.path.name} is a software package from a download. May I install it?"
        if not self._ask(question):
            return Outcome(False, "", how="declined")
        return Outcome(False, "installing downloaded .deb files is not automatic yet")

    def _equivalent(self, t: Target, recipe: dict[str, Any] | None, *, launch: bool = True) -> Outcome:
        if t.kind in {"windows_exe", "windows_msi"}:
            # Same app with a native Linux package? (e.g. PuTTY, 7-Zip)
            name = normalize_app(t.app)
            pkg = NATIVE_APPS.get(name)
            if not pkg and name in EQUIVALENTS and EQUIVALENTS[name][0]:
                pkg = EQUIVALENTS[name][0] if name in {"7-zip", "7zip", "putty"} else None
            if pkg and (self.sys.package_installed(pkg) or self.sys.package_available(pkg)):
                if not self.sys.package_installed(pkg):
                    ok, why = self.sys.install(pkg)
                    if not ok:
                        return Outcome(False, "")
                if t.kind == "windows_msi" or "setup" in t.path.name.lower() if t.path else False:
                    return Outcome(True, "installed", how=f"{pkg} (the Linux version)", packages=[pkg] if pkg else [])
                ok, why = self._launch_and_verify([pkg], "equivalent")  # the Linux build of the app itself
                if ok:
                    return Outcome(True, why, how=f"{pkg} (the Linux version)")
            return Outcome(False, "")
        if t.kind in {"macos_dmg", "macos_pkg", "macos_app"}:
            return Outcome(False, "")  # explained in fallback
        if t.kind == "app":
            name = normalize_app(t.app)
            if (recipe or {}).get("package"):
                pkg, alt = recipe["package"], recipe.get("alternative") or recipe["package"]
            elif name in EQUIVALENTS and EQUIVALENTS[name][0]:
                pkg, alt, _ = EQUIVALENTS[name]
            else:
                return Outcome(False, "")
            if not (self.sys.package_installed(pkg) or self.sys.package_available(pkg)):
                return Outcome(False, "")
            installed_now = []
            if not self.sys.package_installed(pkg):
                ok, why = self.sys.install(pkg)
                if not ok:
                    return Outcome(False, f"could not install {pkg}: {why}")
                installed_now = [pkg]
            if launch and self.sys.has_display():
                self._launch_and_verify([pkg], "equivalent")
            return Outcome(
                True,
                "installed" if installed_now else "already installed",
                how=alt,
                packages=installed_now,
                settings={"package": pkg, "substitute": alt},
            )
        return Outcome(False, "")

    def _flatpak(self, t: Target, *, launch: bool = True) -> Outcome:
        if t.kind != "app" or not self.sys.flatpak_available():
            return Outcome(False, "")
        name = normalize_app(t.app)
        app_id = FLATPAK_APPS.get(name)
        if not app_id:
            return Outcome(False, "")
        installed_now: list[str] = []
        if not self.sys.flatpak_installed(app_id):
            ok, why = self.sys.flatpak_install(app_id)
            if not ok:
                return Outcome(False, f"could not install {app_id} via Flatpak: {why}")
            installed_now = [app_id]
        if not launch or not self.sys.has_display():
            return Outcome(
                True,
                "installed" if installed_now else "already installed",
                how=app_id,
                packages=installed_now,
                settings={"flatpak_id": app_id},
            )
        ok, why = self._launch_and_verify(["flatpak", "run", app_id], "flatpak")
        return Outcome(ok, "" if ok else why, how=app_id, packages=installed_now, settings={"flatpak_id": app_id})

    # ------------------------------------------------------------ wine
    def _wine(self, t: Target, recipe: dict[str, Any] | None) -> Outcome:
        if t.kind == "app":
            return Outcome(False, "")  # no download of Windows apps in v1
        assert t.path is not None
        arch = t.detail.get("arch", "")
        if not self.sys.wine_available():
            if not self.sys.package_available("wine"):
                return Outcome(False, "Windows compatibility (Wine) is not available")
            ok, why = self.sys.install("wine")  # trusted: Wine from the distro
            if not ok or (not simulated() and not self.sys.wine_available()):
                return Outcome(False, f"could not install Wine: {why}")
        if arch == "x86" and not simulated() and not self._wine32_available():
            return Outcome(False, "this is an older 32-bit Windows program, and 32-bit Wine support is not installed")
        if not self._ask(f"{t.path.name} is a Windows program from a download. May I run it in a protected space?"):
            return Outcome(False, "", how="declined")

        slug = _slug(t.app or t.path.stem)
        managed = sios_home() / "opener" / "wine" / slug
        prefix = managed / "prefix"
        new_prefix = not prefix.exists()
        managed.mkdir(parents=True, exist_ok=True)
        folder = t.path.parent.resolve()
        wine = self.sys.which("wine") or self.sys.which("wine64") or "wine"
        settings = dict((recipe or {}).get("wine") or {})
        env = {"WINEPREFIX": str(prefix), "WINEDEBUG": "-all"}
        if settings.get("windows_version"):
            env["WINEDLLOVERRIDES"] = ""  # placeholder: version set with winecfg below

        isolation = "per-app Wine prefix"
        argv: list[str]
        if self.sys.bwrap_available() and not simulated():
            argv = self._bwrap(folder, managed) + [wine, str(t.path)]
            isolation = "bubblewrap sandbox + per-app Wine prefix (home folder hidden)"
        elif simulated():
            argv = [wine, str(t.path)]
            isolation = "bubblewrap sandbox + per-app Wine prefix (simulated)"
        else:
            argv = [wine, str(t.path)]
            isolation = "per-app Wine prefix only (no bubblewrap)"
        if not simulated():
            boot_env = dict(env)
            self.sys.run((argv[:-2] + [wine, "wineboot", "-i"]) if argv[0] == "bwrap" else [wine, "wineboot", "-i"], timeout=300, env=boot_env)
            if settings.get("windows_version"):
                self.sys.run([wine, "winecfg", "-v", settings["windows_version"]], timeout=120, env=boot_env)
        if new_prefix:
            journal.record(
                "wine_prefix",
                f"Created a Windows compatibility space for {slug}",
                {"type": "opener_folder", "path": str(managed), "message": "Removed the Windows compatibility space."},
            )
        ok, why = self._launch_and_verify(argv, "wine", env=env, cwd=folder, wait=max(VERIFY_WAIT, 6))
        return Outcome(ok, "" if ok else why, how="wine", isolation=isolation, settings=settings)

    @staticmethod
    def _wine32_available() -> bool:
        return Path("/usr/lib/wine/i386-windows").exists() or Path("/usr/lib/i386-linux-gnu/wine").exists()

    @staticmethod
    def _bwrap(folder: Path, managed: Path) -> list[str]:
        """bubblewrap: system read-only, home hidden, only the file's folder and the
        managed folder writable. IPC is shared because Wine windows need X shared memory."""
        args = [
            "bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/home", "--tmpfs", "/root", "--tmpfs", "/tmp", "--tmpfs", "/workspace",
            "--bind", str(managed), str(managed),
        ]
        if folder != managed and str(folder) not in {"/", "/home", "/tmp", "/workspace"}:
            args += ["--bind", str(folder), str(folder)]
        if Path("/tmp/.X11-unix").exists():
            args += ["--ro-bind", "/tmp/.X11-unix", "/tmp/.X11-unix"]
        args += [
            "--unshare-user", "--unshare-pid", "--unshare-uts", "--die-with-parent",
            "--setenv", "HOME", str(managed), "--chdir", str(folder),
        ]
        return args

    def _ask(self, question: str) -> bool:
        if self.assume_yes:
            return True
        if self.confirm is None:
            return False
        return bool(self.confirm(question))

    _APP_DISPLAY_NAMES: dict[str, str] = {
        "steam": "Steam",
        "gimp": "GIMP",
        "vlc": "VLC",
        "obs": "OBS Studio",
        "obs-studio": "OBS Studio",
        "vscode": "VS Code",
        "code": "VS Code",
        "firefox": "Firefox",
        "firefox-esr": "Firefox",
        "chromium": "Chromium",
        "chrome": "Chrome",
        "libreoffice": "LibreOffice",
        "blender": "Blender",
        "discord": "Discord",
        "spotify": "Spotify",
        "kdenlive": "Kdenlive",
        "audacity": "Audacity",
        "inkscape": "Inkscape",
        "krita": "Krita",
        "lutris": "Lutris",
        "heroic": "Heroic",
        "telegram": "Telegram",
        "signal": "Signal",
        "thunderbird": "Thunderbird",
        "minecraft": "Minecraft",
        "zoom": "Zoom",
        "slack": "Slack",
        "notion": "Notion",
    }

    @classmethod
    def _display_app_name(cls, app: str) -> str:
        raw = str(app or "").strip()
        if not raw:
            return "App"
        low = raw.lower()
        if low in cls._APP_DISPLAY_NAMES:
            return cls._APP_DISPLAY_NAMES[low]
        if raw.islower():
            return raw.title()
        return raw

    # ------------------------------------------------------------ replies
    def _success(self, t: Target, strategy: str, o: Outcome, tried: list[str], recipe_source: str = "", *, launch: bool = True) -> Result:
        name = t.name
        app_display = self._display_app_name(t.app)
        undo = " Undo anytime." if o.packages or strategy == "wine" else ""
        if t.kind == "app" and strategy == "equivalent":
            reply = f"{app_display} isn't available for Linux, so I set up {o.how} instead.{undo}"
        elif t.kind in {"windows_exe", "windows_msi"} and strategy == "equivalent":
            reply = f"{name} has a Linux version, so I used {o.how}.{undo}"
        elif strategy == "wine":
            verb = "Ran" if t.kind == "windows_msi" else "Opened"
            reply = f"{verb} {name} using Windows compatibility (Wine).{undo}"
        elif strategy == "native_package" and o.packages:
            if not launch and t.kind == "app":
                reply = f"Installed {app_display} ({o.how or o.packages[0]}).{undo}"
            else:
                reply = f"Opened {name} with {o.how or o.packages[0]}, which I installed for you.{undo}"
        elif strategy == "flatpak":
            if not launch and t.kind == "app":
                reply = f"Installed {app_display} via Flatpak ({o.how}).{undo}"
            else:
                reply = f"Opened {app_display} via Flatpak ({o.how}).{undo}"
        elif o.how == "headless check":
            reply = f"Checked {name}: it opens fine ({o.reason}). There is no screen here to show it."
        elif t.kind == "app":
            if not launch:
                reply = f"{app_display} is already installed and ready."
            else:
                reply = f"Opened {app_display}."
        else:
            reply = f"Opened {name} with {o.how or 'the usual app'}."
        if recipe_source == "hive":
            reply += " I used a recipe other SiOS computers tested."
        if not recipe_source:
            self._remember(t, strategy, o)
        return Result(
            reply,
            True,
            strategy=strategy,
            target=t,
            tried=tried,
            isolation=o.isolation,
            details={
                "reason": o.reason,
                "how": o.how,
                "packages": list(o.packages),
                "settings": dict(o.settings),
                "substitute": o.how if strategy == "equivalent" else "",
                "already_installed": o.reason == "already installed",
                "launched": bool(launch),
            },
        )

    def _remember(self, t: Target, strategy: str, o: Outcome) -> None:
        if strategy not in recipes.STRATEGIES or t.kind not in recipes.TARGET_KINDS:
            return
        recipe: dict[str, Any] = {
            "target": t.key,
            "target_kind": t.kind,
            "strategy": strategy,
            "verified_tier": recipes.hardware_class(),
            "title": f"How to open {t.key}",
        }
        pkg = o.settings.get("package") or (o.packages[0] if o.packages else "")
        if pkg:
            recipe["package"] = pkg
        if strategy == "wine":
            recipe["wine"] = {k: v for k, v in o.settings.items() if k in recipes.WINE_SETTINGS}
        if recipes.validate_recipe(recipe, check_repo=False)[0]:
            recipes.save_recipe(recipe)

    def _fallback(self, t: Target, tried: list[str], notes: list[str]) -> Result:
        name = t.name
        k = t.kind
        if k in {"macos_dmg", "macos_pkg", "macos_app"}:
            app = normalize_app(t.app)
            alt = MAC_ALTERNATIVES.get(app) or (EQUIVALENTS.get(app, (None, "", None))[1] if app in EQUIVALENTS else "")
            base = "Mac apps can't run on Linux (Apple only allows macOS on Apple computers)"
            if alt:
                reply = f"{base}, but the closest option for {name} is {alt}."
            else:
                reply = f"{base}, and I couldn't find a Linux or Windows version of {t.app or name}; tell me what you want to do with it and I'll suggest the closest app."
        elif k == "app":
            app = normalize_app(t.app)
            eq = EQUIVALENTS.get(app)
            if eq and eq[2]:
                reply = f"{t.app.title()} isn't available for Linux here, but you can use {eq[1]} instead, or its web version at {eq[2]}."
            elif eq:
                reply = f"{t.app.title()} isn't available for Linux here, but {eq[1]} does the same job."
            else:
                reply = f"I couldn't find {t.app} for Linux yet. Tell me what you want to do with it and I'll suggest the closest app."
        elif k in {"windows_exe", "windows_msi"}:
            why = "; ".join(n for n in notes if n)
            reply = f"I couldn't open {name} yet" + (f" because {why}" if why else "") + ". If you trust where it came from, tell me and I'll try again."
        elif k in {"linux_elf", "shell_script"}:
            reply = f"{name} is a program. For safety I don't run downloaded programs directly; tell me what it should do and I'll find a safe way."
        else:
            reply = f"I couldn't open {name} with the apps on this computer yet. Tell me what you want to do with it and I'll find the closest option."
        return Result(reply, False, strategy="alternative", target=t, tried=tried, details={"notes": notes})


def open_anything(request: str, confirm: Confirm | None = None, assume_yes: bool = False, *, launch: bool = True) -> Result:
    res = Opener(confirm=confirm, assume_yes=assume_yes).open(request, launch=launch)
    if res.ok:
        try:
            from sios.core.continuity_engine import record_activity_safe

            t = res.target
            kind = "file" if (t is not None and t.path) else "app"
            target_str = str(t.path) if (t is not None and t.path) else str(request or "").strip()
            title = (t.path.name if (t is not None and t.path) else (t.app if t is not None and t.app else str(request or "").strip()))
            record_activity_safe(kind, title or "Opened item", target=target_str, intent="open_anything")
        except Exception:
            pass
    return res
