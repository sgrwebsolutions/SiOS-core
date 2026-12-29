"""Kernel seccomp-BPF filter generator for bwrap sandboxes (ADR 0056 Round 2).

Generates a real kernel BPF program via libseccomp (python3-seccomp) that denies
dangerous syscalls with EPERM while keeping Python and Wine working cleanly.
"""

from __future__ import annotations

import errno
import os
import tempfile
from pathlib import Path

try:
    import seccomp as _seccomp  # type: ignore
    HAVE_SECCOMP = True
except Exception:
    try:
        import pyseccomp as _seccomp  # type: ignore
        HAVE_SECCOMP = True
    except Exception:
        _seccomp = None
        HAVE_SECCOMP = False

DENIED_SYSCALLS: tuple[str, ...] = (
    "ptrace",
    "keyctl",
    "add_key",
    "request_key",
    "mount",
    "umount2",
    "pivot_root",
    "kexec_load",
    "kexec_file_load",
    "bpf",
    "perf_event_open",
    "userfaultfd",
    "unshare",
    "setns",
    "io_uring_setup",
    "io_uring_enter",
    "io_uring_register",
    "swapon",
    "swapoff",
    "reboot",
    "init_module",
    "finit_module",
    "delete_module",
)


def build_seccomp_bpf_bytes(*, wine_compat: bool = False) -> bytes | None:
    """Compile a seccomp-BPF denylist program using libseccomp. Returns raw BPF bytes or None."""
    if not HAVE_SECCOMP or _seccomp is None:
        return None
    flt = _seccomp.SyscallFilter(defaction=_seccomp.ALLOW)
    if wine_compat:
        for arch_name in ('X86', 'X32'):
            arch = getattr(_seccomp.Arch, arch_name, None)
            if arch is not None:
                try:
                    flt.add_arch(arch)
                except (OSError, ValueError, RuntimeError):
                    pass
    syscalls = list(DENIED_SYSCALLS)
    if not wine_compat:
        syscalls.append("personality")
    for name in syscalls:
        try:
            flt.add_rule(_seccomp.ERRNO(errno.EPERM), name)
        except (OSError, ValueError, RuntimeError):
            continue
    with tempfile.TemporaryFile() as tf:
        flt.export_bpf(tf)
        tf.seek(0)
        return tf.read()


class SeccompUnavailableError(RuntimeError):
    """Raised when seccomp-BPF filter compilation is unavailable and fail-closed mode is enforced."""


def open_seccomp_bpf_temp(*, wine_compat: bool = False, fail_closed: bool = False):
    """Return an open, seeked-to-0 TemporaryFile containing compiled BPF bytes.

    When fail_closed=True, raises SeccompUnavailableError instead of returning None.
    """
    data = build_seccomp_bpf_bytes(wine_compat=wine_compat)
    if not data:
        if fail_closed:
            raise SeccompUnavailableError(
                "seccomp_unavailable_fail_closed: python3-seccomp is unavailable; refusing to execute untrusted code unfiltered."
            )
        return None
    tf = tempfile.TemporaryFile()
    tf.write(data)
    tf.flush()
    tf.seek(0)
    os.set_inheritable(tf.fileno(), True)
    return tf


def ensure_cached_bpf_file(*, wine_compat: bool = False) -> Path | None:
    """Write (or reuse) a cached BPF filter file for exec wrappers like opener Wine sandbox."""
    data = build_seccomp_bpf_bytes(wine_compat=wine_compat)
    if not data:
        return None
    cache_dir = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp") / f"sios-seccomp-{os.getuid()}"
    cache_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(cache_dir, 0o700)
    except OSError:
        pass
    p = cache_dir / ("wine.bpf" if wine_compat else "default.bpf")
    if not p.exists() or p.read_bytes() != data:
        tmp = p.with_suffix(".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, p)
    return p
