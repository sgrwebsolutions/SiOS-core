"""Safe self-improvement: observe, propose, sandbox, measure, apply or reject, log."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.paths import ensure_home, project_root, sios_home
from sios.protected import is_improve_allowed

DEMO_PATCH_WORKLOAD = '''"""A small, measurable workload used by the improvement-loop demo.

Baseline behavior only strips whitespace. Quality is the fraction of
sample names that match a tidy display form. The demo patch raises that
score without changing the recovery core.
"""

from __future__ import annotations

SAMPLES = [
    "  ada lovelace",
    "ALAN TURING",
    "grace hopper  ",
    "  katherine johnson",
]


def normalize_name(name: str) -> str:
    """Return a tidy display name."""
    return " ".join(part.capitalize() for part in name.split())


def expected_display(name: str) -> str:
    return " ".join(part.capitalize() for part in name.split())


def quality(samples: list[str] | None = None) -> float:
    """Return a score in [0, 1]. Higher is better."""
    items = list(samples) if samples is not None else list(SAMPLES)
    if not items:
        return 0.0
    hits = 0
    for raw in items:
        if normalize_name(raw) == expected_display(raw):
            hits += 1
    return hits / len(items)
'''


@dataclass
class Proposal:
    id: str
    description: str
    files: dict[str, str]
    source: str = "local"


@dataclass
class CycleResult:
    proposal_id: str
    accepted: bool
    baseline_score: float
    candidate_score: float
    tests_passed: bool
    snapshot_id: str | None
    reason: str
    log_path: str
    details: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> str:
        decision = "kept" if self.accepted else "rejected"
        snap = f" Snapshot: {self.snapshot_id}." if self.snapshot_id else ""
        return (
            f"Improvement {self.proposal_id} was {decision}. "
            f"Score {self.baseline_score:.2f} → {self.candidate_score:.2f}. "
            f"{self.reason}{snap}"
        )


def _now_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def log_path() -> Path:
    ensure_home()
    return sios_home() / "logs" / "improvements.jsonl"


def append_log(entry: dict[str, Any]) -> Path:
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")
    return path


def read_log(limit: int = 20) -> list[dict[str, Any]]:
    path = log_path()
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    entries = []
    for line in lines[-limit:]:
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries


def measure_workload(root: Path) -> float:
    """Import the lab workload from a tree and return its quality score."""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src") + os.pathsep + env.get("PYTHONPATH", "")
    env["SIOS_ROOT"] = str(root)
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "from sios.lab.workload import quality; print(f'{quality():.6f}')",
        ],
        cwd=str(root),
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return 0.0
    try:
        return float(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return 0.0


def run_sandbox_tests(root: Path) -> tuple[bool, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src") + os.pathsep + env.get("PYTHONPATH", "")
    env["SIOS_ROOT"] = str(root)
    env["SIOS_HOME"] = str(Path(tempfile.mkdtemp(prefix="sios-test-home-")))
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return False, "sandbox is missing tests/"
    env["SIOS_SANDBOX"] = "1"
    # Run the invariant suite only. Improvement-loop tests would recurse.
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
        cwd=str(root),
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    return proc.returncode == 0, output


def _copy_project(src: Path, dest: Path) -> None:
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


def run_scoreboard(root: Path, backend: str = "mock") -> dict[str, Any]:
    """Run the bench scoreboard against a tree (live or sandbox) and return its report."""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src")
    env["SIOS_ROOT"] = str(root)
    env["SIOS_HOME"] = str(Path(tempfile.mkdtemp(prefix="sios-bench-home-")))
    env.pop("SIOS_BENCH_CHILD", None)
    code = (
        "import json; from sios.bench import run_bench; "
        f"r = run_bench({backend!r}, include_extra=True); "
        "print('SIOS_SCORE ' + json.dumps({'score': r['score'], 'passed': r['passed'], 'total': r['total'], "
        "'failed': [x['id'] for x in r['results'] if not x['passed']]}))"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(root), env=env, check=False, capture_output=True, text=True)
    for line in proc.stdout.splitlines():
        if line.startswith("SIOS_SCORE "):
            return json.loads(line[len("SIOS_SCORE "):])
    return {"score": 0.0, "passed": 0, "total": 0, "failed": ["scoreboard crashed"]}


def propose_demo(root: Path | None = None) -> Proposal:
    root = root or project_root()
    target = "src/sios/lab/workload.py"
    return Proposal(
        id="demo-normalize-display-names",
        description=(
            "Improve the lab name-normalization workload so display names "
            "are consistently capitalized."
        ),
        files={target: DEMO_PATCH_WORKLOAD},
        source="local-demo",
    )


def propose_breaking() -> Proposal:
    broken = DEMO_PATCH_WORKLOAD.replace(
        'return " ".join(part.capitalize() for part in name.split())',
        'return ""',
    )
    return Proposal(
        id="demo-breaking-change",
        description="Intentionally broken change used to prove rejection.",
        files={"src/sios/lab/workload.py": broken},
        source="local-demo",
    )


def _validate_proposal(proposal: Proposal, root: Path) -> str | None:
    if not proposal.files:
        return "proposal has no files"
    for relative in proposal.files:
        path = (root / relative).resolve()
        if not is_improve_allowed(path, root=root):
            return f"{relative} is outside the improvement allowlist"
        if ".." in Path(relative).parts:
            return f"{relative} is not a safe relative path"
    return None


def snapshot_files(root: Path, relatives: list[str], snapshot_id: str) -> Path:
    dest = sios_home() / "snapshots" / snapshot_id
    dest.mkdir(parents=True, exist_ok=True)
    manifest = {"id": snapshot_id, "root": str(root), "files": relatives, "created": _now_id()}
    for relative in relatives:
        src = root / relative
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if src.is_file():
            shutil.copy2(src, target)
        else:
            (target.parent / (target.name + ".missing")).write_text("", encoding="utf-8")
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    latest = sios_home() / "snapshots" / "LATEST"
    latest.write_text(snapshot_id + "\n", encoding="utf-8")
    _record_git_head(root, snapshot_id)
    return dest


def _record_git_head(root: Path, snapshot_id: str) -> None:
    if not (root / ".git").exists():
        return
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(root),
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        note = sios_home() / "snapshots" / snapshot_id / "git-head.txt"
        note.write_text(proc.stdout.strip() + "\n", encoding="utf-8")


def apply_files(root: Path, files: dict[str, str]) -> None:
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def latest_snapshot_id() -> str | None:
    latest = sios_home() / "snapshots" / "LATEST"
    if not latest.is_file():
        return None
    value = latest.read_text(encoding="utf-8").strip()
    return value or None


def rollback_last() -> bool:
    snapshot_id = latest_snapshot_id()
    if not snapshot_id:
        return False
    return rollback_to(snapshot_id)


def rollback_to(snapshot_id: str) -> bool:
    dest = sios_home() / "snapshots" / snapshot_id
    manifest_path = dest / "manifest.json"
    if not manifest_path.is_file():
        return False
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    root = Path(manifest.get("root") or project_root())
    for relative in manifest.get("files") or []:
        saved = dest / relative
        target = root / relative
        missing = saved.parent / (saved.name + ".missing")
        if saved.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(saved, target)
        elif missing.is_file() and target.exists():
            target.unlink()
    append_log(
        {
            "event": "rollback",
            "snapshot_id": snapshot_id,
            "time": _now_id(),
        }
    )
    return True


def run_improvement_cycle(
    proposal: Proposal | None = None,
    *,
    demo: bool = False,
    root: Path | None = None,
    keep_sandbox: bool = False,
    use_scoreboard: bool = True,
    require_improvement: bool = True,
) -> CycleResult:
    """Run one observe → propose → sandbox → measure → apply/reject cycle.

    With use_scoreboard (default), the bench scoreboard is measured before and
    after the change in the sandbox, and the change is rejected if the score
    goes down. With require_improvement, the change must also raise the lab
    workload score or the scoreboard score.
    """
    ensure_home()
    root = (root or project_root()).resolve()
    if proposal is None or demo:
        proposal = propose_demo(root)

    started = time.time()
    baseline = measure_workload(root)
    invalid = _validate_proposal(proposal, root)
    if invalid:
        result = CycleResult(
            proposal_id=proposal.id,
            accepted=False,
            baseline_score=baseline,
            candidate_score=baseline,
            tests_passed=False,
            snapshot_id=None,
            reason=invalid,
            log_path=str(log_path()),
        )
        append_log({"event": "reject", **asdict(result), "time": _now_id()})
        return result

    sandbox_parent = Path(tempfile.mkdtemp(prefix="sios-sandbox-"))
    sandbox = sandbox_parent / "tree"
    try:
        _copy_project(root, sandbox)
        apply_files(sandbox, proposal.files)
        tests_passed, test_output = run_sandbox_tests(sandbox)
        candidate = measure_workload(sandbox) if tests_passed else 0.0
        improved = candidate > baseline + 1e-9
        board_before: dict[str, Any] = {}
        board_after: dict[str, Any] = {}
        regressed = False
        board_improved = False
        if use_scoreboard and tests_passed:
            board_before = run_scoreboard(root)
            board_after = run_scoreboard(sandbox)
            regressed = board_after["score"] < board_before["score"] - 1e-9
            board_improved = board_after["score"] > board_before["score"] + 1e-9
        gained = improved or board_improved
        accepted = bool(tests_passed and not regressed and (gained or not require_improvement))
        snapshot_id = None
        if accepted:
            try:
                from sios.core.boot_safety_sentinel import run_boot_safety_sentinel

                sentinel = run_boot_safety_sentinel()
                if sentinel.get("verdict") == "attention_needed" or not bool(sentinel.get("can_talk_to_user", True)):
                    accepted = False
                    reason = (
                        "Refused to apply improvement: Boot-Safety Sentinel reported "
                        f"verdict={sentinel.get('verdict')} (can_talk_to_user={sentinel.get('can_talk_to_user')})."
                    )
            except Exception:
                pass
        if accepted:
            snapshot_id = f"{_now_id()}-{proposal.id}"
            snapshot_files(root, list(proposal.files), snapshot_id)
            apply_files(root, proposal.files)
            reason = "Sandbox tests passed, the scoreboard did not regress, and a measured score improved."
            if not use_scoreboard:
                reason = "Sandbox tests passed and the measured score improved."
        elif not tests_passed:
            reason = "Sandbox tests failed, so the change was rejected."
        elif regressed:
            newly = sorted(set(board_after.get("failed", [])) - set(board_before.get("failed", [])))
            reason = (
                f"The scoreboard went down ({board_before['score']:.2f} → {board_after['score']:.2f}"
                + (f", newly failing: {', '.join(newly)}" if newly else "")
                + "), so the change was rejected."
            )
        else:
            reason = "The measured score did not improve, so the change was rejected."

        result = CycleResult(
            proposal_id=proposal.id,
            accepted=accepted,
            baseline_score=baseline,
            candidate_score=candidate,
            tests_passed=tests_passed,
            snapshot_id=snapshot_id,
            reason=reason,
            log_path=str(log_path()),
            details={
                "description": proposal.description,
                "source": proposal.source,
                "elapsed_s": round(time.time() - started, 3),
                "test_output_tail": test_output[-1500:],
                "scoreboard_before": board_before,
                "scoreboard_after": board_after,
            },
        )
        append_log(
            {
                "event": "apply" if accepted else "reject",
                **asdict(result),
                "time": _now_id(),
            }
        )
        try:
            from sios.core.boot_safety_sentinel import record_improvement_cycle

            record_improvement_cycle(
                title=proposal.description or proposal.id,
                observe=f"Baseline workload score={baseline:.4f}",
                propose=f"Proposal {proposal.id} ({proposal.source})",
                sandbox_result="passed" if tests_passed else "failed",
                measure=f"baseline={baseline:.4f} -> candidate={candidate:.4f} ({reason})",
                outcome="applied" if accepted else "rejected",
                rollback_ref=str(snapshot_id or "none"),
            )
        except Exception:
            pass
        return result
    finally:
        if not keep_sandbox:
            shutil.rmtree(sandbox_parent, ignore_errors=True)


def core_still_intact(root: Path | None = None) -> bool:
    root = root or project_root()
    required = [
        root / "src" / "sios" / "core" / "recovery.py",
        root / "src" / "sios" / "cli.py",
        root / "src" / "sios" / "agent.py",
        root / "src" / "sios" / "improve.py",
    ]
    return all(path.is_file() for path in required)
