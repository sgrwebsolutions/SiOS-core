"""Background jobs (self-improvement, bench, Hive verification) with defer/pause.

A background job only runs while the machine is comfortable and the user is
not waiting for a chat reply. While it runs, a small watcher pauses it
(SIGSTOP) when the user becomes active or a chat reply starts, and resumes it
(SIGCONT) when things are comfortable again. Jobs wait in a queue up to a
time limit; after that they are reported as deferred.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from sios.comfort import enforce
from sios.comfort.budget import current


@dataclass
class JobResult:
    status: str  # "done", "deferred", "failed"
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    waited_s: float = 0.0
    paused_s: float = 0.0
    pauses: int = 0
    method: str = ""
    reason: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


def comfortable_for_background() -> tuple[bool, str]:
    if not enforce.enabled():
        return True, ""
    if enforce.interactive_active():
        return False, "you're waiting for a reply"
    budget = current()
    if not budget.background_allowed:
        if budget.reading.get("user_active"):
            return False, "you're using the computer"
        return False, ", ".join(budget.reasons) or "the computer isn't comfortable"
    return True, ""


def _queue_file() -> Path:
    from sios.paths import sios_home

    p = sios_home() / "comfort"
    p.mkdir(parents=True, exist_ok=True)
    return p / "deferred.jsonl"


def defer(name: str, argv: list[str], reason: str) -> None:
    try:
        with _queue_file().open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"name": name, "argv": argv, "reason": reason, "at": time.time()}) + "\n")
    except OSError:
        pass


def deferred() -> list[dict[str, Any]]:
    try:
        return [json.loads(line) for line in _queue_file().read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError):
        return []


def wait_until_comfortable(max_wait: float, poll: float = 1.0) -> tuple[bool, float, str]:
    start = time.monotonic()
    while True:
        ok, reason = comfortable_for_background()
        if ok:
            return True, time.monotonic() - start, ""
        if time.monotonic() - start >= max_wait:
            return False, time.monotonic() - start, reason
        time.sleep(poll)


def run_background(
    argv: list[str],
    name: str = "background job",
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
    max_wait: float = 60.0,
    poll: float = 1.0,
    capture: bool = True,
) -> JobResult:
    """Run argv as background work, deferring or pausing it to protect the user."""
    if not enforce.enabled():
        proc = subprocess.run(argv, cwd=cwd, env=env, capture_output=capture, text=True, timeout=timeout, check=False)
        return JobResult("done" if proc.returncode == 0 else "failed", proc.returncode, proc.stdout or "", proc.stderr or "", method="off")

    ok, waited, reason = wait_until_comfortable(max_wait, poll)
    if not ok:
        defer(name, list(argv), reason)
        return JobResult("deferred", waited_s=waited, reason=reason)

    budget = current()
    slots_lock = _Slots(budget.background_slots or 1)
    slots_lock.acquire()
    try:
        cmd = enforce.wrap_background(argv, budget)
        proc = subprocess.Popen(
            cmd, cwd=cwd, env=env, text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            start_new_session=True,
        )
        method = enforce.place_background(proc.pid, budget)
        paused = False
        paused_s = 0.0
        pauses = 0
        pause_start = 0.0
        started = time.monotonic()
        out = err = ""
        while True:
            try:
                out, err = proc.communicate(timeout=poll)
                break
            except subprocess.TimeoutExpired:
                pass
            good, _why = comfortable_for_background()
            if not good and not paused:
                _signal_group(proc.pid, signal.SIGSTOP)
                paused, pause_start = True, time.monotonic()
                pauses += 1
            elif good and paused:
                _signal_group(proc.pid, signal.SIGCONT)
                paused = False
                paused_s += time.monotonic() - pause_start
            if timeout and time.monotonic() - started - paused_s > timeout:
                if paused:
                    _signal_group(proc.pid, signal.SIGCONT)
                _signal_group(proc.pid, signal.SIGKILL)
                out, err = proc.communicate()
                break
        if paused:
            paused_s += time.monotonic() - pause_start
    finally:
        slots_lock.release()
    return JobResult(
        "done" if proc.returncode == 0 else "failed",
        proc.returncode, out or "", err or "", waited, paused_s, pauses, method,
    )


def _signal_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass


class _Slots:
    """Limit parallel background jobs with lock files in SIOS_HOME."""

    def __init__(self, slots: int) -> None:
        self.slots = max(1, slots)
        self.fh: Any = None

    def acquire(self) -> None:
        import fcntl

        from sios.paths import sios_home

        folder = sios_home() / "comfort"
        folder.mkdir(parents=True, exist_ok=True)
        while True:
            for i in range(self.slots):
                fh = open(folder / f"slot{i}.lock", "w")
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.fh = fh
                    return
                except OSError:
                    fh.close()
            time.sleep(0.5)

    def release(self) -> None:
        import fcntl

        if self.fh is not None:
            try:
                fcntl.flock(self.fh, fcntl.LOCK_UN)
            finally:
                self.fh.close()
                self.fh = None


def run_callable_later(fn: Callable[[], Any], name: str) -> Any:
    ok, _ = comfortable_for_background()
    if not ok:
        defer(name, [], "not comfortable")
        return None
    return fn()
