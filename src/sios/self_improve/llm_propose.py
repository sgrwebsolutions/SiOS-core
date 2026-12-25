"""Local-LLM proposal & adaptation helper for the Self-Improvement Loop (ADR 0063).

Kept in its own module and imported lazily so `sios.cli` startup stays within its 80ms budget.
"""

from __future__ import annotations

import json
import re
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

from sios.goals.sandbox import run_script_in_sandbox
from sios.self_improve.loop import SelfImprovementLoop
from sios.self_improve.propose import ImprovementCandidate
from sios.config import sios_home
from sios.self_improve.observe import TelemetryStore


def extract_python_code(text: str) -> str:
    """Extract a Python script from a fenced markdown block or raw model output."""
    m = re.search(r"```(?:python|py)?\s*\n(.*?)```", text, re.S | re.I)
    if m:
        return m.group(1).strip() + "\n"
    return text.strip() + "\n"


def call_local_ollama(
    prompt: str,
    *,
    model: str = "qwen2.5:3b",
    url: str = "http://127.0.0.1:11434/api/generate",
    timeout_s: int = 120,
    temperature: float = 0.1,
) -> tuple[str, float]:
    """Call local Ollama /api/generate synchronously and return (response_text, elapsed_s)."""
    t0 = time.monotonic()
    body = json.dumps(
        {
            "model": model,
            "system": "You are a precise Python 3 programmer. Reply with ONLY one fenced ```python code block and nothing else. Write clean, bug-free standard-library Python 3.",
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": temperature, "num_predict": 512},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return str(data.get("response", "")), round(time.monotonic() - t0, 3)


def propose_and_learn_recipe(
    *,
    slug: str,
    goal_text: str,
    task_prompt: str,
    verify_stdout: Callable[[str], bool | tuple[bool, str]],
    llm_call: Callable[[str], tuple[str, float]] | None = None,
    model: str = "qwen2.5:3b",
    ollama_url: str = "http://127.0.0.1:11434/api/generate",
    max_attempts: int = 3,
    trials: int = 3,
    home: Path | None = None,
) -> dict[str, Any]:
    """Full observe -> propose -> sandbox-test (seccomp) -> measure -> apply loop for a new goal."""
    t_start = time.monotonic()
    store = TelemetryStore(home / "improve" / "telemetry.jsonl" if home else None)
    store.record("goal_failure", slug, ok=False, error_code="no_matching_recipe")

    def _default_call(p: str, temp: float) -> tuple[str, float]:
        return call_local_ollama(p, model=model, url=ollama_url, temperature=temp)
    loop = SelfImprovementLoop(home=home, trials=trials)

    attempts_log: list[dict[str, Any]] = []
    last_code = ""
    last_stdout = ""
    last_stderr = ""
    last_reason = ""
    final_res = None
    last_seccomp = False

    for attempt in range(1, max_attempts + 1):
        prompt = task_prompt
        if attempt > 1:
            prompt = (
                f"{task_prompt}\n\n"
                f"Your previous attempt failed:\n"
                f"Diagnostic: {last_reason}\n"
                f"Actual stdout: {last_stdout[-300:]!r}\n"
                f"Actual stderr: {last_stderr[-400:]!r}\n"
                "Write a fresh, complete, self-contained Python 3 script that fixes this exact issue. "
                "Define all constants inside the script. Use json.dumps() when JSON output is requested. Return ONLY Python code."
            )
        temp = 0.05 if attempt == 1 else (0.25 if attempt == 2 else 0.45)
        raw, llm_s = llm_call(prompt) if llm_call is not None else _default_call(prompt, temp)
        code = extract_python_code(raw)
        last_code = code

        recipe_doc = {
            "slug": slug,
            "goal": goal_text,
            "language": "python",
            "model": model,
            "code": code,
        }
        target_path = str((home or sios_home()) / "recipes" / "learned" / f"{slug}.json")
        meta: dict[str, Any] = {"seccomp_enabled": False, "backend": "", "stdout": "", "stderr": "", "verify_note": ""}

        def _candidate_probe(_sandbox_dir: Path, _code: str = code, _meta: dict[str, Any] = meta) -> float:
            sb = run_script_in_sandbox(_code, language="python", allow_network=False, timeout_s=15)
            _meta["seccomp_enabled"] = sb.seccomp_enabled
            _meta["backend"] = sb.sandbox_backend
            _meta["stdout"] = sb.stdout
            _meta["stderr"] = sb.stderr
            if not sb.ok:
                _meta["verify_note"] = f"sandbox exit {sb.exit_code}"
                return 0.0
            vr = verify_stdout(sb.stdout)
            if isinstance(vr, tuple):
                ok_v, note_v = bool(vr[0]), str(vr[1])
            else:
                ok_v, note_v = bool(vr), ""
            _meta["verify_note"] = note_v
            return 1.0 if ok_v else 0.0

        cand = ImprovementCandidate(
            id=f"learn-{slug}-a{attempt}",
            kind="recipe_add",
            title=f"Learn recipe '{slug}' for: {goal_text}",
            why=f"Goal engine had no built-in recipe for '{goal_text}' (local model {model}).",
            fingerprint=f"recipe_add:{slug}:a{attempt}",
            files={target_path: json.dumps(recipe_doc, indent=2) + "\n"},
            metric_name="task_pass_rate",
            higher_is_better=True,
            baseline_probe=lambda _p: 0.0,
            candidate_probe=_candidate_probe,
        )
        res = loop.evaluate_and_apply(cand)
        final_res = res
        last_seccomp = bool(meta["seccomp_enabled"])
        last_stdout = str(meta["stdout"])
        last_stderr = str(meta["stderr"])
        last_reason = f"{res.reason} | verifier: {meta['verify_note']}" if meta.get("verify_note") else res.reason
        attempts_log.append(
            {
                "attempt": attempt,
                "llm_s": llm_s,
                "status": res.status,
                "reason": res.reason[:240],
                "seccomp_enabled": last_seccomp,
                "sandbox_backend": meta["backend"],
                "stdout_preview": last_stdout.strip()[:160],
                "stderr_preview": last_stderr.strip()[:160],
            }
        )
        if res.status == "applied":
            break

    return {
        "slug": slug,
        "goal": goal_text,
        "model": model,
        "ok": final_res is not None and final_res.status == "applied",
        "status": final_res.status if final_res else "error",
        "reason": final_res.reason if final_res else "no attempts",
        "attempts": attempts_log,
        "seccomp_enabled": last_seccomp,
        "snapshot_id": final_res.apply.snapshot_id if (final_res and final_res.apply) else None,
        "rewind_snapshot_id": (final_res.apply.details or {}).get("rewind_snapshot_id", "") if (final_res and final_res.apply) else "",
        "elapsed_s": round(time.monotonic() - t_start, 2),
        "code_lines": len(last_code.splitlines()),
    }
