"""Exec wrapper: opens a compiled seccomp-BPF file and passes its FD to `bwrap --seccomp <fd>`.

Fail-closed: refuses to exec if the BPF file is missing/empty or if the target is not `bwrap`.
"""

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
    if not cmd or os.path.basename(cmd[0]) != "bwrap":
        print("seccomp_unavailable_fail_closed: seccomp_exec requires bwrap as target command.", file=sys.stderr)
        return 1
    if not os.path.isfile(bpf_path) or os.path.getsize(bpf_path) == 0:
        print(f"seccomp_unavailable_fail_closed: missing or empty seccomp BPF file: {bpf_path}", file=sys.stderr)
        return 1
    fd = os.open(bpf_path, os.O_RDONLY)
    os.set_inheritable(fd, True)
    cmd = [cmd[0], "--seccomp", str(fd), *cmd[1:]]
    os.execvp(cmd[0], cmd)
    return 127


if __name__ == "__main__":
    raise SystemExit(main())
