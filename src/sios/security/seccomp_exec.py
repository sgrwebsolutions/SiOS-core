"""Exec wrapper: opens a compiled seccomp-BPF file and passes its FD to `bwrap --seccomp <fd>`."""

from __future__ import annotations

import os
import sys


def main() -> int:
    if len(sys.argv) < 5 or sys.argv[1] != "--bpf" or "--" not in sys.argv:
        print("usage: python3 -m sios.security.seccomp_exec --bpf <file> -- bwrap ...", file=sys.stderr)
        return 2
    bpf_path = sys.argv[2]
    sep = sys.argv.index("--")
    cmd = sys.argv[sep + 1:]
    fd = os.open(bpf_path, os.O_RDONLY)
    os.set_inheritable(fd, True)
    # Inject --seccomp <fd> right after `bwrap`
    if cmd and os.path.basename(cmd[0]) == "bwrap":
        cmd = [cmd[0], "--seccomp", str(fd), *cmd[1:]]
    os.execvp(cmd[0], cmd)
    return 127


if __name__ == "__main__":
    raise SystemExit(main())
