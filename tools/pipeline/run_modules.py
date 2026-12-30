#!/usr/bin/env python3
"""Run unittest modules, optionally in parallel worker processes.

Each worker gets a private SIOS_HOME and a private /tmp (via an unprivileged
user + mount namespace), so tests that use fixed /tmp paths cannot collide.
Output of every module is replayed in module order, and the exit status is
non-zero if any module failed.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RAN_RE = re.compile(r"^Ran (\d+) tests? in ([\d.]+)s", re.M)


def private_tmp_available() -> bool:
    if not shutil.which("unshare"):
        return False
    probe = subprocess.run(
        ["unshare", "-Urm", "--propagation", "unchanged", "sh", "-c", "mount -t tmpfs tmpfs /tmp && test -d /tmp"],
        capture_output=True,
    )
    return probe.returncode == 0


def run_module(module: str, private_tmp: bool, log_dir: Path) -> dict[str, object]:
    home = tempfile.mkdtemp(prefix="sios-test-home-")
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": f"{ROOT / 'src'}:{ROOT / 'tests'}",
        "SIOS_HOME": home,
        "SIOS_LLM": "mock",
        "SIOS_COMFORT": "off",
        "SIOS_ROOT": str(ROOT),
    })
    cmd = [sys.executable, "-m", "unittest", "-v", f"tests.{module}"]
    if private_tmp:
        # Keep the X11 socket directory visible inside the private /tmp.
        inner = (
            'if [ -d /tmp/.X11-unix ]; then x11=$(mktemp -d /var/tmp/sios-x11-XXXXXX) && mount --bind /tmp/.X11-unix "$x11"; fi; '
            'mount -t tmpfs tmpfs /tmp; '
            'if [ -n "${x11:-}" ]; then mkdir -p /tmp/.X11-unix && mount --bind "$x11" /tmp/.X11-unix; fi; '
            'exec "$@"'
        )
        cmd = ["unshare", "-Urm", "--propagation", "unchanged", "sh", "-c", inner, "sh", *cmd]
    start = time.monotonic()
    proc = subprocess.run(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    wall = time.monotonic() - start
    shutil.rmtree(home, ignore_errors=True)
    (log_dir / f"{module}.log").write_text(proc.stdout, encoding="utf-8")
    match = RAN_RE.search(proc.stdout)
    return {
        "module": module,
        "rc": proc.returncode,
        "wall": wall,
        "tests": int(match.group(1)) if match else 0,
        "output": proc.stdout,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--jobs", type=int, default=1)
    ap.add_argument("--shared-tmp", action="store_true", help="do not isolate /tmp per worker")
    ap.add_argument("modules", nargs="*")
    args = ap.parse_args()
    modules = [m.replace("tests.", "", 1).removesuffix(".py") for m in args.modules]
    if not modules:
        modules = [line.strip() for line in sys.stdin.read().split() if line.strip()]
    if not modules:
        print("no test modules selected", file=sys.stderr)
        return 2
    jobs = max(1, args.jobs)
    private_tmp = jobs > 1 and not args.shared_tmp and private_tmp_available()
    if jobs > 1 and not private_tmp and not args.shared_tmp:
        print("note: private /tmp unavailable; running in parallel with shared /tmp")
    log_dir = Path(tempfile.mkdtemp(prefix="sios-module-logs-"))
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        results = list(pool.map(lambda m: run_module(m, private_tmp, log_dir), modules))
    wall = time.monotonic() - start
    total = 0
    failed: list[str] = []
    for res in results:
        print(f"===== {res['module']} (exit {res['rc']}, {res['wall']:.1f}s)")
        print(str(res["output"]).rstrip())
        total += int(res["tests"])  # type: ignore[call-overload]
        if res["rc"] != 0:
            failed.append(str(res["module"]))
    print("\n----------------------------------------------------------------------")
    print(f"Ran {total} tests across {len(modules)} modules in {wall:.1f}s (jobs={jobs}, private_tmp={private_tmp})")
    if failed:
        print("FAILED modules: " + ", ".join(failed))
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
