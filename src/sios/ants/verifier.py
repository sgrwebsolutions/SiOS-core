"""Re-test a received improvement in a sandbox against the LOCAL scoreboard.

The received content is written only into a throwaway copy of the tree.
Before that it must pass: signature, Hive scope (lab/ and skills/ only),
privacy check and the untrusted-text scan. Then the existing improvement
loop runs on the copy: invariant tests, workload measurement and the
scoreboard gate. The packet passes only if the score strictly beats the
current version on this machine and the scoreboard does not go down.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from sios.ants.packet import check_improvement_body, check_signature
from sios.ants.scrub import injection_findings, privacy_findings
from sios.paths import project_root


def static_checks(packet: dict[str, Any]) -> tuple[bool, str]:
    """Checks that never execute anything from the packet."""
    ok, why = check_signature(packet)
    if not ok:
        return False, why
    if packet.get("type") == "recipe":
        from sios.opener.hiverecipes import check_recipe_packet

        return check_recipe_packet(packet)
    if packet.get("type") != "improvement":
        return False, "not an improvement packet"
    body = packet["body"]
    ok, why = check_improvement_body(body)
    if not ok:
        return False, why
    injections = injection_findings(body)
    if injections:
        return False, "looks like instructions hidden in data (untrusted text): " + "; ".join(injections)
    from sios.ants.node import _file_privacy_findings

    private = privacy_findings({"title": body.get("title", ""), "summary": body.get("summary", ""), "failures": body.get("failures", [])})
    private = sorted(set(private) | set(_file_privacy_findings(body.get("files") or {})))
    if private:
        return False, "contains personal data: " + ", ".join(private)
    return True, ""


def sandbox_retest(packet: dict[str, Any], root: Path | None = None) -> dict[str, Any]:
    """Return a verdict dict: verdict pass/fail plus local measurements."""
    root = (root or project_root()).resolve()
    ok, why = static_checks(packet)
    if not ok:
        return {"verdict": "fail", "reason": why, "stage": "static", "executed": False}

    body = packet["body"]
    if packet.get("type") == "recipe":
        from sios.opener.hiverecipes import verify_recipe

        return verify_recipe(packet)
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return {
            "verdict": "fail",
            "reason": "bwrap_unavailable_fail_closed",
            "stage": "sandbox",
            "executed": False,
        }
    parent = Path(tempfile.mkdtemp(prefix="sios-hive-verify-"))
    copy = parent / "tree"
    try:
        shutil.copytree(
            root,
            copy,
            ignore=shutil.ignore_patterns(".git", ".sios", ".sios-demo", ".sios-state", "__pycache__", "*.pyc", ".venv", "*.egg-info"),
        )
        prop_payload = {
            "id": "hive-" + str(body.get("title", "improvement"))[:40].replace(" ", "-"),
            "description": str(body.get("title", "")),
            "files": dict(body["files"]),
            "source": "hive",
        }
        (parent / "proposal.json").write_text(json.dumps(prop_payload), encoding="utf-8")
        runner = (
            "import json, pathlib, sys\n"
            "sys.path.insert(0, '/work/tree/src')\n"
            "from sios.improve import Proposal, run_improvement_cycle\n"
            "p = json.loads(pathlib.Path('/work/proposal.json').read_text(encoding='utf-8'))\n"
            "prop = Proposal(id=p['id'], description=p['description'], files=p['files'], source=p['source'])\n"
            "res = run_improvement_cycle(prop, root=pathlib.Path('/work/tree'), use_scoreboard=True, require_improvement=True)\n"
            "before = res.details.get('scoreboard_before') or {}\n"
            "after = res.details.get('scoreboard_after') or {}\n"
            "out = {'accepted': res.accepted, 'tests_passed': res.tests_passed, 'reason': res.reason, 'baseline_score': res.baseline_score, 'candidate_score': res.candidate_score, 'before': before.get('score'), 'after': after.get('score')}\n"
            "pathlib.Path('/work/result.json').write_text(json.dumps(out), encoding='utf-8')\n"
        )
        (parent / "run_verify.py").write_text(runner, encoding="utf-8")
        cmd = [
            bwrap,
            "--die-with-parent", "--new-session",
            "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-net",
            "--cap-drop", "ALL", "--clearenv",
            "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
            "--setenv", "HOME", "/tmp",
            "--setenv", "SIOS_HOME", "/tmp/sios-home",
            "--setenv", "SIOS_LLM", "mock",
            "--ro-bind", "/usr", "/usr",
            "--ro-bind", "/lib", "/lib",
        ]
        if Path("/lib64").exists():
            cmd.extend(["--ro-bind", "/lib64", "/lib64"])
        if Path("/bin").exists():
            cmd.extend(["--ro-bind", "/bin", "/bin"])
        if Path("/etc").exists():
            cmd.extend(["--ro-bind", "/etc", "/etc"])
        cmd.extend([
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--bind", str(parent), "/work",
            "--chdir", "/work/tree",
            "--", "python3", "/work/run_verify.py",
        ])
        from sios.security.seccomp_bpf import open_seccomp_bpf_temp
        bpf_tf = open_seccomp_bpf_temp(wine_compat=False)
        if bpf_tf is None:
            return {
                "verdict": "fail",
                "reason": "seccomp_unavailable_fail_closed: Refused to verify untrusted patch without seccomp-BPF filter.",
                "stage": "sandbox",
                "executed": False,
            }
        cmd.insert(1, "--seccomp")
        cmd.insert(2, str(bpf_tf.fileno()))
        pass_fds: tuple[int, ...] = (bpf_tf.fileno(),)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False, pass_fds=pass_fds)
        finally:
            if bpf_tf is not None:
                bpf_tf.close()
        res_file = parent / "result.json"
        if proc.returncode != 0 or not res_file.is_file():
            return {
                "verdict": "fail",
                "reason": "bwrap_unavailable_fail_closed: " + (proc.stderr or proc.stdout or "sandbox_error")[-240:],
                "stage": "sandbox",
                "executed": False,
            }
        data = json.loads(res_file.read_text(encoding="utf-8"))
        before_s = data.get("before")
        after_s = data.get("after")
        regressed = (before_s is not None) and (after_s is not None) and float(after_s) < float(before_s) - 1e-9
        if data.get("accepted"):
            verdict = "pass"
        elif data.get("tests_passed") and not regressed and float(data.get("candidate_score", 0.0)) >= float(data.get("baseline_score", 0.0)) - 1e-9:
            verdict = "neutral"
        else:
            verdict = "fail"
        return {
            "verdict": verdict,
            "reason": str(data.get("reason", "")),
            "stage": "sandbox",
            "executed": True,
            "backend": "bwrap",
            "workload_before": round(float(data.get("baseline_score", 0.0)), 4),
            "workload_after": round(float(data.get("candidate_score", 0.0)), 4),
            "scoreboard_before": before_s,
            "scoreboard_after": after_s,
        }
    finally:
        shutil.rmtree(parent, ignore_errors=True)
