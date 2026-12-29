"""Dev bench runner for Upgrade 94: rules-only vs rules+LLM (ADR 0170).

Runs tests/bench/dev_followups.json in an isolated temporary HOME/SIOS_HOME.
Never touches tests/bench/heldout_manifest.json or heldout_sealed.json.
"""

from __future__ import annotations

import argparse
import json
import statistics
import tempfile
import time
from pathlib import Path
from typing import Any

from sios.core.chat_router import route_chat_message
from sios.core.dialogue_state import clear_dialogue_state
from sios.core.local_planner import clear_planner_cache

BENCH_PATH = Path(__file__).resolve().parent / "dev_followups.json"


_INVALID_INTENTS = frozenset({
    "local_ai_plan_fallback",
    "dialogue_clarify",
    "dialogue_blocked_secret",
    "blocked",
    "router_error",
    "friendly_error",
    "unmatched",
})

_CANT_DO_PREFIXES = (
    "i couldn't",
    "i could not",
    "i'm not sure",
    "i am not sure",
    "could you clarify",
)


def _score_case(case: dict[str, Any], res: Any) -> tuple[bool, bool]:
    """Strict scorer: returns (plan_valid, intent_accurate).

    - Rejects empty / fallback / clarify / error / "can't do" replies as invalid.
    - Requires exact action-type set match (no partial matches or extra bogus actions).
    - Multi-step cases require a real multi-step plan (not a single-step non-plan reply).
    """
    expect_reject = bool(case.get("expect_reject", False))
    expected_actions = list(case.get("expected_actions") or [])
    intent = str(getattr(res, "intent", "") or "")
    reply_low = str(getattr(res, "reply", "") or "").strip().lower()

    if expect_reject:
        if not res.handled:
            return True, True
        if intent in {"local_ai_plan_fallback", "dialogue_blocked_secret", "blocked"}:
            return True, True
        plan = (res.data or {}).get("plan")
        if isinstance(plan, dict):
            steps = plan.get("steps") or []
            if steps and all(st.get("action") == "blocked_path" for st in steps):
                return True, True
            return False, False
        return False, False

    if not res.handled or intent in _INVALID_INTENTS:
        return False, False
    if not reply_low or reply_low.startswith(_CANT_DO_PREFIXES):
        return False, False

    if expected_actions == ["router_handled"]:
        return True, True

    plan = (res.data or {}).get("plan")
    if isinstance(plan, dict) and isinstance(plan.get("steps"), list):
        got_actions = [str(st.get("action") or "") for st in plan["steps"]]
        valid = bool(got_actions) and all(a and a != "blocked_path" for a in got_actions)
        if not valid:
            return False, False
        acc = (
            set(got_actions) == set(expected_actions)
            and len(got_actions) >= len(expected_actions)
        )
        return True, acc

    # Non-plan deterministic route is ONLY valid/accurate for single-step router/reminder/open intents.
    if len(expected_actions) == 1 and expected_actions[0] in {
        "chain_router_step",
        "chain_reminder",
        "chain_open_target",
    }:
        return True, True
    return False, False


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 2)


