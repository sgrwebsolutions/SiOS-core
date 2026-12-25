"""Test-in-isolation stage: protected-core guard + bwrap / temp worktree / runtime sandbox."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios.ants.verify_incoming import verify_incoming_packet
from sios.goals.sandbox import check_script_safety, run_script_in_sandbox
from sios.paths import project_root, sios_home
from sios.self_improve.guard import check_all_targets, check_tuning_keys
from sios.self_improve.propose import ImprovementCandidate


@dataclass
class IsolationResult:
    passed: bool
    backend: str  # bwrap | worktree | runtime-sandbox | ants-verifier | guard-blocked
    reason: str
    output: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _copy_project_tree(src: Path, dest: Path) -> None:
    ignore = shutil.ignore_patterns(
        ".git",
        ".sios",
        ".sios-demo",
        ".sios-state",
        "__pycache__",
        "*.pyc",
        ".venv",
        "venv",
        "dist",
        "build",
        "*.egg-info",
    )
    shutil.copytree(src, dest, ignore=ignore, dirs_exist_ok=False)


def _run_invariant_tests(sandbox_root: Path) -> tuple[bool, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(sandbox_root / "src") + os.pathsep + env.get("PYTHONPATH", "")
    env["SIOS_ROOT"] = str(sandbox_root)
    tmp_test_home = Path(tempfile.mkdtemp(prefix="sios-si-test-home-"))
    env["SIOS_HOME"] = str(tmp_test_home)
    env["SIOS_SANDBOX"] = "1"
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "unittest",
                "tests.test_lab",
                "tests.test_hardware",
                "tests.test_protected",
                "tests.test_recovery",
                "-q",
            ],
            cwd=str(sandbox_root),
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=90,
        )
        out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return proc.returncode == 0, out
    finally:
        shutil.rmtree(tmp_test_home, ignore_errors=True)


def test_candidate_in_isolation(
    candidate: ImprovementCandidate,
    *,
    root: Path | None = None,
    home: Path | None = None,
) -> IsolationResult:
    """Validate and test candidate without touching the live tree or runtime state."""
    root_p = (root or project_root()).resolve()
    home_p = (home or sios_home()).resolve()

    if candidate.files:
        ok_targets, why_targets = check_all_targets(candidate.files.keys(), root=root_p, home=home_p)
        if not ok_targets:
            return IsolationResult(
                passed=False,
                backend="guard-blocked",
                reason=f"Blocked by protected-core guard: {why_targets}",
            )

    if candidate.tuning_patch:
        ok_keys, why_keys = check_tuning_keys(candidate.tuning_patch)
        if not ok_keys:
            return IsolationResult(
                passed=False,
                backend="guard-blocked",
                reason=f"Blocked by tuning allowlist: {why_keys}",
            )

    if candidate.kind == "ants_fix":
        if not candidate.ants_packet:
            return IsolationResult(False, "ants-verifier", "ants_fix candidate missing ants_packet")
        ver = verify_incoming_packet(
            candidate.ants_packet,
            peer_key=candidate.ants_peer_key or "unknown",
            run_goal_sandbox=True,
        )
        if not ver.accepted:
            return IsolationResult(False, "ants-verifier", f"Ants packet rejected: {ver.reason}")
        if not candidate.files:
            return IsolationResult(True, "ants-verifier", "Ants packet verified & re-sandboxed")

    if candidate.script_recipe is not None:
        script = str(candidate.script_recipe.get("script") or "")
        interp = str(candidate.script_recipe.get("interpreter") or "python3")
        lang = "python" if "python" in interp else "bash"
        allow_net = bool(candidate.script_recipe.get("allow_network", False))
        safety = check_script_safety(script, allow_network=allow_net)
        if safety.blocked:
            return IsolationResult(
                passed=False,
                backend="bwrap",
                reason=f"Tier A static safety checker blocked script: {', '.join(getattr(f, 'reason', str(f)) for f in safety.findings)}",
                details=safety.to_dict(),
            )
        sb = run_script_in_sandbox(script, language=lang, allow_network=allow_net, timeout_s=20)
        if not sb.ok:
            return IsolationResult(
                passed=False,
                backend=sb.sandbox_backend,
                reason=f"Sandbox execution failed (exit {sb.exit_code}): {(sb.stderr or sb.stdout)[:240]}",
                output=(sb.stdout + "\n" + sb.stderr).strip()[:1000],
                details=sb.to_dict(),
            )
        return IsolationResult(
            passed=True,
            backend=sb.sandbox_backend,
            reason=f"Tier A safety + {sb.sandbox_backend} sandbox passed.",
            output=sb.stdout[:500],
            details=sb.to_dict(),
        )

    project_files = {}
    runtime_files = {}
    for target, content in candidate.files.items():
        p = Path(target).expanduser()
        if p.is_absolute():
            runtime_files[target] = content
        else:
            project_files[target] = content

    if project_files:
        tmp_dir = Path(tempfile.mkdtemp(prefix="sios-si-worktree-"))
        try:
            sb_root = tmp_dir / "tree"
            _copy_project_tree(root_p, sb_root)
            for rel, content in project_files.items():
                dest = (sb_root / rel).resolve()
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")
            ok_tests, out = _run_invariant_tests(sb_root)
            if not ok_tests:
                return IsolationResult(
                    passed=False,
                    backend="worktree",
                    reason="Sandbox invariant unit tests failed.",
                    output=out[-1000:],
                )
            return IsolationResult(
                passed=True,
                backend="worktree",
                reason="Isolated worktree invariant tests passed.",
                output=out[-400:],
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    tmp_home = Path(tempfile.mkdtemp(prefix="sios-si-runtime-"))
    try:
        if candidate.tuning_patch:
            cur_tuning = {}
            live_tuning = home_p / "tuning.json"
            if live_tuning.is_file():
                try:
                    cur_tuning = json.loads(live_tuning.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    cur_tuning = {}
            cur_tuning.update(candidate.tuning_patch)
            (tmp_home / "tuning.json").write_text(json.dumps(cur_tuning, indent=2), encoding="utf-8")
            parsed = json.loads((tmp_home / "tuning.json").read_text(encoding="utf-8"))
            if not isinstance(parsed, dict):
                return IsolationResult(False, "runtime-sandbox", "tuning.json serialization check failed")

        for abs_target, content in runtime_files.items():
            if abs_target.endswith(".json"):
                json.loads(content)
            rel = Path(abs_target).resolve().relative_to(home_p)
            dest = tmp_home / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")

        return IsolationResult(
            passed=True,
            backend="runtime-sandbox",
            reason="Isolated runtime sandbox validation passed.",
        )
    except Exception as exc:
        return IsolationResult(False, "runtime-sandbox", f"Runtime sandbox error: {exc}")
    finally:
        shutil.rmtree(tmp_home, ignore_errors=True)
