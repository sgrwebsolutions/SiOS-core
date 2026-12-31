"""The open-anything ladder.

Walk strategies from cheapest and most native to last resort, verify that
each one really worked, and fall through on failure. Remember what worked
as a local recipe, and reuse it next time.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tarfile
import zipfile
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
    WEB_APPS,
)
from sios.opener.detect import Target, detect, inspect_windows_compatibility, normalize_app
from sios.opener.system import RealSystem, get_system, opener_dir, simulated
from sios.paths import sios_home

VERIFY_WAIT = float(os.environ.get("SIOS_OPEN_WAIT", "4"))

STRATEGY_WORDS = {
    "installed": "an app already on this computer",
    "native_package": "a native Linux app",
    "equivalent": "a Linux alternative",
    "wine": "Windows compatibility (Wine)",
    "flatpak": "Flatpak",
    "web_app": "the web app",
    "archive": "safe archive extraction",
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
        if target.kind == "ambiguous":
            return self._disambiguate(target)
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
                explanation = _verdict.explanation
                if _verdict.is_mislabeled and "next step" not in explanation.lower():
                    explanation += (
                        " Next step: if you trust where it came from, download it again under its real name,"
                        " or tell me what you expected it to be and I'll check it."
                    )
                return Result(explanation, False, strategy="refused_safety", target=target, details={"safety": _verdict.to_dict()})
            special = self._special_kind(target)
            if special is not None:
                return special
            if target.detail.get("broken") == "true":
                return self._broken_file_result(target)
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
            if outcome.how == "unsupported_windows":
                next_step = str(outcome.settings.get("next_step") or "Look for a native Linux or Flatpak equivalent.")
                return Result(
                    f"{outcome.reason} Next step: {next_step}",
                    False,
                    strategy="unsupported_windows",
                    target=target,
                    tried=tried,
                    details={
                        "unsupported_reason": str(outcome.settings.get("unsupported_reason") or ""),
                        "detail": str(outcome.settings.get("detail") or ""),
                        "next_step": next_step,
                    },
                )
            if outcome.how == "declined":
                return Result("Okay, I won't run it.", False, target=target, tried=tried)
        return self._fallback(target, tried, notes)

    @staticmethod
    def _mac_contents_note(t: Target) -> str:
        """Honest note about what is inside a Mac disk image, listing only (no extraction, no running)."""
        if t.path is None or not t.path.is_file() or t.kind == "macos_app":
            return ""
        from sios.opener.reliability import list_archive_members

        members = [n for n, _ in list_archive_members(t.path)]
        docs = [
            n for n in members
            if n.lower().endswith((".pdf", ".txt", ".rtf", ".png", ".jpg", ".jpeg", ".zip", ".docx"))
            and not n.startswith((".", "__MACOSX"))
        ]
        if docs:
            shown = ", ".join(Path(d).name for d in docs[:3])
            return f"Inside I can see {shown}; say 'extract {t.path.name}' if you want those files unpacked."
        if members:
            return "I could list what is inside, but it only holds Mac program files, which can't run here."
        return "I couldn't read what is inside this image (it may use a compressed format 7-Zip can't open)."

    # ------------------------------------------------------------ reliability (ADR 0196)
    def _special_kind(self, t: Target) -> Result | None:
        """Clear, helpful routes for Android apps, Java apps, Windows scripts and archives with programs."""
        if t.path is None:
            return None
        name = t.path.name
        if t.kind == "android_apk":
            return Result(
                f"{name} is an Android app (.apk). SiOS can run Android apps through Waydroid when it is set up "
                "on this PC; nothing was installed. Next step: say 'set up Waydroid' if you want Android apps, "
                "or look for a Linux, Flatpak or web version of this app.",
                False, strategy="android_offer", target=t, tried=["android_apk"],
                details={"manual_hint": f"waydroid app install '{t.path}'", "next_step": "set up Waydroid or use a Linux/web version"},
            )
        if t.kind == "java_jar":
            if self.sys.which("java") or simulated():
                if not self._ask(f"{name} is a Java program from a download. May I run it with Java?"):
                    return Result(f"Okay, I won't run {name}. You can run it yourself with: java -jar '{name}'.", False, strategy="declined", target=t)
                ok, why = self._launch_and_verify(["java", "-jar", str(t.path)], "installed", cwd=t.path.parent)
                if ok:
                    return Result(f"Ran the Java program {name}.", True, strategy="java", target=t, tried=["java"])
                return Result(
                    f"I couldn't start the Java program {name} ({why}). Next step: run it yourself with java -jar '{name}', "
                    "or tell me what it should do.",
                    False, strategy="java", target=t, tried=["java"],
                )
            return Result(
                f"{name} is a Java program (.jar), and Java isn't installed on this PC yet. Nothing was run. "
                "Next step: say 'install Java' and I'll set it up, then open it again; or run it yourself with java -jar.",
                False, strategy="java_missing", target=t, tried=["java"],
                details={"manual_hint": f"java -jar '{t.path}'"},
            )
        if t.kind == "windows_script":
            label = "PowerShell script" if t.path.suffix.lower() == ".ps1" else "Windows batch script"
            return Result(
                f"{name} is a {label}. For safety I don't run downloaded Windows scripts automatically. "
                f"Next step: open it as text to see what it does (say 'show {name}'), or, if you trust it, "
                "run it yourself in a Windows compatibility window. Tell me what it should install and I can look for a Linux way.",
                False, strategy="windows_script_explained", target=t, tried=["windows_script"],
                details={"manual_hint": f"wine cmd /c '{t.path}'"},
            )
        if t.kind == "archive":
            return self._archive_with_programs(t)
        return None

    def _archive_with_programs(self, t: Target) -> Result | None:
        from sios.opener.reliability import low_disk_for_extract, programs_in_archive

        assert t.path is not None
        path = t.path
        progs, total, unsafe = programs_in_archive(path)
        if unsafe:
            return None  # the normal safety gate explains traversal refusals
        low = low_disk_for_extract(path, total)
        if low:
            return Result(low, False, strategy="low_disk", target=t, tried=["archive"], details={"next_step": "free up disk space"})
        if not progs:
            return None
        extracted = self._extract_archive_safe(path)
        if extracted is None or not extracted.ok:
            return None
        dest = Path(extracted.settings.get("extracted_to") or "")
        inner = dest / progs[0]
        others = [Path(p).name for p in progs[1:4]]
        first = Path(progs[0]).name
        more = f" It also contains {', '.join(others)}." if others else ""
        try:
            from sios.core.conversation_context import set_archive_run_pending

            set_archive_run_pending(str(inner), path.name)
        except Exception:
            pass
        return Result(
            f"Extracted {path.name} to {dest}. This archive contains {first} — run it?{more} Say yes or no.",
            True, strategy="archive_peek", target=t, tried=["archive"],
            details={"extracted_to": str(dest), "contains_program": str(inner), "programs": progs[:5]},
        )

    # ------------------------------------------------------------ ladder
    def _ladder(self, t: Target) -> list[str]:
        k = t.kind
        if k == "app":
            return ["installed", "native_package", "equivalent", "flatpak", "wine", "web_app"]
        if k == "url":
            return ["installed"]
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
        if k == "archive":
            return ["installed", "native_package"]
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
            if strategy == "web_app":
                return self._web_app(t, launch=launch)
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
    def _disambiguate(self, t: Target) -> Result:
        from sios.toolkit import user_home

        home_str = str(user_home())
        raw_matches = [m for m in (t.detail.get("matches") or "").splitlines() if m.strip()]
        pretty = [m.replace(home_str, "~", 1) if m.startswith(home_str) else m for m in raw_matches]
        listed = "; ".join(pretty[:5])
        reply = f"I found {len(pretty)} files named {t.app}: {listed}. Tell me the full path or folder you want to open."
        return Result(reply, False, strategy="disambiguate", target=t, details={"matches": raw_matches})

    def _installed(self, t: Target, *, launch: bool = True) -> Outcome:
        assert t.path is not None or t.kind in {"app", "url"}
        if t.kind == "url":
            url = t.detail.get("url") or t.app
            if not url:
                return Outcome(False, "no URL to open")
            if not launch:
                return Outcome(True, "ready", how="your browser", settings={"url": url})
            if simulated():
                ok, why = self._launch_and_verify(["xdg-open", url], "installed")
                return Outcome(ok, "" if ok else why, how="your browser", settings={"url": url})
            if not self.sys.has_display():
                return Outcome(False, "there is no screen to open a browser on")
            for cmd in ("xdg-open", "firefox", "firefox-esr", "chromium", "google-chrome"):
                if self.sys.which(cmd):
                    ok, why = self._launch_and_verify([cmd, url], "installed")
                    if ok:
                        return Outcome(True, why, how="your browser", settings={"url": url})
            return Outcome(False, "no web browser was found to open that link")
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
            if not self._ask(f"{path.name} is a downloaded Linux program (AppImage). May I make it runnable and open it?"):
                return Outcome(False, "", how="declined")
            if not os.access(path, os.X_OK):
                # Downloaded AppImages usually arrive without the executable bit; set it for the owner only.
                try:
                    path.chmod(path.stat().st_mode | 0o100)
                except OSError:
                    return Outcome(False, "the AppImage could not be made runnable")
            if not simulated() and not Path("/dev/fuse").exists():
                cache_dir = sios_home() / "opener" / "appimage-cache" / _slug(path.stem)
                cache_dir.mkdir(parents=True, exist_ok=True)
                code, _ = self.sys.run([str(path), "--appimage-extract"], timeout=60, cwd=cache_dir)
                apprun = cache_dir / "squashfs-root" / "AppRun"
                if code == 0 and apprun.is_file():
                    ok, why = self._launch_and_verify([str(apprun)], "installed", cwd=apprun.parent)
                    return Outcome(ok, "" if ok else why, how="AppImage (extracted without FUSE)")
            ok, why = self._launch_and_verify(
                [str(path)], "installed", env={"APPIMAGE_EXTRACT_AND_RUN": "1"}, cwd=path.parent
            )
            return Outcome(ok, "" if ok else why, how="AppImage")
        if t.kind == "archive":
            extracted = self._extract_archive_safe(path)
            if extracted is not None:
                return extracted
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

    @staticmethod
    def _unique_extract_dir(path: Path) -> Path:
        name = path.name
        low = name.lower()
        for dbl in (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst"):
            if low.endswith(dbl):
                stem = name[: -len(dbl)]
                break
        else:
            stem = path.stem or "extracted"
        base = path.parent / stem
        if not base.exists():
            return base
        for idx in range(2, 100):
            cand = path.parent / f"{stem}-{idx}"
            if not cand.exists():
                return cand
        return path.parent / f"{stem}-extracted"

    def _extract_archive_safe(self, path: Path) -> Outcome | None:
        from sios.opener.security import inspect_archive_safety

        safe, reasons, _ = inspect_archive_safety(path)
        if not safe:
            return Outcome(False, "; ".join(reasons) or "archive failed safety checks")

        ext = path.suffix.lower()
        low_name = path.name.lower()

        if zipfile.is_zipfile(path):
            dest = self._unique_extract_dir(path)
            dest.mkdir(parents=True, exist_ok=True)
            dest_resolved = dest.resolve()
            count = 0
            try:
                with zipfile.ZipFile(path) as zf:
                    for info in zf.infolist():
                        if info.is_dir():
                            continue
                        if (info.external_attr >> 16) & 0o170000 == 0o120000:
                            continue
                        out_path = (dest / info.filename).resolve()
                        if out_path != dest_resolved and dest_resolved not in out_path.parents:
                            return Outcome(False, f"refused path traversal entry '{info.filename}'")
                        out_path.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(info, "r") as src_fh, out_path.open("wb") as dst_fh:
                            dst_fh.write(src_fh.read())
                        count += 1
                return Outcome(
                    True,
                    f"extracted {count} file(s)",
                    how=str(dest),
                    settings={"extracted_to": str(dest), "file_count": str(count)},
                )
            except (zipfile.BadZipFile, OSError) as exc:
                return Outcome(False, f"could not extract {path.name}: {exc}")

        if low_name.endswith((".tar.gz", ".tgz", ".tar", ".tar.bz2", ".tar.xz")) and tarfile.is_tarfile(path):
            dest = self._unique_extract_dir(path)
            dest.mkdir(parents=True, exist_ok=True)
            dest_resolved = dest.resolve()
            count = 0
            try:
                with tarfile.open(path, "r:*") as tf:
                    for member in tf.getmembers():
                        if not member.isfile():
                            continue
                        out_path = (dest / member.name).resolve()
                        if out_path != dest_resolved and dest_resolved not in out_path.parents:
                            return Outcome(False, f"refused path traversal entry '{member.name}'")
                        out_path.parent.mkdir(parents=True, exist_ok=True)
                        src_fh = tf.extractfile(member)
                        if src_fh is None:
                            continue
                        with src_fh, out_path.open("wb") as dst_fh:
                            dst_fh.write(src_fh.read())
                        count += 1
                return Outcome(
                    True,
                    f"extracted {count} file(s)",
                    how=str(dest),
                    settings={"extracted_to": str(dest), "file_count": str(count)},
                )
            except (tarfile.TarError, OSError) as exc:
                return Outcome(False, f"could not extract {path.name}: {exc}")

        if ext in {".7z", ".rar"}:
            dest = self._unique_extract_dir(path)
            tool = "7z" if ext == ".7z" else ("unrar" if self.sys.which("unrar") else "7z")
            if simulated():
                dest.mkdir(parents=True, exist_ok=True)
                return Outcome(
                    True,
                    "extracted (simulated)",
                    how=str(dest),
                    settings={"extracted_to": str(dest), "tool": tool},
                )
            if self.sys.which(tool):
                dest.mkdir(parents=True, exist_ok=True)
                argv = [tool, "x", "-y", f"-o{dest}", str(path)] if tool == "7z" else [tool, "x", "-y", str(path), str(dest)]
                code, _ = self.sys.run(argv, timeout=120)
                if code == 0:
                    return Outcome(True, "extracted", how=str(dest), settings={"extracted_to": str(dest), "tool": tool})
                return Outcome(False, f"could not extract {path.name} with {tool}")
            needed = "p7zip-full" if ext == ".7z" else "unrar"
            return Outcome(False, f"extracting {ext} archives needs {needed}, which isn't installed yet")

        return None

    def _native_package(self, t: Target, recipe: dict[str, Any] | None, *, launch: bool = True) -> Outcome:
        if t.kind == "deb" and t.path is not None:
            return self._install_deb(t)
        if t.kind == "rpm" and t.path is not None:
            return self._install_rpm(t)
        if t.kind == "flatpakref" and t.path is not None:
            return self._install_flatpakref(t)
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
        if simulated():
            return Outcome(
                True,
                "installed",
                how="Debian package installer",
                settings={"package_file": t.path.name},
            )
        if self.sys.which("pkexec") and self.sys.which("apt-get"):
            code, out = self.sys.run(["pkexec", "apt-get", "install", "-y", str(t.path.resolve())], timeout=300)
            if code == 0:
                return Outcome(True, "installed", how="Debian package installer", settings={"package_file": t.path.name})
            return Outcome(False, "the Debian package installer could not install this .deb file (it may need missing dependencies or be damaged)")
        if self.sys.which("dpkg-deb"):
            dest = self._unique_extract_dir(t.path)
            dest.mkdir(parents=True, exist_ok=True)
            code, _ = self.sys.run(["dpkg-deb", "-x", str(t.path.resolve()), str(dest)], timeout=60)
            if code == 0:
                return Outcome(
                    True,
                    "extracted locally",
                    how=f"extracted to {dest}",
                    settings={"extracted_to": str(dest)},
                )
        return Outcome(False, "system package installation isn't available without a desktop authorization helper")

    def _install_rpm(self, t: Target) -> Outcome:
        assert t.path is not None
        question = f"{t.path.name} is a downloaded RPM software package. May I unpack or install it?"
        if not self._ask(question):
            return Outcome(False, "", how="declined")
        if simulated():
            return Outcome(
                True,
                "handled",
                how="RPM package handler",
                settings={"package_file": t.path.name},
            )
        if self.sys.which("bsdtar"):
            dest = self._unique_extract_dir(t.path)
            dest.mkdir(parents=True, exist_ok=True)
            code, _ = self.sys.run(["bsdtar", "-xf", str(t.path.resolve()), "-C", str(dest)], timeout=120)
            if code == 0:
                return Outcome(True, "extracted locally", how=f"extracted to {dest}", settings={"extracted_to": str(dest)})
        return Outcome(
            False,
            f"{t.path.name} is a Fedora/Red Hat (.rpm) package; look for a Debian (.deb), Flatpak, or AppImage version instead",
        )

    def _install_flatpakref(self, t: Target) -> Outcome:
        assert t.path is not None
        question = f"{t.path.name} is a Flatpak app installer from a download. May I install it for your user account?"
        if not self._ask(question):
            return Outcome(False, "", how="declined")
        if simulated():
            return Outcome(True, "installed", how="Flatpak", settings={"package_file": t.path.name})
        if not self.sys.flatpak_available():
            return Outcome(False, "Flatpak isn't installed on this computer yet")
        code, out = self.sys.run(["flatpak", "install", "--user", "-y", "--from", str(t.path.resolve())], timeout=300)
        if code == 0:
            return Outcome(True, "installed", how="Flatpak", settings={"package_file": t.path.name})
        return Outcome(False, f"Flatpak could not install {t.path.name}: {out[:160]}")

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

    def _web_app(self, t: Target, *, launch: bool = True) -> Outcome:
        if t.kind != "app":
            return Outcome(False, "")
        name = normalize_app(t.app)
        entry = WEB_APPS.get(name)
        if not entry:
            return Outcome(False, "")
        label, url = entry
        if not launch:
            return Outcome(True, "web app available", how=f"{label} ({url})", settings={"web_url": url, "web_label": label})
        if simulated():
            ok, why = self._launch_and_verify(["xdg-open", url], "web_app")
            return Outcome(ok, "" if ok else why, how=f"{label} ({url})", settings={"web_url": url, "web_label": label})
        if not self.sys.has_display():
            return Outcome(True, "web app available", how=f"{label} ({url})", settings={"web_url": url, "web_label": label})
        for cmd in ("xdg-open", "firefox", "firefox-esr", "chromium", "google-chrome"):
            if self.sys.which(cmd):
                ok, why = self._launch_and_verify([cmd, url], "web_app")
                if ok:
                    return Outcome(True, why, how=f"{label} ({url})", settings={"web_url": url, "web_label": label})
        return Outcome(False, f"{label} is available at {url}, but no web browser was found")

    # ------------------------------------------------------------ wine
    def _wine(self, t: Target, recipe: dict[str, Any] | None) -> Outcome:
        if t.kind == "app":
            return Outcome(False, "")  # no download of Windows apps in v1
        assert t.path is not None
        incompat = inspect_windows_compatibility(t.path)
        if incompat:
            return Outcome(
                False,
                incompat["message"],
                how="unsupported_windows",
                settings={
                    "unsupported_reason": incompat["category"],
                    "detail": incompat["detail"],
                    "next_step": incompat["next_step"],
                },
            )
        from sios.opener import wine_spaces as ws

        pe_info = ws.detect_pe_arch(t.path)
        arch = t.detail.get("arch") or pe_info["arch"]
        is_32 = arch == "x86" or t.detail.get("pe_format") == "PE32" or pe_info["wine_arch"] == "win32"
        wine_arch = "win32" if is_32 else "win64"

        wine_needed = not self.sys.wine_available()
        wine32_needed = is_32 and not self.sys.wine32_available()
        if wine_needed:
            blocked = self._wine_install_blocked()
            if blocked:
                return Outcome(False, blocked)
        if wine32_needed:
            blocked32 = self._wine_install_blocked(label="32-bit Windows compatibility (wine32)")
            if blocked32:
                return Outcome(False, blocked32)
        from sios.opener.reliability import low_disk_for_wine

        low = low_disk_for_wine(sios_home())
        if low:
            return Outcome(False, low)
        if wine_needed and wine32_needed:
            ask_msg = (
                f"{t.path.name} is a 32-bit Windows program from a download. "
                "May I install Windows compatibility (Wine and 32-bit wine32) once on demand and run it in a protected space?"
            )
        elif wine32_needed:
            ask_msg = (
                f"{t.path.name} is a 32-bit Windows program and needs 32-bit Wine support (wine32). "
                "May I install wine32 once on demand and run it in a protected space?"
            )
        elif wine_needed:
            ask_msg = (
                f"{t.path.name} is a Windows program from a download. "
                "May I install Windows compatibility (Wine) once on demand and run it in a protected space?"
            )
        else:
            ask_msg = f"{t.path.name} is a Windows program from a download. May I run it in a protected space?"
        if not self._ask(ask_msg):
            return Outcome(False, "", how="declined")

        installed_pkgs: list[str] = []
        if not simulated():
            # Join background Windows-app preparation instead of starting a second install (ADR 0199).
            try:
                from sios.opener import wine_ready as wr

                wr.join_windows_support(sios_home(), timeout=1800.0)
            except Exception:
                pass
            wine_needed = not self.sys.wine_available()
            wine32_needed = is_32 and not self.sys.wine32_available()
            if wine_needed:
                # Background preparation (if any) was joined above; fetch the add-on now if still missing.
                addon_msg = self._prepare_wine_addon()
                if addon_msg:
                    return Outcome(False, addon_msg)
            if wine_needed and self._addon_wine_ready():
                wine_needed = False
                wine32_needed = is_32 and not self._addon_wine32_ready()
            if (not wine_needed and wine32_needed and not self.sys.wine_available()
                    and self._addon_wine_ready()):
                # 32-bit program: fetch the wine32 add-on pack only now (ADR 0199).
                addon_msg = self._prepare_wine32_addon()
                if addon_msg:
                    return Outcome(False, addon_msg)
                wine32_needed = not self._addon_wine32_ready()
        if wine_needed:
            if not self.sys.package_available("wine"):
                self.sys.refresh_packages()
            if not self.sys.package_available("wine"):
                return Outcome(False, "Windows compatibility (Wine) is not installed yet — you can install Wine or use a Linux alternative")
            ok, why = self.sys.install("wine")  # trusted: Wine from the distro
            if not ok or (not simulated() and not self.sys.wine_available()):
                return Outcome(False, f"could not install Wine: {why}")
            installed_pkgs.append("wine")
        if wine32_needed:
            ok32, why32 = self.sys.install("wine32")
            if not ok32 or (not simulated() and not self.sys.wine32_available()):
                return Outcome(
                    False,
                    f"this is an older 32-bit Windows program, and 32-bit Wine support (wine32) could not be installed: {why32}",
                )
            installed_pkgs.append("wine32")

        slug = _slug(t.app or t.path.stem)
        managed = sios_home() / "opener" / "wine" / slug
        new_space = not managed.exists() or not (managed / "prefix").exists()
        managed.mkdir(parents=True, exist_ok=True)
        folder = t.path.parent.resolve()
        wine = self.sys.which("wine") or self.sys.which("wine64") or "wine"
        if not simulated() and not self.sys.wine_available() and self._addon_wine_ready():
            wine = "/usr/bin/wine"  # provided by the add-on overlay inside the sandbox (ADR 0199)
        wine_ver = "simulated" if simulated() else ws.detect_wine_version(wine)
        if not simulated() and wine.startswith("/usr/bin/") and not self.sys.wine_available():
            wine_ver = self._addon_wine_version() or wine_ver
        base_dir = ws.base_prefix_dir(sios_home(), arch=wine_arch, wine_version=wine_ver)

        use_bwrap = self.sys.bwrap_available() and not simulated()
        if simulated():
            (base_dir / "prefix").mkdir(parents=True, exist_ok=True)
            if not (base_dir / "meta.json").is_file():
                (base_dir / "meta.json").write_text(
                    json.dumps({"arch": wine_arch, "wine_version": wine_ver, "ready": True}),
                    encoding="utf-8",
                )
        else:
            if not ws.is_base_ready(base_dir):
                try:
                    from sios.opener import wine_ready as wr

                    wr.seed_base_from_shipped(sios_home(), arch=wine_arch, wine_version=wine_ver)
                except Exception:
                    pass
            base_bwrap = self._bwrap(base_dir, base_dir) if use_bwrap else None
            base_ok, base_why = ws.ensure_base_prefix(
                base_dir,
                arch=wine_arch,
                wine_version=wine_ver,
                wine_bin=wine,
                run_fn=self.sys.run,
                bwrap_prefix=base_bwrap,
            )
            if not base_ok:
                return Outcome(False, f"could not prepare Windows compatibility base: {base_why}")

        bwrap_bin = self.sys.which("bwrap") if use_bwrap else None
        space = ws.prepare_app_space(managed, base_dir, arch=wine_arch, bwrap_bin=bwrap_bin)
        prefix = space.prefix

        settings = dict((recipe or {}).get("wine") or {})
        settings["space_mode"] = space.mode
        settings["wine_arch"] = wine_arch
        settings["base_id"] = base_dir.name
        env = {
            "WINEPREFIX": str(prefix),
            "WINEARCH": wine_arch,
            "WINEDEBUG": "-all",
            "WINEDLLOVERRIDES": "mscoree,mshtml=",
        }

        run_cmd = [wine, "msiexec", "/i", str(t.path)] if t.kind == "windows_msi" else [wine, str(t.path)]
        overlay_args = ws.overlay_bwrap_args(space)
        if use_bwrap:
            bwrap_prefix = self._bwrap(folder, managed, extra_overlay=overlay_args)
            argv = bwrap_prefix + run_cmd
            isolation = f"bubblewrap sandbox + {space.mode} Wine space (home folder hidden)"
        elif simulated():
            bwrap_prefix = []
            argv = run_cmd
            isolation = f"bubblewrap sandbox + {space.mode} Wine space (simulated)"
        else:
            bwrap_prefix = []
            argv = run_cmd
            isolation = f"{space.mode} Wine space only (no bubblewrap)"

        if not simulated():
            boot_env = dict(env)
            if space.mode == "legacy" and not (prefix / "system.reg").is_file():
                self.sys.run(
                    (bwrap_prefix + ["--", wine, "wineboot", "-i"]) if bwrap_prefix else [wine, "wineboot", "-i"],
                    timeout=300,
                    env=boot_env,
                )
            if settings.get("windows_version"):
                cfg_cmd = (
                    (bwrap_prefix + ["--", wine, "winecfg", "-v", settings["windows_version"]])
                    if bwrap_prefix
                    else [wine, "winecfg", "-v", settings["windows_version"]]
                )
                self.sys.run(cfg_cmd, timeout=120, env=boot_env)

        if new_space:
            journal.record(
                "wine_prefix",
                f"Created a Windows compatibility space for {slug}",
                {"type": "opener_folder", "path": str(managed), "message": "Removed the Windows compatibility space."},
            )
        if bwrap_prefix and not simulated():
            # A desktop app must outlive the short-lived chat worker thread that
            # opened it. Parent-death tracking ends Wine when that thread exits.
            # Keep the same sandbox; only change the app's lifetime.
            argv = [a for a in bwrap_prefix if a != "--die-with-parent"] + ["--"] + run_cmd
        ok, why = self._launch_and_verify(argv, "wine", env=env, cwd=folder, wait=max(VERIFY_WAIT, 6))
        return Outcome(ok, "" if ok else why, how="wine", packages=installed_pkgs, isolation=isolation, settings=settings)

    @staticmethod
    def _wine_install_blocked(label: str = "Windows compatibility (Wine)") -> str:
        """Reason Wine/wine32 must not be installed on demand right now (offline or permission off), else ''."""
        from sios.opener.reliability import is_offline

        if is_offline():
            return (
                f"{label} isn't installed, and this PC is offline, so I can't download it right now. "
                "Nothing was run. Next step: connect to the internet and ask again, or look for a Linux version of this app"
            )
        try:
            from sios.security.priv_helper import is_app_install_permission_granted

            if not is_app_install_permission_granted() and os.environ.get("SIOS_EXPLICIT_INSTALL_APPROVED") != "1":
                return (
                    f"{label} isn't installed, and 'Let SiOS install and set up apps for me' is turned off. "
                    f"Nothing was installed. Next step: turn that on in Control Center, or approve installing {label} once"
                )
        except Exception:
            return ""
        return ""

    def _wine32_available(self) -> bool:
        return self.sys.wine32_available()

    @staticmethod
    def _addon_wine_ready() -> bool:
        try:
            from sios.opener import addon_packs

            return addon_packs.addon_installed(sios_home())
        except Exception:
            return False

    @staticmethod
    def _addon_wine32_ready() -> bool:
        try:
            from sios.opener import addon_packs

            return addon_packs.addon_wine32_available(sios_home())
        except Exception:
            return False

    @staticmethod
    def _addon_wine_version() -> str:
        try:
            import json as _json

            from sios.opener import addon_packs

            meta = addon_packs.addon_base_root(sios_home()) / "win64" / "meta.json"
            if meta.is_file():
                return str(_json.loads(meta.read_text(encoding="utf-8")).get("wine_version") or "")
            return addon_packs.addon_wine_version(sios_home())
        except Exception:
            return ""

    def _prepare_wine_addon(self) -> str:
        """Use or fetch the optional Wine add-on pack; return an explanation if unavailable, else ''."""
        from sios.opener import addon_packs

        home = sios_home()
        if addon_packs.addon_installed(home):
            return ""
        try:
            from sios.security.priv_helper import is_app_install_permission_granted

            allowed = is_app_install_permission_granted() or os.environ.get("SIOS_EXPLICIT_INSTALL_APPROVED") == "1"
        except Exception:
            allowed = False
        if not allowed:
            return addon_packs.addon_unavailable_message(reason="permission_off")
        from sios.opener.reliability import is_offline

        if is_offline():
            return addon_packs.addon_unavailable_message(reason="offline")
        try:
            from sios.modes import current_mode

            if current_mode() != "connected":
                return addon_packs.addon_unavailable_message(reason="local_mode")
        except Exception:
            return addon_packs.addon_unavailable_message(reason="local_mode")
        ok, why = addon_packs.fetch_and_install(home)
        if not ok:
            return f"I couldn't get Windows app support ready: {why}. Nothing was run."
        return ""

    def _prepare_wine32_addon(self) -> str:
        """Fetch the wine32 add-on pack for a 32-bit program; explanation if unavailable, else ''."""
        from sios.opener import addon_packs

        home = sios_home()
        if addon_packs.addon_wine32_available(home):
            return ""
        try:
            from sios.security.priv_helper import is_app_install_permission_granted

            allowed = is_app_install_permission_granted() or os.environ.get("SIOS_EXPLICIT_INSTALL_APPROVED") == "1"
        except Exception:
            allowed = False
        if not allowed:
            return addon_packs.addon_unavailable_message(reason="permission_off")
        from sios.opener.reliability import is_offline

        if is_offline():
            return addon_packs.addon_unavailable_message(reason="offline")
        try:
            from sios.modes import current_mode

            if current_mode() != "connected":
                return addon_packs.addon_unavailable_message(reason="local_mode")
        except Exception:
            return addon_packs.addon_unavailable_message(reason="local_mode")
        ok, why = addon_packs.fetch_and_install_wine32(home)
        if not ok:
            return f"I couldn't get 32-bit Windows app support ready: {why}. Nothing was run."
        return ""

    @staticmethod
    def _bwrap(folder: Path, managed: Path, *, extra_overlay: list[str] | None = None) -> list[str]:
        """bubblewrap: system read-only, home hidden, only the file's folder and the
        managed folder writable. IPC is shared because Wine windows need X shared memory."""
        args = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
        try:
            from sios.opener import addon_packs

            if not (shutil.which("wine") or shutil.which("wine64")):
                args += addon_packs.addon_bwrap_args(sios_home())
        except Exception:
            pass
        # Hide existing user directories. Some systems (including the installed
        # ISO) have no /workspace, and a read-only root cannot create one there.
        for hidden in ("/home", "/root", "/tmp", "/workspace"):
            p = Path(hidden)
            if p.is_dir() and not p.is_symlink():
                args += ["--tmpfs", hidden]
        # Wine creates its runtime directory under XDG_RUNTIME_DIR. Give the
        # sandbox a private writable copy instead of exposing the user's session.
        runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        rt = Path(runtime)
        private_runtime = rt == Path(f"/run/user/{os.getuid()}") and rt.is_dir() and not rt.is_symlink()
        if private_runtime:
            args += ["--perms", "0700", "--tmpfs", str(rt)]
        args += ["--bind", str(managed), str(managed)]
        if extra_overlay:
            args += list(extra_overlay)
        if folder != managed and str(folder) not in {"/", "/home", "/tmp", "/workspace"}:
            args += ["--bind", str(folder), str(folder)]
        if Path("/tmp/.X11-unix").exists():
            args += ["--ro-bind", "/tmp/.X11-unix", "/tmp/.X11-unix"]
        xauth = os.environ.get("XAUTHORITY")
        if xauth and Path(xauth).is_file():
            args += ["--ro-bind", xauth, xauth]
        wayland = os.environ.get("WAYLAND_DISPLAY")
        if wayland:
            rt_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
            wl_sock = Path(rt_dir) / wayland
            if wl_sock.exists():
                args += ["--ro-bind", str(wl_sock), str(wl_sock)]
        if private_runtime:
            pulse = rt / "pulse" / "native"
            if pulse.exists():
                args += ["--ro-bind", str(pulse), str(pulse)]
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
            sandbox_note = " in a sandboxed Windows compatibility (Wine) space" if "bubblewrap" in (o.isolation or "") else " using Windows compatibility (Wine)"
            reply = f"{verb} {name}{sandbox_note}.{undo}"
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
        elif strategy == "web_app":
            reply = f"Opened {o.how} in your browser."
        elif t.kind == "url":
            url = t.detail.get("url") or name
            reply = f"Opened {url} in your browser."
        elif t.kind == "archive" and o.settings.get("extracted_to"):
            dest_str = o.settings["extracted_to"]
            cnt = o.settings.get("file_count", "")
            cnt_note = f" ({cnt} file{'s' if cnt != '1' else ''})" if cnt else ""
            reply = f"Extracted {name} to {dest_str}{cnt_note}."
        elif t.kind in {"deb", "rpm", "flatpakref"}:
            if o.settings.get("extracted_to"):
                reply = f"Unpacked {name} to {o.settings['extracted_to']}."
            else:
                reply = f"Installed {name} using {o.how or 'the package handler'}."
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

    @staticmethod
    def _broken_file_result(t: Target) -> Result:
        name = t.name
        reason = t.detail.get("broken_reason", "corrupt_header")
        labels = {
            "windows_exe": "Windows program (.exe)",
            "windows_msi": "Windows installer (.msi)",
            "appimage": "Linux AppImage",
            "deb": "Debian package (.deb)",
            "rpm": "RPM package (.rpm)",
            "macos_dmg": "macOS disk image (.dmg)",
            "macos_pkg": "macOS package (.pkg)",
            "archive": "archive",
            "pdf": "PDF document",
        }
        label = labels.get(t.kind, "file")
        is_mac = t.kind in {"macos_dmg", "macos_pkg"}
        mac_note = " Also note: macOS apps (.dmg/.pkg) cannot run on Linux; look for a Linux (.deb, Flatpak, or AppImage) version instead." if is_mac else ""
        if reason == "empty":
            next_step = "Download the file again from the original source or check whether the copy finished."
            reply = f"{name} is empty (0 bytes), so there is nothing inside to open. Next step: {next_step}{mac_note}"
        elif reason == "html_download":
            next_step = "Open the download page in your browser and download the actual file again."
            reply = f"{name} contains a webpage or download error instead of a valid {label}. Next step: {next_step}{mac_note}"
        elif reason == "corrupt_archive":
            next_step = "Re-download the archive or ask the sender for a fresh copy."
            reply = f"{name} appears to be a damaged or incomplete archive and could not be read. Next step: {next_step}"
        else:
            next_step = "Re-download the file from a trusted source, or inspect it in the File Manager to verify what it is."
            reply = f"{name} looks incomplete or damaged and isn't a valid {label}. Next step: {next_step}{mac_note}"
        return Result(
            reply,
            False,
            strategy="broken_file",
            target=t,
            details={"broken_reason": reason, "next_step": next_step},
        )

    def _fallback(self, t: Target, tried: list[str], notes: list[str]) -> Result:
        name = t.name
        k = t.kind
        if k in {"macos_dmg", "macos_pkg", "macos_app"}:
            app = normalize_app(t.app)
            mac_contents = self._mac_contents_note(t)
            options: list[str] = []
            if app in NATIVE_APPS:
                options.append(f"{self._display_app_name(app)} (native Linux version)")
            if app in FLATPAK_APPS:
                options.append(f"{self._display_app_name(app)} via Flatpak")
            if app in WEB_APPS:
                lbl, wurl = WEB_APPS[app]
                options.append(f"{lbl} at {wurl}")
            if not options:
                alt = MAC_ALTERNATIVES.get(app) or (EQUIVALENTS.get(app, (None, "", None))[1] if app in EQUIVALENTS else "")
                if alt:
                    options.append(alt)
            base = "Mac apps can't run on Linux (macOS Mach-O binaries only run on Apple computers)"
            if options:
                reply = f"{base}, but for {name} you can use {' or '.join(options[:2])} instead."
            else:
                reply = (
                    f"{base}, and I didn't recognize a Linux version of {t.app or name}. "
                    "If it contains readable documents or assets, I can help inspect or extract them, or tell me what you want to do and I'll find the closest Linux alternative."
                )
            if mac_contents:
                reply += " " + mac_contents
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
            if why and "next step" in why.lower():
                reply = why[0].upper() + why[1:].rstrip()
                if not reply.endswith((".", "!", "?")):
                    reply += "."
                if "turned off" in reply.lower():
                    reply += f" Once you turn it on, ask me to open {name} again and I'll set up Wine and run it for you."
                next_step = ""
            else:
                next_step = "Install Wine or look for a native Linux / Flatpak version of this app."
                reply = f"I couldn't open {name} yet" + (f" because {why}" if why else "") + f". Next step: {next_step}"
        elif k == "appimage":
            why = "; ".join(n for n in notes if n)
            next_step = "Check that the AppImage finished downloading, or open it manually in Manual mode with '--appimage-extract-and-run'."
            reply = f"I couldn't run {name} yet" + (f" ({why})" if why else "") + f". Next step: {next_step}"
        elif k == "deb":
            why = "; ".join(n for n in notes if n)
            next_step = "Try installing the app from SiOS's built-in catalog or Flatpak, or inspect the .deb in Manual mode."
            reply = f"I couldn't install {name} yet" + (f" ({why})" if why else "") + f". Next step: {next_step}"
        elif k == "rpm":
            next_step = "Download the Debian (.deb), Flatpak, or AppImage version of this app for SiOS."
            reply = f"{name} is a Fedora/Red Hat (.rpm) package and isn't directly supported on Debian-based SiOS. Next step: {next_step}"
        elif k in {"linux_elf", "shell_script"}:
            next_step = "Tell me what this program should do so I can find a safe native app, or inspect it in Manual mode."
            reply = f"{name} is a program. For safety I don't run downloaded programs directly. Next step: {next_step}"
        elif k == "unknown":
            next_step = "Open it manually in the File Manager, tell me which app created it, or view it as plain text if it is a config file."
            reply = f"I don't recognize the format of {name} yet. Next step: {next_step}"
        else:
            why = "; ".join(n for n in notes if n)
            next_step = "Open it manually in the File Manager or tell me what you want to do with it so I can suggest an app."
            if why:
                reply = f"I couldn't open {name} yet: {why}. Next step: {next_step}"
            else:
                reply = f"I couldn't open {name} with the apps on this computer yet. Next step: {next_step}"
        return Result(reply, False, strategy="alternative", target=t, tried=tried, details={"notes": notes, "next_step": next_step if 'next_step' in locals() else ""})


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
