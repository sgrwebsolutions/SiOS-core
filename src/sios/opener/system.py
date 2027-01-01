"""The machine operations the opener needs, behind one interface.

`RealSystem` talks to Linux (apt, dpkg, xdg, Wine, bubblewrap).
`SimulatedSystem` is used by tests and the scoreboard (SIOS_OPEN=simulate,
or SIOS_PACKAGES=simulate): no network, no Wine, no windows, but the same
decisions and the same journal entries.
"""

from __future__ import annotations


class _LazySubprocess:
    """Load subprocess on first attribute access (ADR 0202)."""

    def __getattr__(self, name: str):
        import subprocess as _mod

        return getattr(_mod, name)


subprocess = _LazySubprocess()

import json
import os
import shutil
import re
import signal
import time
from pathlib import Path
from typing import Any

from sios import journal
from sios.paths import ensure_home, sios_home
from sios.toolkit import is_installed, simulated_packages


ERROR_WINDOW = re.compile(r"\b(error|fatal|crash(ed)?|not responding|failed)\b", re.I)


def simulated() -> bool:
    return os.environ.get("SIOS_OPEN") == "simulate" or simulated_packages()


def opener_dir() -> Path:
    ensure_home()
    d = sios_home() / "opener"
    d.mkdir(parents=True, exist_ok=True)
    return d


