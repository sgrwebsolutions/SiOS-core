#!/usr/bin/env python3
"""Run unittest modules, optionally in parallel worker processes.

Each worker gets its own SIOS_HOME. Workers use the normal host environment.
Heavy modules are split into independent classes.
Every discovered test runs exactly once. Output is printed as modules finish.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RAN_RE = re.compile(r"^Ran (\d+) tests? in ([\d.]+)s", re.M)

# Start the longest units first so the critical path begins immediately.
PRIORITY = [
    "test_hive.SimulationTests",
    "test_hive",
    "test_self_improve_ants_u86",
    "test_smart_resume_and_finder",
    "test_resume_and_chat_deeplinks",
    "test_open_anything_u82",
    "test_bench_llm",
    "test_voice_input",
    "test_voice_speak_and_unified_profiles",
    "test_app_setup_u79",
    "test_ants_p2p",
    "test_hive_v1",
    "test_improve",
]
SPLIT_MODULES = ("test_hive", "test_self_improve_ants_u86")

PRIVATE_TMP = (
    'x11=""; '
    'if [ -d /tmp/.X11-unix ]; then x11=$(mktemp -d /var/tmp/sios-x11-XXXXXX) || exit 1; '
    'mount --bind /tmp/.X11-unix "$x11" || exit 1; fi; '
    'mount -t tmpfs -o mode=1777 tmpfs /tmp || exit 1; '
    'if [ -n "$x11" ]; then mkdir -p /tmp/.X11-unix && mount --bind "$x11" /tmp/.X11-unix || exit 1; '
    'umount "$x11" || exit 1; rmdir "$x11"; fi; '
    'mkdir -p "$SIOS_HOME" && chmod 700 "$SIOS_HOME" || exit 1; '
    'exec "$@"'
)


def private_tmp_available() -> bool:
    if not shutil.which("unshare"):
        return False
    probe = subprocess.run(
        ["unshare", "-Urm", "--propagation", "unchanged", "sh", "-c", "mount -t tmpfs tmpfs /tmp && test -d /tmp"],
        capture_output=True,
    )
    return probe.returncode == 0


def discover_all() -> list[str]:
    sys.path[:0] = [str(ROOT), str(ROOT / "src"), str(ROOT / "tests")]
    import unittest

    loader = unittest.TestLoader()
    # Discovery is the authoritative list used by the original serial suite.
    suite = loader.discover(str(ROOT / "tests"))
    for err in loader.errors:
        print(err, file=sys.stderr)

    found: dict[str, None] = {}

    def visit(node: object) -> None:
        if isinstance(node, unittest.TestSuite):
            for child in node:
                visit(child)
        elif isinstance(node, unittest.TestCase):
            found[node.id().split(".")[0]] = None

    visit(suite)
    if loader.errors:
        raise SystemExit(1)
    return sorted(found)


def split_module(module: str) -> list[str]:
    if module not in SPLIT_MODULES:
        return [module]
    sys.path[:0] = [str(ROOT), str(ROOT / "src"), str(ROOT / "tests")]
    import importlib
    import unittest

    mod = importlib.import_module("tests." + module)
    if hasattr(mod, "setUpModule") or hasattr(mod, "load_tests"):
        return [module]
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(mod)
    classes: dict[str, None] = {}

    def visit(node: object) -> None:
        if isinstance(node, unittest.TestSuite):
            for child in node:
                visit(child)
        elif isinstance(node, unittest.TestCase):
            classes[module + "." + node.__class__.__name__] = None

    visit(suite)
    return list(classes) or [module]


def run_module(module: str, private_tmp: bool) -> dict[str, object]:
    home = tempfile.mkdtemp(prefix="sios-test-home-")
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "src"), str(ROOT / "tests")]),
        "SIOS_HOME": home,
        "SIOS_LLM": "mock",
        "SIOS_COMFORT": "off",
        "SIOS_ROOT": str(ROOT),
    })
    cmd = [sys.executable, "-m", "unittest", "-v", "tests." + module]
    if private_tmp:
        cmd = ["unshare", "-Urm", "--propagation", "unchanged", "sh", "-c", PRIVATE_TMP, "sh", *cmd]
    start = time.monotonic()
    try:
        proc = subprocess.run(
            cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace",
        )
        rc, output = proc.returncode, proc.stdout
    finally:
        shutil.rmtree(home, ignore_errors=True)
    wall = time.monotonic() - start
    matches = RAN_RE.findall(output)
    tests = int(matches[-1][0]) if matches else 0
    if rc == 0 and not matches:
        rc = 1
        output += "\nERROR: test process produced no unittest summary\n"
    skipped = 0
    for m in re.finditer(r"^(?:OK|FAILED) \((.*)\)$", output, re.M):
        sm = re.search(r"skipped=(\d+)", m.group(1))
        if sm:
            skipped = int(sm.group(1))
    return {"module": module, "rc": rc, "wall": wall, "tests": tests, "skipped": skipped, "output": output}


def normalize(name: str) -> str:
    name = name.removesuffix(".py")
    if name.startswith("tests."):
        name = name[len("tests."):]
    return name


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--jobs", type=int, default=1)
    ap.add_argument("--all", action="store_true", help="run every module found by unittest discovery")
    ap.add_argument("--shared-tmp", action="store_true", help="do not isolate /tmp per worker")
    ap.add_argument("--private-tmp", action="store_true", help="isolate /tmp per worker (experimental)")
    ap.add_argument("modules", nargs="*")
    args = ap.parse_args()
    modules = [normalize(m) for m in args.modules]
    if args.all:
        modules = discover_all()
    elif not modules:
        modules = [normalize(line) for line in sys.stdin.read().split() if line.strip()]
    if not modules:
        print("no test modules selected", file=sys.stderr)
        return 2
    modules = list(dict.fromkeys(modules))
    jobs = max(1, args.jobs)
    # Preserve the normal process and /tmp environment by default: a user
    # namespace changes ownership checks. Private /tmp remains opt-in.
    private_tmp = False
    if args.private_tmp and jobs > 1:
        private_tmp = private_tmp_available()
        if not private_tmp:
            raise SystemExit("private /tmp requested but user/mount namespaces are unavailable")
    units: list[str] = []
    for module in modules:
        units.extend(split_module(module) if jobs > 1 else [module])
    if jobs > 1:
        rank = {name: i for i, name in enumerate(PRIORITY)}

        def priority(unit: str) -> int:
            if unit in rank:
                return rank[unit]
            return rank.get(unit.split(".")[0], len(PRIORITY))

        units.sort(key=priority)

    start = time.monotonic()
    total = 0
    skipped = 0
    failed: list[str] = []
    lock = threading.Lock()
    problems: list[str] = []
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = [pool.submit(run_module, unit, private_tmp) for unit in units]
        for future in as_completed(futures):
            res = future.result()
            output = str(res["output"])
            with lock:
                print(f"===== {res['module']} (exit {res['rc']}, {res['wall']:.1f}s)")
                print(output.rstrip(), flush=True)
            total += int(res["tests"])  # type: ignore[call-overload]
            skipped += int(res["skipped"])  # type: ignore[call-overload]
            if res["rc"] != 0:
                failed.append(str(res["module"]))
                problems.extend(line for line in output.splitlines() if line.startswith(("FAIL: ", "ERROR: ")))
    wall = time.monotonic() - start
    print("\n----------------------------------------------------------------------")
    for line in problems:
        print(line)
    print(f"Ran {total} tests across {len(modules)} modules in {wall:.1f}s (jobs={jobs}, private_tmp={private_tmp})")
    if failed:
        print("FAILED modules: " + ", ".join(sorted(failed)))
        return 1
    print(f"OK (skipped={skipped})" if skipped else "OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
