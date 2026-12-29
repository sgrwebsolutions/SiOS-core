"""Sandbox runner and static safety checker for Tier B self-written script recipes (ADR 0022).

Safety invariants:
1. Static safety checker blocks dangerous patterns (rm -rf /, dd to block devices,
   bootloader/EFI writes, curl|sh from unknown hosts, credential file access) unless
   explicitly confirmed.
2. Scripts ALWAYS run in an isolated sandbox first (bubblewrap / firejail / unshare /
   restricted_tempdir fallback), with network disabled unless declared, a strict timeout,
   and a full filesystem diff captured.
3. Produces a human-readable summary of what the script does so the user can review it
   before confirming real execution under the undo journal.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

TRUSTED_SCRIPT_HOSTS: frozenset[str] = frozenset(
    {
        "deb.debian.org",
        "security.debian.org",
        "flathub.org",
        "github.com",
        "raw.githubusercontent.com",
    }
)


@dataclass
class SafetyFinding:
    code: str
    severity: str  # "block" | "warn"
    message: str
    match: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SafetyReport:
    safe: bool
    blocked: bool
    requires_explicit_confirmation: bool
    findings: list[SafetyFinding] = field(default_factory=list)
    readable_summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "safe": self.safe,
            "blocked": self.blocked,
            "requires_explicit_confirmation": self.requires_explicit_confirmation,
            "findings": [f.to_dict() for f in self.findings],
            "readable_summary": self.readable_summary,
        }


@dataclass
class SandboxResult:
    ok: bool
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    sandbox_backend: str
    allow_network: bool
    fs_diff: dict[str, list[str]] = field(default_factory=lambda: {"created": [], "modified": [], "deleted": []})
    duration_s: float = 0.0
    seccomp_enabled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_DANGER_RULES: list[tuple[str, str, re.Pattern[str]]] = [
    (
        "rm_rf_root",
        "Destructive recursive delete of root or home directory",
        re.compile(r"\brm\s+[^\n]*(?:-[a-zA-Z]*r[a-zA-Z]*f|-[a-zA-Z]*f[a-zA-Z]*r|--recursive)[^\n]*(?:\s+/(?:\*|\s|$)|\s+~(?:\s|/|$)|\s+\$HOME\b)"),
    ),
    (
        "dd_disk_write",
        "Raw disk write via dd to a block device",
        re.compile(r"\bdd\b[^\n]*\bof=/dev/(?:sd[a-z]|nvme\d+n\d+|vd[a-z]|mmcblk\d+|hd[a-z]|disk)"),
    ),
    (
        "disk_format",
        "Disk formatting or partitioning command (mkfs/wipefs/fdisk/parted)",
        re.compile(r"\b(?:mkfs(?:\.[a-z0-9]+)?|wipefs|fdisk|sfdisk|parted)\b"),
    ),
    (
        "bootloader_efi",
        "Bootloader or EFI modification",
        re.compile(r"(?:/boot/efi|/boot/grub|/etc/default/grub|\bgrub-install\b|\bupdate-grub\b|\befibootmgr\b)"),
    ),
    (
        "pipe_to_shell",
        "Piping remote download directly into a shell or interpreter",
        re.compile(r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+)?(?:sh|bash|dash|zsh|python3?)\b"),
    ),
    (
        "credential_access",
        "Access to credentials, SSH keys, shadow passwords, or secret tokens",
        re.compile(
            r"(?:/etc/shadow|/etc/sudoers|~/.ssh|\.ssh/id_|\.aws/credentials|\.netrc|\.gnupg|"
            r"GITHUB_TOKEN|AWS_SECRET_ACCESS_KEY|wallet\.dat)"
        ),
    ),
    (
        "fork_bomb",
        "Fork bomb pattern",
        re.compile(r":\(\)\s*\{\s*:\s*\|\s*:&\s*\};\s*:"),
    ),
    (
        "chmod_root",
        "Recursive world-writable permission change on root",
        re.compile(r"\bchmod\s+-R\s+777\s+/\b"),
    ),
]


def script_sha256(script: str) -> str:
    return hashlib.sha256((script or "").encode("utf-8")).hexdigest()


def summarize_script(script: str, language: str = "bash", allow_network: bool = False) -> str:
    """Produce a plain-language summary of what a script recipe does for user confirmation."""
    lines = [ln.strip() for ln in (script or "").splitlines() if ln.strip() and not ln.strip().startswith("#")]
    actions: list[str] = []
    text = script or ""
    if re.search(r"\bapt(?:-get)?\s+install\b", text):
        actions.append("installs system package(s)")
    if re.search(r"\bflatpak\s+install\b", text):
        actions.append("installs Flatpak app(s)")
    if re.search(r"\bsystemctl\b", text):
        actions.append("manages a system service")
    if re.search(r'(?:>|tee\b|write_text|open\([^)]*w)', text):
        actions.append("writes local file(s)")
    if re.search(r"\b(?:mkdir|makedirs)\b", text):
        actions.append("creates folder(s)")
    if re.search(r"\b(?:curl|wget|urllib|requests)\b", text):
        actions.append("makes network request(s)")
    if not actions:
        actions.append("runs local configuration commands")
    net_str = "allowed (declared)" if allow_network else "blocked"
    return f"{language.capitalize()} script ({len(lines)} line(s), network: {net_str}): " + ", ".join(actions) + "."


def check_script_safety(
    script: str,
    language: str = "bash",
    *,
    allow_network: bool = False,
    trusted_hosts: frozenset[str] = TRUSTED_SCRIPT_HOSTS,
) -> SafetyReport:
    """Static safety checker for self-written script recipes."""
    text = script or ""
    findings: list[SafetyFinding] = []

    for code, message, pattern in _DANGER_RULES:
        m = pattern.search(text)
        if not m:
            continue
        if code == "pipe_to_shell":
            # Allow only if URL host is explicitly in trusted_hosts; still warn
            host_m = re.search(r"https?://([^/\s'\"]+)", m.group(0))
            host = host_m.group(1).lower() if host_m else ""
            if host in trusted_hosts:
                findings.append(SafetyFinding(code=code, severity="warn", message=f"{message} (trusted host {host})", match=m.group(0)[:120]))
                continue
        findings.append(SafetyFinding(code=code, severity="block", message=message, match=m.group(0)[:120]))

    blocked = any(f.severity == "block" for f in findings)
    summary = summarize_script(text, language, allow_network)
    return SafetyReport(
        safe=not blocked,
        blocked=blocked,
        requires_explicit_confirmation=True,
        findings=findings,
        readable_summary=summary,
    )


def _probe_bwrap() -> bool:
    if not shutil.which("bwrap"):
        return False
    try:
        proc = subprocess.run(
            ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-net", "--", "/bin/true"],
            capture_output=True,
            timeout=3.0,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def detect_sandbox_backend() -> str:
    """Require working Bubblewrap (bwrap) isolation; fail closed if unavailable."""
    if _probe_bwrap():
        return "bwrap"
    return "unavailable"


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    if not root.exists():
        return snap
    for p in root.rglob("*"):
        if p.is_file():
            try:
                st = p.stat()
                rel = str(p.relative_to(root))
                snap[rel] = (st.st_size, st.st_mtime_ns)
            except OSError:
                continue
    return snap


def _diff_snapshots(before: dict[str, tuple[int, int]], after: dict[str, tuple[int, int]]) -> dict[str, list[str]]:
    created = sorted(k for k in after if k not in before)
    deleted = sorted(k for k in before if k not in after)
    modified = sorted(k for k in after if k in before and after[k] != before[k])
    return {"created": created, "modified": modified, "deleted": deleted}


def run_script_in_sandbox(
    script: str,
    language: str = "bash",
    *,
    allow_network: bool = False,
    timeout_s: float = 15.0,
    backend: str | None = None,
) -> SandboxResult:
    """Execute a Tier B script recipe inside a throwaway sandbox and capture its filesystem diff."""
    lang = (language or "bash").strip().lower()
    if lang not in {"bash", "sh", "python", "python3"}:
        return SandboxResult(
            ok=False,
            exit_code=-1,
            stdout="",
            stderr=f"Unsupported script language: {lang}",
            timed_out=False,
            sandbox_backend="none",
            allow_network=allow_network,
        )

    chosen = backend or detect_sandbox_backend()
    tmp_root = Path(tempfile.mkdtemp(prefix="sios-recipe-sb-"))
    workdir = tmp_root / "work"
    home = tmp_root / "home"
    workdir.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)

    ext = ".py" if lang.startswith("python") else ".sh"
    script_path = tmp_root / f"recipe{ext}"
    script_path.write_text(script, encoding="utf-8")

    inner_cmd = [shutil.which("python3") or "python3", str(script_path)] if lang.startswith("python") else ["/bin/bash", str(script_path)]

    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(home),
        "TMPDIR": str(workdir),
        "LANG": "C.UTF-8",
        "SIOS_SANDBOX": "1",
    }
    if not allow_network:
        env.update(
            {
                "http_proxy": "http://127.0.0.1:0",
                "https_proxy": "http://127.0.0.1:0",
                "ALL_PROXY": "http://127.0.0.1:0",
                "SIOS_SANDBOX_NET": "0",
            }
        )

    bpf_tf = None
    pass_fds: tuple[int, ...] = ()
    seccomp_enabled = False
    if chosen != "bwrap" or not shutil.which("bwrap"):
        shutil.rmtree(tmp_root, ignore_errors=True)
        return SandboxResult(
            ok=False,
            exit_code=-1,
            stdout="",
            stderr="bwrap_unavailable_fail_closed: Refused to run untrusted script without Bubblewrap (bwrap) isolation.",
            timed_out=False,
            sandbox_backend="unavailable",
            allow_network=allow_network,
            duration_s=0.0,
        )
    if chosen == "bwrap":
        cmd = [
            "bwrap",
            "--clearenv",
            "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
            "--setenv", "HOME", str(home),
            "--setenv", "TMPDIR", str(workdir),
            "--setenv", "LANG", "C.UTF-8",
            "--setenv", "SIOS_SANDBOX", "1",
            "--ro-bind", "/usr", "/usr",
            "--ro-bind", "/lib", "/lib",
        ]
        if Path("/lib64").exists():
            cmd.extend(["--ro-bind", "/lib64", "/lib64"])
        if Path("/bin").exists():
            cmd.extend(["--ro-bind", "/bin", "/bin"])
        if Path("/etc").exists():
            cmd.extend(["--ro-bind", "/etc", "/etc"])
        # If Python lives outside /usr (e.g. /opt/sios/venvs or hostedtoolcache),
        # bind its read-only interpreter prefix so sys.executable resolves inside bwrap.
        extra_lib_dirs: list[str] = []
        for py_root in dict.fromkeys((Path(sys.base_prefix).resolve(), Path(sys.prefix).resolve())):
            s_root = str(py_root)
            if (
                py_root.is_dir()
                and s_root not in ("/", "/usr", "/bin", "/lib", "/lib64", "/etc")
                and not s_root.startswith("/usr/")
            ):
                cmd.extend(["--ro-bind", s_root, s_root])
                if (py_root / "lib").is_dir():
                    extra_lib_dirs.append(str(py_root / "lib"))
        if extra_lib_dirs:
            cmd.extend(["--setenv", "LD_LIBRARY_PATH", ":".join(extra_lib_dirs)])
        cmd.extend([
            "--dev", "/dev",
            "--proc", "/proc",
            "--tmpfs", "/tmp",
            "--bind", str(tmp_root), str(tmp_root),
            "--chdir", str(workdir),
            "--die-with-parent",
            "--new-session",
            "--unshare-pid",
            "--unshare-ipc",
            "--unshare-uts",
            "--cap-drop", "ALL",
        ])
        try:
            from sios.security.seccomp_bpf import open_seccomp_bpf_temp

            bpf_tf = open_seccomp_bpf_temp(wine_compat=False, fail_closed=True)
            if bpf_tf is not None:
                cmd.insert(1, "--seccomp")
                cmd.insert(2, str(bpf_tf.fileno()))
                pass_fds = (bpf_tf.fileno(),)
                seccomp_enabled = True
        except (ImportError, OSError, RuntimeError) as exc:
            shutil.rmtree(tmp_root, ignore_errors=True)
            return SandboxResult(
                ok=False,
                exit_code=-1,
                stdout="",
                stderr=f"seccomp_unavailable_fail_closed: Refused to run untrusted script without seccomp-BPF filter ({exc}).",
                timed_out=False,
                sandbox_backend="unavailable",
                allow_network=allow_network,
                duration_s=0.0,
                seccomp_enabled=False,
            )
        if not seccomp_enabled or bpf_tf is None:
            shutil.rmtree(tmp_root, ignore_errors=True)
            return SandboxResult(
                ok=False,
                exit_code=-1,
                stdout="",
                stderr="seccomp_unavailable_fail_closed: Refused to run untrusted script without seccomp-BPF filter.",
                timed_out=False,
                sandbox_backend="unavailable",
                allow_network=allow_network,
                duration_s=0.0,
                seccomp_enabled=False,
            )
        if not allow_network:
            cmd.append("--unshare-net")
        cmd.append("--")
        cmd.extend(inner_cmd)
    elif chosen == "firejail":
        cmd = ["firejail", "--quiet", "--private=" + str(home)]
        if not allow_network:
            cmd.append("--net=none")
        cmd.extend(inner_cmd)
    elif chosen == "unshare":
        cmd = ["unshare", "--user"]
        if not allow_network:
            cmd.append("--net")
        cmd.append("--")
        cmd.extend(inner_cmd)
    else:
        cmd = inner_cmd

    before = _snapshot_tree(workdir)
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(workdir),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            pass_fds=pass_fds,
        )
        duration = round(time.perf_counter() - t0, 3)
        after = _snapshot_tree(workdir)
        diff = _diff_snapshots(before, after)
        return SandboxResult(
            ok=proc.returncode == 0,
            exit_code=proc.returncode,
            stdout=proc.stdout[:4000],
            stderr=proc.stderr[:4000],
            timed_out=False,
            sandbox_backend=chosen,
            allow_network=allow_network,
            fs_diff=diff,
            duration_s=duration,
            seccomp_enabled=seccomp_enabled,
        )
    except subprocess.TimeoutExpired as exc:
        duration = round(time.perf_counter() - t0, 3)
        after = _snapshot_tree(workdir)
        return SandboxResult(
            ok=False,
            exit_code=-1,
            stdout=(exc.stdout or "")[:2000] if isinstance(exc.stdout, str) else "",
            stderr=f"Sandbox timed out after {timeout_s}s",
            timed_out=True,
            sandbox_backend=chosen,
            allow_network=allow_network,
            fs_diff=_diff_snapshots(before, after),
            duration_s=duration,
            seccomp_enabled=seccomp_enabled,
        )
    finally:
        if bpf_tf is not None:
            try:
                bpf_tf.close()
            except OSError:
                pass
        shutil.rmtree(tmp_root, ignore_errors=True)