class RealSystem:
    name = "real"

    # ---------------------------------------------------------- queries
    def has_display(self) -> bool:
        display = os.environ.get("DISPLAY")
        if display:
            sock = Path("/tmp/.X11-unix") / ("X" + display.split(":")[-1].split(".")[0])
            if sock.exists():
                return True
        wayland = os.environ.get("WAYLAND_DISPLAY")
        if wayland:
            runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
            if (Path(runtime_dir) / wayland).exists() or Path(wayland).exists():
                return True
        return False

    def which(self, cmd: str) -> str | None:
        return shutil.which(cmd)

    def package_installed(self, pkg: str) -> bool:
        return is_installed(pkg)

    def package_available(self, pkg: str) -> bool:
        if not shutil.which("apt-cache"):
            return False
        proc = subprocess.run(["apt-cache", "policy", pkg], capture_output=True, text=True, check=False)
        return "Candidate:" in proc.stdout and "Candidate: (none)" not in proc.stdout

    def flatpak_available(self) -> bool:
        return bool(shutil.which("flatpak"))

    def flatpak_installed(self, app_id: str) -> bool:
        if not app_id or not self.flatpak_available():
            return False
        code, _ = self.run(["flatpak", "info", app_id], timeout=15)
        return code == 0

    def flatpak_install(self, app_id: str) -> tuple[bool, str]:
        from sios.opener.catalog import FLATPAK_APPS

        if app_id not in set(FLATPAK_APPS.values()):
            return False, f"Flatpak app '{app_id}' is not in the curated allowlist"
        if not self.flatpak_available():
            return False, "Flatpak is not installed on this PC"
        if self.flatpak_installed(app_id):
            return True, "already installed"
        code, out = self.run(["flatpak", "install", "--user", "-y", "flathub", app_id], timeout=300)
        if code == 0:
            journal.record("install", f"Installed Flatpak {app_id}", {"type": "opener_flatpak", "app_id": app_id})
            return True, "installed"
        return False, (out or "flatpak install failed").strip()[:200]

    def wine_available(self) -> bool:
        return bool(shutil.which("wine") or shutil.which("wine64"))

    def wine32_available(self) -> bool:
        return Path("/usr/lib/wine/i386-windows").exists() or Path("/usr/lib/i386-linux-gnu/wine").exists()

    def bwrap_available(self) -> bool:
        if not shutil.which("bwrap"):
            return False
        proc = subprocess.run(
            ["bwrap", "--ro-bind", "/", "/", "--unshare-user", "--unshare-pid", "true"],
            capture_output=True, check=False,
        )
        return proc.returncode == 0

    def desktop_default(self, path: Path) -> str | None:
        if not shutil.which("xdg-mime"):
            return None
        mime = subprocess.run(["xdg-mime", "query", "filetype", str(path)], capture_output=True, text=True, check=False).stdout.strip()
        if not mime:
            return None
        desktop = subprocess.run(["xdg-mime", "query", "default", mime], capture_output=True, text=True, check=False).stdout.strip()
        return desktop or None

    def windows(self) -> set[str]:
        if not self.has_display() or not shutil.which("wmctrl"):
            return set()
        proc = subprocess.run(["wmctrl", "-l"], capture_output=True, text=True, check=False)
        return {line.split(None, 3)[0] + " " + (line.split(None, 3)[3] if len(line.split(None, 3)) > 3 else "") for line in proc.stdout.splitlines()}

    # ---------------------------------------------------------- actions
    def refresh_packages(self) -> bool:
        from sios.security.priv_helper import has_priv_helper, run_priv_helper

        if os.geteuid() == 0:
            proc = subprocess.run(["apt-get", "update", "-qq"], capture_output=True, text=True, check=False, timeout=180)
            return proc.returncode == 0
        if has_priv_helper():
            try:
                proc = run_priv_helper("apt-update", timeout=180)
                return proc.returncode == 0
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                return False
        return False

    def install(self, pkg: str) -> tuple[bool, str]:
        from sios.security.priv_helper import (
            has_priv_helper,
            is_allowlisted_app_package,
            is_app_install_permission_granted,
            run_priv_helper,
        )

        incomplete_wine = pkg == "wine" and not simulated() and not self.wine_available()
        if self.package_installed(pkg) and not incomplete_wine:
            return True, "already installed"
        if os.environ.get("SIOS_ALLOW_INSTALL") == "0":
            return False, "installing software is turned off right now"
        auto_permitted = is_app_install_permission_granted()
        allowlisted = is_allowlisted_app_package(pkg)
        if not auto_permitted and os.environ.get("SIOS_EXPLICIT_INSTALL_APPROVED") != "1":
            return (
                False,
                "automatic app installs are turned off — enable 'Let SiOS install and set up apps for me' in Control Center or approve manually",
            )
        env = os.environ.copy()
        env["DEBIAN_FRONTEND"] = "noninteractive"
        try:
            if os.geteuid() == 0:
                if pkg in {"wine32", "wine32:i386"}:
                    arch_out = subprocess.run(["dpkg", "--print-foreign-architectures"], capture_output=True, text=True, check=False).stdout
                    if "i386" not in arch_out.split():
                        subprocess.run(["dpkg", "--add-architecture", "i386"], capture_output=True, check=False, timeout=60)
                        subprocess.run(["apt-get", "update", "-qq"], capture_output=True, check=False, timeout=180, env=env)
                proc = subprocess.run(
                    ["apt-get", "install", "-y", "--no-install-recommends", pkg],
                    capture_output=True, text=True, check=False, env=env, timeout=1800,
                )
            elif has_priv_helper():
                helper_op = "app-install" if (auto_permitted and allowlisted) else "apt-install"
                proc = run_priv_helper(helper_op, pkg, timeout=1800)
            else:
                return False, "installing system packages requires sios-priv-helper"
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError, ValueError, RuntimeError) as exc:
            return False, str(exc)
        if proc.returncode != 0:
            lines = (proc.stderr or proc.stdout).strip().splitlines()
            return False, lines[-1] if lines else "install failed"
        journal.record("install", f"Installed {pkg}", {"type": "package", "op": "remove", "package": pkg})
        return True, "installed"

    def launch(self, argv: list[str], env: dict[str, str] | None = None, cwd: Path | None = None, log: Path | None = None) -> dict[str, Any]:
        full_env = os.environ.copy()
        full_env.update(env or {})
        out = open(log, "ab") if log else subprocess.DEVNULL
        try:
            proc = subprocess.Popen(
                argv, env=full_env, cwd=str(cwd) if cwd else None,
                stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
            )
        except OSError as exc:
            return {"pid": None, "error": str(exc), "proc": None}
        return {"pid": proc.pid, "error": "", "proc": proc}

    def check_alive(self, handle: dict[str, Any], wait: float, before_windows: set[str]) -> tuple[bool, str]:
        """Alive after `wait` seconds, or a new window appeared, or a clean exit."""
        proc = handle.get("proc")
        if proc is None:
            return False, handle.get("error") or "did not start"
        deadline = time.time() + wait
        while time.time() < deadline:
            new = self.windows() - before_windows
            if new:
                titles = [w.split(" ", 1)[-1] for w in sorted(new)]
                good = [x for x in titles if not ERROR_WINDOW.search(x)]
                if good:
                    return True, "a window appeared: " + good[0]
                return False, "only an error window appeared: " + titles[0]
            code = proc.poll()
            if code is not None:
                if code == 0:
                    return True, "the program ran and finished normally"
                return False, f"the program stopped with an error (exit {code})"
            time.sleep(0.3)
        return True, f"still running after {wait:.0f} seconds"

    def stop(self, handle: dict[str, Any]) -> None:
        proc = handle.get("proc")
        if proc is None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass

    def run(self, argv: list[str], timeout: int = 120, env: dict[str, str] | None = None, cwd: Path | None = None) -> tuple[int, str]:
        full_env = os.environ.copy()
        full_env.update(env or {})
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=timeout, env=full_env, cwd=str(cwd) if cwd else None)
        except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
            return 1, str(exc)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