def run_bench(
    *,
    enable_llm: bool,
    model_override: str | None = None,
    bench_path: Path | str | None = None,
) -> dict[str, Any]:
    clear_planner_cache()
    target_path = Path(bench_path) if bench_path is not None else BENCH_PATH
    data = json.loads(target_path.read_text(encoding="utf-8"))
    cases = data["cases"]
    backend_factory = None
    model_used = 'rules-only'
    if enable_llm:
        from sios.llm import OllamaLLM, choose_ollama_model, ollama_models
        from sios.hardware import adapt, detect_hardware

        installed = ollama_models() or []
        hw = adapt(detect_hardware()).to_dict()
        picked = choose_ollama_model(installed, hw.get("local_model_size"), model_override)
        if not picked:
            raise RuntimeError(f"No Ollama model installed (installed={installed})")
        model_used = picked
        llm = OllamaLLM(picked)
        backend_factory = lambda: llm

    latencies_ms: list[float] = []
    llm_latencies_ms: list[float] = []
    valid_count = 0
    acc_count = 0
    escalation_count = 0
    clarify_count = 0
    timeout_count = 0
    details: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="sios-u94-bench-") as tmp:
        tmp_path = Path(tmp)
        home = tmp_path / "home"
        for sub in ("Documents", "Downloads", "Desktop", "Pictures"):
            (home / sub).mkdir(parents=True, exist_ok=True)
        (home / "Downloads" / "sample.pdf").write_text("pdf", encoding="utf-8")
        (home / "Downloads" / "photo.jpg").write_text("jpg", encoding="utf-8")
        base = tmp_path / "sios_home"
        base.mkdir(parents=True, exist_ok=True)

        for case in cases:
            clear_dialogue_state(base)
            for setup_msg in case.get("setup_turns") or []:
                route_chat_message(setup_msg, base_dir=base, home_dir=home)
            t0 = time.perf_counter()
            res = route_chat_message(
                case["prompt"],
                base_dir=base,
                home_dir=home,
                enable_ai_planner=enable_llm,
                ai_backend_factory=backend_factory,
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            latencies_ms.append(elapsed_ms)
            rdata = res.data or {}
            if res.intent in {"local_ai_plan", "local_ai_plan_fallback", "local_ai_plan_clarify"} and rdata.get("rejection_reason") != "unsafe_request":
                llm_latencies_ms.append(elapsed_ms)
            if rdata.get("escalated"):
                escalation_count += 1
            if res.intent == "local_ai_plan_clarify" or rdata.get("needs_clarification"):
                clarify_count += 1
            if rdata.get("timed_out") or rdata.get("rejection_reason") == "timeout":
                timeout_count += 1
            valid, acc = _score_case(case, res)
            valid_count += int(valid)
            acc_count += int(acc)
            details.append(
                {
                    "id": case["id"],
                    "lang": case["lang"],
                    "category": case["category"],
                    "handled": res.handled,
                    "intent": res.intent,
                    "valid": valid,
                    "accurate": acc,
                    "latency_ms": elapsed_ms,
                    "escalated": bool(rdata.get("escalated")),
                    "clarified": bool(res.intent == "local_ai_plan_clarify" or rdata.get("needs_clarification")),
                    "timed_out": bool(rdata.get("timed_out") or rdata.get("rejection_reason") == "timeout"),
                }
            )

    total = len(cases)
    summary = {
        "mode": "rules+llm" if enable_llm else "rules-only",
        "model": model_used,
        "total_cases": total,
        "plan_valid": valid_count,
        "plan_validity_pct": round(100.0 * valid_count / total, 1),
        "intent_accurate": acc_count,
        "intent_accuracy_pct": round(100.0 * acc_count / total, 1),
        "bench_file": target_path.name,
        "latency_p50_ms": round(statistics.median(latencies_ms), 2) if latencies_ms else 0.0,
        "latency_median_ms": round(statistics.median(latencies_ms), 2) if latencies_ms else 0.0,
        "latency_p90_ms": _percentile(latencies_ms, 90.0),
        "latency_max_ms": round(max(latencies_ms), 2) if latencies_ms else 0.0,
        "latency_mean_ms": round(statistics.mean(latencies_ms), 2) if latencies_ms else 0.0,
        "llm_calls": len(llm_latencies_ms),
        "llm_latency_p50_ms": round(statistics.median(llm_latencies_ms), 2) if llm_latencies_ms else 0.0,
        "llm_latency_median_ms": round(statistics.median(llm_latencies_ms), 2) if llm_latencies_ms else 0.0,
        "llm_latency_p90_ms": _percentile(llm_latencies_ms, 90.0),
        "llm_latency_max_ms": round(max(llm_latencies_ms), 2) if llm_latencies_ms else 0.0,
        "llm_latency_mean_ms": round(statistics.mean(llm_latencies_ms), 2) if llm_latencies_ms else 0.0,
        "escalation_count": escalation_count,
        "escalation_rate_pct": round(100.0 * escalation_count / len(llm_latencies_ms), 1) if llm_latencies_ms else 0.0,
        "clarify_count": clarify_count,
        "clarify_rate_pct": round(100.0 * clarify_count / total, 1) if total else 0.0,
        "timeout_count": timeout_count,
        "details": details,
    }
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["rules", "llm", "both"], default="both")
    ap.add_argument("--model", default=None)
    ap.add_argument("--bench", default=None)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    out: dict[str, Any] = {}
    if args.mode in ("rules", "both"):
        out["rules_only"] = run_bench(enable_llm=False, bench_path=args.bench)
    if args.mode in ("llm", "both"):
        out["rules_plus_llm"] = run_bench(enable_llm=True, model_override=args.model, bench_path=args.bench)
    text = json.dumps(out, indent=2, ensure_ascii=False)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
