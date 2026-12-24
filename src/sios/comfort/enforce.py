"""Enforcement: keep SiOS's heavy work inside the comfort budget.

Layers, from strongest to weakest, chosen automatically:
1. cgroups v2 (CPUQuota, MemoryHigh, low CPU/IO weight) when a writable
   cgroup is available, or systemd-run --user --scope when a user bus exists.
2. Otherwise nice + ionice, plus Ollama's own num_thread limit.

Set SIOS_COMFORT=off to disable the scheduler (used for before/after tests).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from sios.comfort.budget import Budget, current

CGROUP_ROOT = Path("/sys/fs/cgroup")


def enabled() -> bool:
    import sys

    if os.environ.get("SIOS_COMFORT") == "off":
        return False
    # The unit test suite must not depend on live sensors or slow jobs down.
    if os.environ.get("SIOS_LLM") == "mock" and not os.environ.get("SIOS_COMFORT_IN_TESTS"):
        return False
    del sys
    return True


# ------------------------------------------------------------------ cgroups
def _writable(path: Path) -> bool:
    return os.access(path, os.W_OK)


def cgroup_base() -> Path | None:
    """A cgroup directory we may create children in, if any."""
    override = os.environ.get("SIOS_CGROUP_ROOT")
    if override:
        p = Path(override)
        return p if p.is_dir() and _writable(p) else None
    if not (CGROUP_ROOT / "cgroup.controllers").exists():
        return None
    try:
        rel = Path("/proc/self/cgroup").read_text().strip().split("0::", 1)[1]
    except (OSError, IndexError):
        rel = "/"
    own = CGROUP_ROOT / rel.lstrip("/")
    for candidate in (own, CGROUP_ROOT):
        if _writable(candidate) and _writable(candidate / "cgroup.procs"):
            return candidate
    return None


def systemd_user_available() -> bool:
    if not shutil.which("systemd-run"):
        return False
    try:
        proc = subprocess.run(
            ["systemd-run", "--user", "--scope", "--quiet", "true"],
            capture_output=True, timeout=5, check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def method() -> str:
    if cgroup_base() is not None:
        return "cgroup"
    if systemd_user_available():
        return "systemd"
    return "nice"


def ensure_cgroup(name: str, cpu_cores: float, memory_high_mb: float | None, low_weight: bool) -> Path | None:
    base = cgroup_base()
    if base is None:
        return None
    group = base / name
    try:
        group.mkdir(exist_ok=True)
        quota = max(10000, int(cpu_cores * 100000))
        (group / "cpu.max").write_text(f"{quota} 100000")
        if low_weight and (group / "cpu.weight").exists():
            (group / "cpu.weight").write_text("20")
        if memory_high_mb and (group / "memory.high").exists():
            (group / "memory.high").write_text(str(int(memory_high_mb * 1024 * 1024)))
        if low_weight and (group / "io.weight").exists():
            (group / "io.weight").write_text("20")
        return group
    except OSError:
        return None


def move_pid(group: Path, pid: int) -> bool:
    try:
        (group / "cgroup.procs").write_text(str(pid))
        return True
    except OSError:
        return False


# ------------------------------------------------------------------ priority
def lower_priority(pid: int, nice: int = 10) -> None:
    try:
        current_nice = os.getpriority(os.PRIO_PROCESS, pid)
        if current_nice < nice:
            os.setpriority(os.PRIO_PROCESS, pid, nice)
    except (OSError, PermissionError):
        pass
    if shutil.which("ionice"):
        subprocess.run(["ionice", "-c", "3", "-p", str(pid)], capture_output=True, check=False)


def restore_priority(pid: int) -> None:
    try:
        os.setpriority(os.PRIO_PROCESS, pid, 0)
    except OSError:
        pass
    if shutil.which("ionice"):
        subprocess.run(["ionice", "-c", "2", "-n", "4", "-p", str(pid)], capture_output=True, check=False)


def pids_named(name: str) -> list[int]:
    out = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            comm = (entry / "comm").read_text().strip()
        except OSError:
            continue
        if comm == name or comm.startswith(name):
            out.append(int(entry.name))
    return out


def background_prefix(budget: Budget | None = None) -> list[str]:
    """Command prefix for background jobs (nice/ionice; cgroup handled by wrap)."""
    if not enabled():
        return []
    prefix: list[str] = []
    if shutil.which("nice"):
        prefix += ["nice", "-n", "15"]
    if shutil.which("ionice"):
        prefix += ["ionice", "-c", "3"]
    del budget
    return prefix


def wrap_background(argv: list[str], budget: Budget | None = None) -> list[str]:
    """Full command for a background job, placed in a limited cgroup if possible."""
    if not enabled():
        return list(argv)
    budget = budget or current()
    cores = max(1, budget.background_cores or 1)
    if method() == "systemd":
        return [
            "systemd-run", "--user", "--scope", "--quiet",
            "-p", f"CPUQuota={int(cores * 100)}%", "-p", "CPUWeight=20", "-p", "IOWeight=20",
            *background_prefix(), *argv,
        ]
    return [*background_prefix(), *argv]


def place_background(pid: int, budget: Budget | None = None) -> str:
    """Apply limits to a started background process. Returns the method used."""
    if not enabled():
        return "off"
    budget = budget or current()
    group = ensure_cgroup("sios-background", max(1, budget.background_cores or 1), None, low_weight=True)
    if group is not None and move_pid(group, pid):
        lower_priority(pid, 15)
        return "cgroup"
    lower_priority(pid, 15)
    return "nice"


# ------------------------------------------------------------------ interactive guard
_INTERACTIVE = 0
_LOCK = threading.Lock()


def interactive_active() -> bool:
    with _LOCK:
        if _INTERACTIVE > 0:
            return True
    marker = _marker()
    try:
        return time.time() - marker.stat().st_mtime < 120
    except OSError:
        return False


def _marker() -> Path:
    from sios.paths import sios_home

    return sios_home() / "comfort" / "interactive"


class interactive:
    """Marks that the user is waiting for a chat reply (priority over background work)."""

    def __enter__(self) -> "interactive":
        global _INTERACTIVE
        with _LOCK:
            _INTERACTIVE += 1
        try:
            m = _marker()
            m.parent.mkdir(parents=True, exist_ok=True)
            m.touch()
        except OSError:
            pass
        return self

    def __exit__(self, *exc: object) -> None:
        global _INTERACTIVE
        with _LOCK:
            _INTERACTIVE = max(0, _INTERACTIVE - 1)
        if _INTERACTIVE == 0:
            try:
                _marker().unlink()
            except OSError:
                pass


# ------------------------------------------------------------------ ollama
_OLLAMA_STATE: dict[str, Any] = {"last": 0.0, "applied": None}


def tune_ollama(budget: Budget, base: str = "http://127.0.0.1:11434") -> dict[str, Any]:
    """Put Ollama's runner processes under the budget (cgroup or nice)."""
    info: dict[str, Any] = {"method": "off"}
    if not enabled():
        return info
    pids = pids_named("ollama")
    # Leave one core of the budget? No: interactive inference may use the whole AI share.
    group = ensure_cgroup("sios-ai", budget.ai_cores, None, low_weight=False)
    placed = 0
    for pid in pids:
        if group is not None and move_pid(group, pid):
            placed += 1
        # Interactive replies should not be niced down; background runners are.
    info["method"] = "cgroup" if placed else ("nice" if pids else "none")
    info["pids"] = len(pids)
    if budget.memory_tight:
        info["unloaded"] = unload_models(base)
    return info


def unload_models(base: str = "http://127.0.0.1:11434") -> list[str]:
    unloaded: list[str] = []
    try:
        with urllib.request.urlopen(base + "/api/ps", timeout=2) as resp:
            models = json.loads(resp.read().decode()).get("models") or []
        for m in models:
            name = m.get("name")
            req = urllib.request.Request(
                base + "/api/generate",
                data=json.dumps({"model": name, "keep_alive": 0}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=10).read()
            unloaded.append(name)
    except Exception:
        pass
    return unloaded


def llm_plan(interactive_request: bool = True) -> tuple[Budget, Any]:
    """Budget and placement for the next model call."""
    from sios.comfort.budget import get_mode
    from sios.comfort.placement import choose
    from sios.comfort.sensors import sample

    reading = sample()
    budget = current_from(reading, get_mode())
    placement = choose(reading, budget, None, interactive=interactive_request)
    return budget, placement


def current_from(reading: Any, mode: str) -> Budget:
    from sios.comfort.budget import compute

    return compute(reading, mode)