class SimulatedSystem(RealSystem):
    def refresh_packages(self) -> bool:
        return True

    """Deterministic stand-in. State lives in $SIOS_HOME/opener/sim.json."""

    name = "simulated"

    def _state(self) -> dict[str, Any]:
        path = opener_dir() / "sim.json"
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        from sios.opener.catalog import FLATPAK_APPS

        return {
            "installed": ["libreoffice", "google-chrome"],
            "available": [
                "mousepad", "evince", "vlc", "gimp", "wine", "putty", "file-roller",
                "ristretto", "inkscape", "p7zip-full", "thunderbird",
                "kdenlive", "blender", "obs-studio", "audacity", "firefox-esr",
                "code", "codium", "steam-installer",
            ],
            "flatpak": True,
            "flatpaks_installed": [],
            "flatpaks_available": sorted(set(FLATPAK_APPS.values())),
            "display": True,
            "wine": False,
            "bwrap": True,
            "fail": [],
        }

    def _save(self, state: dict[str, Any]) -> None:
        (opener_dir() / "sim.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

    def has_display(self) -> bool:
        return bool(self._state().get("display", True))

    def which(self, cmd: str) -> str | None:
        state = self._state()
        if cmd in {"wmctrl", "xdg-mime", "pdftotext", "unzip"}:
            return "/usr/bin/" + cmd
        if cmd in {"wine", "wine64"}:
            return "/usr/bin/wine" if state.get("wine") or "wine" in state.get("installed", []) else None
        if cmd == "bwrap":
            return "/usr/bin/bwrap" if state.get("bwrap") else None
        return "/usr/bin/" + cmd if cmd in state.get("installed", []) else None

    def package_installed(self, pkg: str) -> bool:
        return pkg in self._state().get("installed", []) or (pkg == "wine" and bool(self._state().get("wine")))

    def package_available(self, pkg: str) -> bool:
        state = self._state()
        return pkg in state.get("available", []) or pkg in state.get("installed", [])

    def flatpak_available(self) -> bool:
        return bool(self._state().get("flatpak", True))

    def flatpak_installed(self, app_id: str) -> bool:
        return app_id in self._state().get("flatpaks_installed", [])

    def flatpak_install(self, app_id: str) -> tuple[bool, str]:
        from sios.opener.catalog import FLATPAK_APPS

        if app_id not in set(FLATPAK_APPS.values()):
            return False, f"Flatpak app '{app_id}' is not in the curated allowlist"
        state = self._state()
        if not state.get("flatpak", True):
            return False, "Flatpak is not available"
        if self.flatpak_installed(app_id):
            return True, "already installed"
        avail = state.get("flatpaks_available")
        if avail is not None and app_id not in avail:
            return False, f"Flatpak app '{app_id}' is not available"
        state.setdefault("flatpaks_installed", []).append(app_id)
        self._save(state)
        journal.record("install", f"Installed Flatpak {app_id}", {"type": "opener_sim_flatpak", "app_id": app_id})
        return True, "installed"

    def wine_available(self) -> bool:
        return bool(self.which("wine"))

    def wine32_available(self) -> bool:
        state = self._state()
        if "wine32" in state.get("installed", []) or "wine32:i386" in state.get("installed", []):
            return True
        return bool(state.get("wine32", True))

    def bwrap_available(self) -> bool:
        return bool(self._state().get("bwrap"))

    def desktop_default(self, path: Path) -> str | None:
        return None

    def windows(self) -> set[str]:
        return set()

    def install(self, pkg: str) -> tuple[bool, str]:
        state = self._state()
        if self.package_installed(pkg):
            return True, "already installed"
        if not self.package_available(pkg):
            return False, f"no package called {pkg}"
        state.setdefault("installed", []).append(pkg)
        if pkg in {"wine32", "wine32:i386"}:
            state["wine32"] = True
        self._save(state)
        journal.record("install", f"Installed {pkg}", {"type": "opener_sim_package", "package": pkg})
        return True, "installed"

    def launch(self, argv: list[str], env: dict[str, str] | None = None, cwd: Path | None = None, log: Path | None = None) -> dict[str, Any]:
        strategy = (env or {}).get("SIOS_OPEN_STRATEGY", "")
        fails = strategy in self._state().get("fail", [])
        return {"pid": 4242, "error": "", "proc": None, "fails": fails, "argv": argv}

    def check_alive(self, handle: dict[str, Any], wait: float, before_windows: set[str]) -> tuple[bool, str]:
        if handle.get("fails"):
            return False, "the program stopped with an error (simulated)"
        return True, "a window appeared (simulated)"

    def stop(self, handle: dict[str, Any]) -> None:
        return

    def run(self, argv: list[str], timeout: int = 120, env: dict[str, str] | None = None, cwd: Path | None = None) -> tuple[int, str]:
        return 0, "simulated"


def get_system() -> RealSystem:
    return SimulatedSystem() if simulated() else RealSystem()
