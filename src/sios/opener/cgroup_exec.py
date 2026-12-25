"""Run a command inside a cgroup v2 with memory/pids/cpu limits (ADR 0044).

Usage: python -m sios.opener.cgroup_exec --parent DIR --name NAME --memory-mb N --pids N --cpu-pct N -- CMD...

The wrapper creates DIR/NAME, sets limits, moves itself into the cgroup and
execs CMD, so every child (bwrap, wine, wineserver) inherits the limits.
Exit status 137 plus a note means the kernel OOM-killed the program.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    opts: dict[str, str] = {}
    i = 0
    while i < len(argv) and argv[i] != "--":
        if argv[i].startswith("--") and i + 1 < len(argv):
            opts[argv[i][2:]] = argv[i + 1]
            i += 2
        else:
            i += 1
    cmd = argv[i + 1:] if i < len(argv) and argv[i] == "--" else []
    if not cmd:
        print("cgroup_exec: no command", file=sys.stderr)
        return 2
    parent = Path(opts.get("parent", ""))
    name = opts.get("name", f"sios-{os.getpid()}")
    cg = parent / name
    try:
        cg.mkdir(exist_ok=True)
        if "memory-mb" in opts:
            (cg / "memory.max").write_text(str(int(opts["memory-mb"]) * 1024 * 1024))
            try:
                (cg / "memory.swap.max").write_text("0")
            except OSError:
                pass
            try:
                (cg / "memory.oom.group").write_text("1")
            except OSError:
                pass
        if "pids" in opts:
            (cg / "pids.max").write_text(str(int(opts["pids"])))
        if "cpu-pct" in opts:
            pct = int(opts["cpu-pct"])
            (cg / "cpu.max").write_text(f"{pct * 1000} 100000")
        (cg / "cgroup.procs").write_text(str(os.getpid()))
    except OSError as exc:
        print(f"cgroup_exec: cannot apply cgroup limits: {exc}", file=sys.stderr)
    os.execvp(cmd[0], cmd)
    return 127


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
