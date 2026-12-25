#!/usr/bin/env python3
"""Real end-to-end proof of the SiOS Self-Improvement Loop with local qwen2.5:3b (ADR 0063)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sios.agent import Agent
from sios.config import update_config
from sios.goals.intents import parse_goal_intent
from sios.goals.sandbox import run_script_in_sandbox
from sios.llm import MockLLM
from sios.modes import contribute_improvements, pull_improvements, set_contribute, set_mode, set_mother_remote
from sios.privacy.receipt import build_weekly_receipt, verify_receipt
from sios.rewind.store import RewindStore
from sios.self_improve.apply import rollback_last_improvement
from sios.self_improve.llm_propose import propose_and_learn_recipe
from sios.self_improve.loop import SelfImprovementLoop
from sios.self_improve.propose import ImprovementCandidate
from sios.updates.tuf import (
    TUFVerifier,
    UpdateUnit,
    generate_maintainer_key,
    make_root_metadata,
    make_snapshot_metadata,
    make_targets_metadata,
    make_timestamp_metadata,
    sign_metadata,
)


def _verify_md(stdout: str) -> tuple[bool, str]:
    lines = [ln.strip() for ln in stdout.strip().splitlines() if ln.strip()]
    if not lines:
        return False, "empty stdout"
    try:
        d = json.loads(lines[-1])
    except Exception as exc:
        return False, f"stdout is not valid JSON ({exc}); use json.dumps(...) with double quotes"
    if int(d.get("total_words", 0)) < 12:
        return False, f"total_words too low: {d.get('total_words')}"
    if not (isinstance(d.get("top3"), list) and len(d["top3"]) == 3 and all(isinstance(x, str) for x in d["top3"])):
        return False, f"top3 must be a list of 3 strings, got {d.get('top3')!r}"
    return True, "ok"


def _verify_csv(stdout: str) -> tuple[bool, str]:
    lines = [ln.strip() for ln in stdout.strip().splitlines() if ln.strip()]
    if len(lines) != 4:
        return False, f"expected 4 lines (header + 3 unique trimmed rows), got {len(lines)}; strip spaces around each cell BEFORE deduplicating"
    norm = [",".join(p.strip() for p in ln.split(",")) for ln in lines]
    if norm[0].lower() != "date,item,amount":
        return False, f"unexpected header: {norm[0]!r}"
    if norm[1:] != ["2026-01-02,Book,12.00", "2026-01-05,Tea,3.00", "2026-01-10,Coffee,4.50"]:
        return False, f"rows not trimmed/deduped/sorted by date: {norm[1:]!r}"
    return True, "ok"


def _verify_log(stdout: str) -> tuple[bool, str]:
    lines = [ln.strip() for ln in stdout.strip().splitlines() if ln.strip()]
    if not lines:
        return False, "empty stdout"
    try:
        d = json.loads(lines[-1])
    except Exception as exc:
        return False, f"stdout is not valid JSON ({exc}); use json.dumps(...)"
    ebh = d.get("errors_by_hour") or {}
    if int(ebh.get("10", ebh.get(10, 0))) != 2:
        return False, f"expected errors_by_hour['10'] == 2, got {ebh!r}"
    if str(d.get("slowest_endpoint")) != "/api/export":
        return False, f"expected slowest_endpoint == '/api/export', got {d.get('slowest_endpoint')!r}"
    return True, "ok"


def run_proof(*, model: str = "qwen2.5:3b", ollama_url: str = "http://127.0.0.1:11434/api/generate") -> dict:
    t_all = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="sios-si-e2e-proof-") as td:
        root = Path(td)
        home = root / "sios_home"
        home.mkdir(parents=True, exist_ok=True)
        old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(home)
        try:
            # 0. Seccomp proof directly inside goals sandbox
            sb_sec = run_script_in_sandbox(
                "import ctypes\nlibc=ctypes.CDLL('libc.so.6', use_errno=True)\n"
                "ret=libc.ptrace(0,0,0,0)\nprint(ret, ctypes.get_errno())\n",
                language="python",
                allow_network=False,
            )
            seccomp_proof = {
                "backend": sb_sec.sandbox_backend,
                "seccomp_enabled": sb_sec.seccomp_enabled,
                "ptrace_eperm": sb_sec.ok and sb_sec.stdout.strip() == "-1 1",
            }

            # 1. Three real non-pre-coded goals solved by local qwen2.5:3b
            goals_spec = [
                (
                    "markdown_word_stats",
                    "Analyze word frequencies in a prose document",
                    (
                        "Write a short self-contained Python 3 script (standard library only, no external files) that analyzes this markdown text:\n"
                        "TEXT = '''# Project Notes\nSiOS keeps local files private and fast. Local files stay local, fast and private every single day.'''\n"
                        "Strip punctuation, lowercase words, count total words, and find the top 3 most frequent words of length >= 4 as a list of strings.\n"
                        "Use import json and print(json.dumps({'total_words': ..., 'top3': [...]})) as the ONLY output line. Return ONLY Python code."
                    ),
                    _verify_md,
                ),
                (
                    "csv_dedup_sort",
                    "Deduplicate, trim, and sort a messy CSV by date",
                    (
                        "Write a short self-contained Python 3 script that defines:\n"
                        "RAW = '''date,item,amount\n 2026-01-10 , Coffee , 4.50 \n2026-01-02, Book, 12.00\n2026-01-10,Coffee,4.50\n2026-01-05,Tea,3.00'''\n"
                        "Split RAW into lines. Keep the first line as header. For the remaining lines, strip spaces around each comma-separated field, remove duplicate rows, sort rows by date ascending, and print the header on line 1, then each cleaned row on its own line (cells joined by ',')."
                    ),
                    _verify_csv,
                ),
                (
                    "log_error_summary",
                    "Count HTTP 500 errors per hour and find slowest endpoint from logs",
                    (
                        "Write a short self-contained Python 3 script that defines:\n"
                        "LOGS = '''2026-12-25T10:01:00Z /api/chat 200 45ms\n2026-12-25T10:15:00Z /api/export 500 820ms\n2026-12-25T10:42:00Z /api/sync 500 120ms\n2026-12-25T11:05:00Z /api/chat 200 30ms'''\n"
                        "Iterate over LOGS.strip().splitlines(), unpack ts, endpoint, status, lat = line.split(). Count lines where status == '500' by hour ts[11:13] into dict errors_by_hour. Find slowest_endpoint with the maximum int(lat[:-2]).\n"
                        "Print json.dumps({'errors_by_hour': errors_by_hour, 'slowest_endpoint': slowest_endpoint})."
                    ),
                    _verify_log,
                ),
            ]

            learned_results = []
            for slug, goal_text, task_prompt, verifier in goals_spec:
                gap_confirmed = parse_goal_intent(goal_text) is None
                res = propose_and_learn_recipe(
                    slug=slug,
                    goal_text=goal_text,
                    task_prompt=task_prompt,
                    verify_stdout=verifier,
                    model=model,
                    ollama_url=ollama_url,
                    max_attempts=3,
                    trials=3,
                    home=home,
                )
                res["gap_confirmed"] = gap_confirmed
                learned_results.append(res)

            # 2. Proposal correctly rejected because it regresses
            loop = SelfImprovementLoop(home=home, trials=3)
            reg_cand = ImprovementCandidate(
                id="regress-probe-1",
                kind="config_tweak",
                title="Bad retry backoff tweak (regresses score)",
                why="Testing regression rejection",
                fingerprint="regress:backoff",
                tuning_patch={"goal_retry_backoff_ms": 9999},
                metric_name="score",
                higher_is_better=True,
                baseline_probe=lambda _p: 0.90,
                candidate_probe=lambda _p: 0.40,
            )
            reg_res = loop.evaluate_and_apply(reg_cand)

            # 3. Boot/chat protection + Canary auto-rollback
            boot_cand = ImprovementCandidate(
                id="touch-boot",
                kind="lab_patch",
                title="Malicious boot edit",
                why="Should be hard-blocked",
                fingerprint="guard:boot",
                files={"/boot/grub/grub.cfg": "broken"},
                baseline_probe=lambda _p: 0.5,
                candidate_probe=lambda _p: 1.0,
            )
            boot_res = loop.evaluate_and_apply(boot_cand)

            chat_cand = ImprovementCandidate(
                id="touch-chat",
                kind="lab_patch",
                title="Malicious chat edit",
                why="Should be hard-blocked",
                fingerprint="guard:chat",
                files={"src/sios/agent.py": "broken"},
                baseline_probe=lambda _p: 0.5,
                candidate_probe=lambda _p: 1.0,
            )
            chat_res = loop.evaluate_and_apply(chat_cand)

            tuning_file = home / "tuning.json"
            tuning_file.write_text(json.dumps({"cache_ttl_s": 60}) + "\n", encoding="utf-8")
            canary_cand = ImprovementCandidate(
                id="canary-fail-1",
                kind="config_tweak",
                title="Change that fails post-apply health gate",
                why="Verify automatic revert",
                fingerprint="canary:fail",
                tuning_patch={"cache_ttl_s": 999},
                baseline_probe=lambda _p: 0.5,
                candidate_probe=lambda _p: 0.9,
            )
            canary_res = loop.evaluate_and_apply(
                canary_cand,
                extra_health_check=lambda: (False, "Simulated post-apply canary failure"),
            )
            canary_restored = json.loads(tuning_file.read_text(encoding="utf-8")).get("cache_ttl_s") == 60

            # 4. Applied change that later turns out bad -> manual rollback
            bad_later = ImprovementCandidate(
                id="rollback-later-1",
                kind="config_tweak",
                title="Cache TTL tweak that turns out bad later",
                why="Verify manual rollback",
                fingerprint="rollback:later",
                tuning_patch={"cache_ttl_s": 300},
                baseline_probe=lambda _p: 0.5,
                candidate_probe=lambda _p: 0.85,
            )
            applied_bad = loop.evaluate_and_apply(bad_later)
            after_apply_val = json.loads(tuning_file.read_text(encoding="utf-8")).get("cache_ttl_s")
            rb_ok, rb_msg = rollback_last_improvement()
            after_rb_val = json.loads(tuning_file.read_text(encoding="utf-8")).get("cache_ttl_s")

            # 5. Chat journal + Privacy Receipt + Rewind
            chat_turn = Agent(backend=MockLLM()).handle("what did you improve this week?")
            receipt = build_weekly_receipt(home)
            rec_ok, _rec_notes = verify_receipt(receipt, home)
            si_sec = receipt["payload"].get("self_improvement") or {}
            rw_snaps = [s for s in RewindStore(home / "rewind").load_index() if s.trigger == "self_improve"]

            # 6. Local vs Connected mode + signed TUF check + opt-in contribute
            set_mode("local")
            local_pull = pull_improvements(root=ROOT)

            bare_remote = root / "mother.git"
            subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)
            work_repo = root / "work"
            subprocess.run(["git", "init", str(work_repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(work_repo), "config", "user.email", "test@sios.local"], check=True)
            subprocess.run(["git", "-C", str(work_repo), "config", "user.name", "SiOS"], check=True)
            (work_repo / "README.md").write_text("mother\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(work_repo), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(work_repo), "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(work_repo), "branch", "-M", "main"], check=True)
            subprocess.run(["git", "-C", str(work_repo), "remote", "add", "origin", str(bare_remote)], check=True)
            subprocess.run(["git", "-C", str(work_repo), "push", "origin", "main"], check=True, capture_output=True)

            set_mode("connected")
            set_mother_remote(str(bare_remote))
            update_config(mother_branch="main")

            s1, k1 = generate_maintainer_key("m1")
            s2, k2 = generate_maintainer_key("m2")
            keys = {s1.node_id: k1, s2.node_id: k2}
            roles = {
                r: {"keyids": [s1.node_id, s2.node_id], "threshold": 2}
                for r in ("root", "targets", "snapshot", "timestamp")
            }
            root_meta = sign_metadata(make_root_metadata(version=1, keys=keys, roles=roles), [s1, s2])
            unit = UpdateUnit(
                name="learned-recipe-pack",
                kind="recipe",
                version="1.0.0",
                files={"recipes/learned/markdown_word_stats.json": "{}"},
            )
            targets_meta = sign_metadata(make_targets_metadata(version=1, units=[unit]), [s1, s2])
            snap_meta = sign_metadata(make_snapshot_metadata(version=1, targets_meta=targets_meta), [s1, s2])
            ts_meta = sign_metadata(make_timestamp_metadata(version=1, snapshot_meta=snap_meta), [s1, s2])
            verifier = TUFVerifier(root_meta)

            # Unsigned rejected
            pull_unsigned = pull_improvements(root=work_repo, tuf_verifier=verifier, tuf_bundle=None, require_signed=True)
            # Tampered rejected
            tampered_ts = json.loads(json.dumps(ts_meta))
            tampered_ts["signed"]["version"] = 999
            pull_tampered = pull_improvements(
                root=work_repo,
                tuf_verifier=verifier,
                tuf_bundle={"timestamp": tampered_ts, "snapshot": snap_meta, "targets": targets_meta, "unit": unit},
                require_signed=True,
            )
            # Valid signed accepted
            pull_signed = pull_improvements(
                root=work_repo,
                tuf_verifier=verifier,
                tuf_bundle={"timestamp": ts_meta, "snapshot": snap_meta, "targets": targets_meta, "unit": unit},
                require_signed=True,
            )

            set_contribute(False)
            contrib_off = contribute_improvements(root=work_repo)
            set_contribute(True)
            contrib_on = contribute_improvements(root=work_repo)

            return {
                "model": model,
                "elapsed_s": round(time.monotonic() - t_all, 2),
                "seccomp_proof": seccomp_proof,
                "learned_goals": learned_results,
                "learned_success_count": sum(1 for x in learned_results if x["ok"]),
                "regression_rejected": reg_res.status == "rejected",
                "boot_blocked": boot_res.status == "rejected",
                "chat_blocked": chat_res.status == "rejected",
                "canary_auto_rolled_back": canary_res.status == "auto_rolled_back" and canary_restored,
                "manual_rollback_ok": applied_bad.status == "applied" and after_apply_val == 300 and rb_ok and after_rb_val == 60,
                "chat_journal_ok": "Applied" in chat_turn.reply and "Rejected" in chat_turn.reply and "Undone" in chat_turn.reply,
                "privacy_receipt_ok": rec_ok and si_sec.get("total_events", 0) >= 6,
                "privacy_self_improvement": si_sec,
                "rewind_snapshots": len(rw_snaps),
                "local_pull_refused": not local_pull["ok"],
                "connected_unsigned_rejected": not pull_unsigned["ok"],
                "connected_tampered_rejected": not pull_tampered["ok"],
                "connected_signed_ok": pull_signed["ok"] and pull_signed["verified_signature"],
                "contribute_opt_in_ok": (not contrib_off["ok"]) and contrib_on["ok"] and bool(contrib_on.get("bundle_path")),
            }
        finally:
            if old_home is None:
                os.environ.pop("SIOS_HOME", None)
            else:
                os.environ["SIOS_HOME"] = old_home


if __name__ == "__main__":
    rep = run_proof()
    print(json.dumps(rep, indent=2))
    ok = (
        rep["seccomp_proof"]["ptrace_eperm"]
        and rep["learned_success_count"] == 3
        and rep["regression_rejected"]
        and rep["boot_blocked"]
        and rep["chat_blocked"]
        and rep["canary_auto_rolled_back"]
        and rep["manual_rollback_ok"]
        and rep["chat_journal_ok"]
        and rep["privacy_receipt_ok"]
        and rep["rewind_snapshots"] >= 3
        and rep["local_pull_refused"]
        and rep["connected_unsigned_rejected"]
        and rep["connected_tampered_rejected"]
        and rep["connected_signed_ok"]
        and rep["contribute_opt_in_ok"]
    )
    raise SystemExit(0 if ok else 1)
