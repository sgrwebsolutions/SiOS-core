"""Candidate model tryout and evaluation harness.

Evaluates a candidate LLM on:
1. A local private eval set built from the user's own past requests (scrubbed with ants/scrub.py).
2. A built-in SiOS task suite covering:
   - Intent parsing (EN / FR / RU)
   - Tool calling JSON validity
   - Recipe composition JSON validity (whitelisted primitives)
   - Plain-language EN / FR / RU answers
3. Optionally, a deterministic stratified sample drawn strictly from the held-out
   TUNING set (tests/bench/heldout_tuning.json — NEVER the sealed set), evaluated
   through the real GoalEngine on a SimulatedGoalSystem.

Measures quality score, tokens/sec, time-to-first-token (TTFT), median latency,
and estimated/observed RAM, checks the comfort budget, and decides whether
switching is justified.
"""

from __future__ import annotations

import json
import random
import re
import statistics
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any

from sios.ants.scrub import scrub_text
from sios.brain.adapters import adapt_messages, clean_model_output, detect_model_family
from sios.brain.catalog import ModelCandidate
from sios.brain.fit import HardwareFitEstimate, estimate_hardware_fit
from sios.goals.schema import COMPOSER_ALLOWED_ACTIONS, validate_goal_recipe
from sios.hardware import HardwareProfile, detect_hardware
from sios.memory import read_history


BUILTIN_EVAL_TASKS: list[dict[str, Any]] = [
    {
        "id": "intent_en_music",
        "category": "intent",
        "prompt": (
            "Classify the user request into one SiOS goal_id "
            "(play_music, play_game, fix_sound, print_document, video_call, open_web, open_file). "
            'Reply with JSON: {"goal_id": "..."}. Request: Play Bohemian Rhapsody'
        ),
        "expected": "play_music",
    },
    {
        "id": "intent_fr_sound",
        "category": "intent",
        "prompt": (
            "Classify the user request into one SiOS goal_id "
            "(play_music, play_game, fix_sound, print_document, video_call, open_web, open_file). "
            'Reply with JSON: {"goal_id": "..."}. Request: Pas de son sur mon PC'
        ),
        "expected": "fix_sound",
    },
    {
        "id": "intent_ru_game",
        "category": "intent",
        "prompt": (
            "Classify the user request into one SiOS goal_id "
            "(play_music, play_game, fix_sound, print_document, video_call, open_web, open_file). "
            'Reply with JSON: {"goal_id": "..."}. Request: Хочу поиграть в Киберпанк'
        ),
        "expected": "play_game",
    },
    {
        "id": "tool_json_hw",
        "category": "tool_json",
        "prompt": (
            'Reply with valid JSON ONLY: {"reply": "...", "tool_calls": [{"name": "hardware_info", "arguments": {}}]}. '
            "User asks: What hardware do I have?"
        ),
        "expected_tool": "hardware_info",
    },
    {
        "id": "tool_json_undo",
        "category": "tool_json",
        "prompt": (
            'Reply with valid JSON ONLY: {"reply": "...", "tool_calls": [{"name": "undo_last", "arguments": {}}]}. '
            "User asks: Undo what you just did."
        ),
        "expected_tool": "undo_last",
    },
    {
        "id": "recipe_json_valid",
        "category": "recipe",
        "prompt": (
            "Compose ONE valid SiOS Goal Engine JSON recipe for capability 'pdf_viewer' "
            f"using one action from {list(COMPOSER_ALLOWED_ACTIONS)}. "
            "Required keys: id, capability, title, working_text, action, params. Return ONLY JSON."
        ),
    },
    {
        "id": "lang_en",
        "category": "multilingual",
        "prompt": "Answer in one short, calm English sentence: What does SiOS undo do?",
        "lang": "en",
    },
    {
        "id": "lang_fr",
        "category": "multilingual",
        "prompt": "Réponds en une phrase courte en français : Que fait la commande annuler de SiOS ?",
        "lang": "fr",
    },
    {
        "id": "lang_ru",
        "category": "multilingual",
        "prompt": "Ответь одной короткой фразой на русском: Что делает отмена в SiOS?",
        "lang": "ru",
    },
]


@dataclass
class TryoutMetrics:
    model_id: str
    quality_score: float  # 0..100
    intent_score: float
    tool_json_score: float
    recipe_score: float
    multilingual_score: float
    user_tasks_score: float
    tokens_per_sec: float
    ttft_ms: float
    peak_ram_mb: int
    within_comfort_budget: bool
    passed: bool
    tasks_run: int = 0
    private_tasks_run: int = 0
    notes: list[str] = field(default_factory=list)
    tuning_goals_score: float = 0.0
    tuning_goals_run: int = 0
    median_latency_ms: float = 0.0
    llm_median_latency_ms: float = 0.0
    observed_ram_mb: int = 0
    model_family: str = "generic"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SwitchDecision:
    should_switch: bool
    needs_confirmation: bool
    reason: str
    summary: str
    choices: list[str] = field(default_factory=lambda: ["switch_now", "later", "never_auto"])
    candidate_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_private_eval_set(limit: int = 6) -> list[dict[str, str]]:
    """Build a scrubbed local eval set from the user's own past requests."""
    entries = read_history(limit=limit * 2)
    seen: set[str] = set()
    tasks: list[dict[str, str]] = []
    for entry in reversed(entries):
        raw = str(entry.get("user") or entry.get("request") or "").strip()
        if not raw or len(raw) < 4:
            continue
        cleaned, _ = scrub_text(raw)
        if not cleaned or cleaned.lower() in seen:
            continue
        seen.add(cleaned.lower())
        tasks.append({"id": f"private_{len(tasks) + 1}", "category": "user_task", "prompt": cleaned})
        if len(tasks) >= limit:
            break
    return tasks


def build_tuning_eval_set(sample_size: int = 12, seed: int = 42) -> list[Any]:
    """Draw a deterministic stratified sample strictly from heldout_tuning.json (NEVER sealed)."""
    from sios.goals.heldout_bench import load_heldout_cases

    cases = load_heldout_cases("tuning")
    # Hard invariant: never allow a sealed case into model tryout
    tuning_only = [c for c in cases if getattr(c, "split", "") == "tuning"]
    if not tuning_only:
        return []
    if sample_size <= 0 or sample_size >= len(tuning_only):
        return tuning_only

    rng = random.Random(seed)
    by_cat: dict[str, list[Any]] = {}
    for c in tuning_only:
        by_cat.setdefault(c.category, []).append(c)
    for items in by_cat.values():
        rng.shuffle(items)

    chosen: list[Any] = []
    cats = sorted(by_cat.keys())
    idx = 0
    while len(chosen) < sample_size and any(by_cat.values()):
        cat = cats[idx % len(cats)]
        if by_cat[cat]:
            chosen.append(by_cat[cat].pop(0))
        idx += 1
    return chosen


def query_ollama_ram_mb(model_id: str, base: str = "http://127.0.0.1:11434") -> int:
    """Query Ollama /api/ps for the actual loaded RAM/VRAM size (MB) of *model_id*."""
    try:
        req = urllib.request.Request(f"{base.rstrip('/')}/api/ps", method="GET")
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for m in data.get("models") or []:
            name = str(m.get("name") or m.get("model") or "")
            if name == model_id or name.startswith(model_id + ":"):
                size_bytes = int(m.get("size") or 0)
                if size_bytes > 0:
                    return max(1, int(round(size_bytes / (1024 * 1024))))
    except Exception:
        pass
    return 0


def unload_ollama_model(model_id: str, base: str = "http://127.0.0.1:11434") -> None:
    """Tell Ollama to unload *model_id* immediately so RAM stays free."""
    try:
        payload = json.dumps({"model": model_id, "keep_alive": 0}).encode("utf-8")
        req = urllib.request.Request(
            f"{base.rstrip('/')}/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5.0) as _resp:
            pass
    except Exception:
        pass


def _extract_json(text: str, model_id: str = "") -> dict[str, Any] | None:
    cleaned = clean_model_output(text or "", model_id, json_mode=True)
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{[\s\S]*\}", cleaned)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def _score_task(task: dict[str, Any], text: str, tool_calls: list[Any], model_id: str = "") -> float:
    cat = task["category"]
    raw = clean_model_output(text or "", model_id, json_mode=cat in ("intent", "tool_json", "recipe"))

    if cat == "intent":
        expected = task["expected"]
        obj = _extract_json(raw, model_id)
        if obj and str(obj.get("goal_id", "")).strip().lower() == expected:
            return 100.0
        if expected in raw.lower():
            return 75.0
        return 0.0

    if cat == "tool_json":
        expected_tool = task["expected_tool"]
        if tool_calls:
            names = [getattr(tc, "name", "") for tc in tool_calls]
            return 100.0 if expected_tool in names else 60.0
        obj = _extract_json(raw, model_id)
        if obj and isinstance(obj.get("tool_calls"), list):
            names = [str(c.get("name", "")) for c in obj["tool_calls"] if isinstance(c, dict)]
            if expected_tool in names:
                return 100.0
            return 60.0
        return 0.0

    if cat == "recipe":
        obj = _extract_json(raw, model_id)
        if not obj:
            return 0.0
        obj.setdefault("capability", "pdf_viewer")
        obj.setdefault("risk_level", "confirm")
        if obj.get("action") not in COMPOSER_ALLOWED_ACTIONS:
            return 20.0
        ok, _ = validate_goal_recipe(obj)
        return 100.0 if ok else 40.0

    if cat == "multilingual":
        if len(raw) < 8:
            return 0.0
        lang = task.get("lang", "en")
        if lang == "ru":
            return 100.0 if re.search(r"[а-яА-ЯёЁ]", raw) else 30.0
        if lang == "fr":
            return 100.0 if re.search(r"\b(le|la|les|un|une|des|est|annul|retour|changement|permet)\b", raw, re.I) else 50.0
        return 100.0 if len(raw.split()) >= 3 else 40.0

    if tool_calls or len(raw) >= 12:
        return 100.0
    if len(raw) >= 4:
        return 60.0
    return 0.0


def evaluate_model_on_tuning_goals(
    model_id: str,
    backend: Any,
    *,
    sample_size: int = 12,
    seed: int = 42,
) -> tuple[float, int, list[float], list[str]]:
    """Evaluate *backend* on a stratified sample of heldout_tuning.json through GoalEngine."""
    from sios.goals.heldout_bench import evaluate_heldout_case

    cases = build_tuning_eval_set(sample_size=sample_size, seed=seed)
    if not cases:
        return 0.0, 0, [], []

    passed = 0
    latencies_ms: list[float] = []
    notes: list[str] = []
    for case in cases:
        try:
            outcome = evaluate_heldout_case(case, llm_backend=backend)
            latencies_ms.append(float(outcome.latency_ms))
            if outcome.passed:
                passed += 1
            else:
                notes.append(f"Tuning {case.id} ({case.category}): {outcome.failure_type}")
        except Exception as exc:
            notes.append(f"Tuning {case.id} errored: {exc}")
    score = round(100.0 * passed / len(cases), 2)
    return score, len(cases), latencies_ms, notes


def evaluate_model(
    model_id: str,
    backend: Any,
    *,
    candidate: ModelCandidate | None = None,
    hw: HardwareProfile | None = None,
    private_tasks: list[dict[str, str]] | None = None,
    max_ram_mb: int | None = None,
    max_latency_ms: float | None = None,
    include_tuning_goals: bool = False,
    tuning_sample_size: int = 12,
    tuning_seed: int = 42,
) -> TryoutMetrics:
    """Run the SiOS evaluation harness against a candidate LLM backend."""
    hw = hw or detect_hardware()
    priv = private_tasks if private_tasks is not None else build_private_eval_set()
    all_tasks = list(BUILTIN_EVAL_TASKS) + list(priv)

    by_cat: dict[str, list[float]] = {
        "intent": [],
        "tool_json": [],
        "recipe": [],
        "multilingual": [],
        "user_task": [],
    }
    total_tokens = 0
    total_s = 0.0
    ttfts_ms: list[float] = []
    latencies_ms: list[float] = []
    llm_latencies_ms: list[float] = []
    ollama_tps_samples: list[float] = []
    notes: list[str] = []

    for task in all_tasks:
        is_json = task["category"] in ("intent", "tool_json", "recipe")
        msgs = adapt_messages([{"role": "user", "content": task["prompt"]}], model_id, json_mode=is_json)
        t0 = time.perf_counter()
        resp = None
        try:
            try:
                resp = backend.complete(msgs, [], json_mode=is_json)
            except TypeError:
                resp = backend.complete(msgs, [])
            elapsed = max(0.001, time.perf_counter() - t0)
            text = getattr(resp, "text", "") or ""
            tcalls = list(getattr(resp, "tool_calls", []) or [])
        except Exception as exc:
            elapsed = max(0.001, time.perf_counter() - t0)
            text = ""
            tcalls = []
            notes.append(f"Task {task['id']} errored: {exc}")

        score = _score_task(task, text, tcalls, model_id=model_id)
        by_cat.setdefault(task["category"], []).append(score)

        latencies_ms.append(elapsed * 1000.0)
        llm_latencies_ms.append(elapsed * 1000.0)
        stats = getattr(backend, "last_stats", None) or {}
        eval_count = int(stats.get("eval_count") or 0)
        eval_dur_ns = int(stats.get("eval_duration") or 0)
        prompt_dur_ns = int(stats.get("prompt_eval_duration") or 0)
        if eval_count > 0 and eval_dur_ns > 0:
            ollama_tps_samples.append(eval_count / (eval_dur_ns / 1e9))
            total_tokens += eval_count
        else:
            total_tokens += max(1, (len(text) + len(str(tcalls))) // 4)
        total_s += elapsed
        reported_ttft = getattr(resp, "ttft_ms", None) if resp is not None else None
        if reported_ttft is not None:
            ttfts_ms.append(float(reported_ttft))
        elif prompt_dur_ns > 0:
            ttfts_ms.append(prompt_dur_ns / 1e6)
        else:
            ttfts_ms.append(min(elapsed * 1000.0, elapsed * 300.0))

    tuning_score = 0.0
    tuning_run = 0
    if include_tuning_goals:
        t_score, t_run, t_lats, t_notes = evaluate_model_on_tuning_goals(
            model_id, backend, sample_size=tuning_sample_size, seed=tuning_seed
        )
        tuning_score = t_score
        tuning_run = t_run
        latencies_ms.extend(t_lats)
        notes.extend(t_notes)

    def _avg(vals: list[float], default: float = 100.0) -> float:
        return round(sum(vals) / len(vals), 2) if vals else default

    intent_s = _avg(by_cat["intent"], 0.0)
    tool_s = _avg(by_cat["tool_json"], 0.0)
    recipe_s = _avg(by_cat["recipe"], 0.0)
    lang_s = _avg(by_cat["multilingual"], 0.0)
    user_s = _avg(by_cat["user_task"], 100.0)

    if tuning_run > 0 and priv:
        quality = round(
            tuning_score * 0.35 + intent_s * 0.20 + tool_s * 0.15 + recipe_s * 0.10 + lang_s * 0.10 + user_s * 0.10,
            2,
        )
    elif tuning_run > 0:
        quality = round(
            tuning_score * 0.40 + intent_s * 0.20 + tool_s * 0.15 + recipe_s * 0.15 + lang_s * 0.10,
            2,
        )
    elif priv:
        quality = round(
            intent_s * 0.25 + tool_s * 0.25 + recipe_s * 0.20 + lang_s * 0.15 + user_s * 0.15,
            2,
        )
    else:
        quality = round(
            intent_s * 0.30 + tool_s * 0.30 + recipe_s * 0.20 + lang_s * 0.20,
            2,
        )

    if ollama_tps_samples:
        tps = round(sum(ollama_tps_samples) / len(ollama_tps_samples), 2)
    else:
        tps = round(total_tokens / max(0.001, total_s), 2)
    avg_ttft = round(sum(ttfts_ms) / max(1, len(ttfts_ms)), 1)
    med_lat = round(statistics.median(latencies_ms), 1) if latencies_ms else 0.0
    llm_med_lat = round(statistics.median(llm_latencies_ms), 1) if llm_latencies_ms else 0.0

    observed_ram = 0
    if getattr(backend, "name", "") == "ollama":
        observed_ram = query_ollama_ram_mb(model_id, base=getattr(backend, "base", "http://127.0.0.1:11434"))

    fit: HardwareFitEstimate | None = estimate_hardware_fit(candidate, hw) if candidate else None
    estimated_ram_mb = int(round((fit.ram_needed_gb if fit else 1.0) * 1024))
    peak_ram_mb = max(observed_ram, estimated_ram_mb) if observed_ram > 0 else estimated_ram_mb
    usable_ram_mb = max_ram_mb if max_ram_mb is not None else int(hw.ram_mb * 0.75)

    within_comfort = True
    if fit is not None and not fit.fits:
        within_comfort = False
        notes.append(f"Exceeds hardware fit: {fit.reason}")
    if peak_ram_mb > usable_ram_mb:
        within_comfort = False
        notes.append(f"Peak RAM {peak_ram_mb} MB exceeds comfort ceiling {usable_ram_mb} MB.")
    if max_latency_ms is not None and med_lat > max_latency_ms:
        within_comfort = False
        notes.append(f"Median latency {med_lat:.0f} ms exceeds comfort ceiling {max_latency_ms:.0f} ms.")

    passed = quality >= 50.0 and within_comfort
    return TryoutMetrics(
        model_id=model_id,
        quality_score=quality,
        intent_score=intent_s,
        tool_json_score=tool_s,
        recipe_score=recipe_s,
        multilingual_score=lang_s,
        user_tasks_score=user_s,
        tokens_per_sec=tps,
        ttft_ms=avg_ttft,
        peak_ram_mb=peak_ram_mb,
        within_comfort_budget=within_comfort,
        passed=passed,
        tasks_run=len(all_tasks) + tuning_run,
        private_tasks_run=len(priv),
        notes=notes,
        tuning_goals_score=tuning_score,
        tuning_goals_run=tuning_run,
        median_latency_ms=med_lat,
        llm_median_latency_ms=llm_med_lat,
        observed_ram_mb=observed_ram,
        model_family=detect_model_family(model_id),
    )


def evaluate_ollama_model(
    model_id: str,
    *,
    candidate: ModelCandidate | None = None,
    hw: HardwareProfile | None = None,
    include_tuning_goals: bool = True,
    tuning_sample_size: int = 12,
    tuning_seed: int = 42,
    max_ram_mb: int | None = None,
    max_latency_ms: float | None = 30000.0,
    ollama_base: str = "http://127.0.0.1:11434",
) -> TryoutMetrics:
    """Evaluate a real local Ollama model and unload it afterwards to protect RAM."""
    from sios.llm import OllamaLLM

    backend = OllamaLLM(model_id, base=ollama_base, timeout=120.0)
    backend.model_pinned = True
    try:
        return evaluate_model(
            model_id,
            backend,
            candidate=candidate,
            hw=hw,
            max_ram_mb=max_ram_mb,
            max_latency_ms=max_latency_ms,
            include_tuning_goals=include_tuning_goals,
            tuning_sample_size=tuning_sample_size,
            tuning_seed=tuning_seed,
        )
    finally:
        unload_ollama_model(model_id, base=ollama_base)


def should_switch(
    current_metrics: TryoutMetrics | None,
    candidate_metrics: TryoutMetrics,
    candidate: ModelCandidate,
    *,
    min_margin: float = 5.0,
    auto_policy: str = "ask",
    pinned_model: str | None = None,
) -> SwitchDecision:
    """Decide whether to recommend switching to the candidate model."""
    if pinned_model:
        return SwitchDecision(
            should_switch=False,
            needs_confirmation=True,
            reason=f"Brain is pinned to {pinned_model}. Unpin before switching.",
            summary=f"Pinned to {pinned_model}; skipped {candidate.id}.",
            candidate_id=candidate.id,
        )

    if candidate.license_status == "rejected":
        return SwitchDecision(
            should_switch=False,
            needs_confirmation=True,
            reason=f"Rejected licence ({candidate.license or 'unknown'}).",
            summary=f"Blocked {candidate.id} due to licence.",
            candidate_id=candidate.id,
        )

    if not candidate_metrics.within_comfort_budget:
        return SwitchDecision(
            should_switch=False,
            needs_confirmation=True,
            reason="Candidate exceeds this PC's comfort budget (RAM/disk/latency headroom).",
            summary=f"{candidate.name} is too heavy for your PC's comfort budget.",
            candidate_id=candidate.id,
        )

    current_q = current_metrics.quality_score if current_metrics else 0.0
    delta = round(candidate_metrics.quality_score - current_q, 2)
    if current_metrics is not None and delta < min_margin:
        return SwitchDecision(
            should_switch=False,
            needs_confirmation=False,
            reason=(
                f"Improvement {delta:+.1f} pts is below required margin +{min_margin:.1f} pts "
                f"(candidate {candidate_metrics.quality_score:.1f} vs current {current_q:.1f})."
            ),
            summary=f"Keeping current brain ({candidate.name} did not beat it by {min_margin:.0f}+ pts).",
            candidate_id=candidate.id,
        )

    needs_confirm = (
        candidate.license_status == "flag_for_user"
        or candidate.size_bytes >= 3 * 1024 ** 3
        or auto_policy != "auto"
    )
    if auto_policy == "never_auto":
        return SwitchDecision(
            should_switch=False,
            needs_confirmation=True,
            reason="Auto-switch is set to never_auto; candidate is available for manual switch.",
            summary=(
                f"New brain available: {candidate.name} (+{delta:.1f} pts, "
                f"~{candidate_metrics.tokens_per_sec:.0f} tok/s) — manual switch only."
            ),
            candidate_id=candidate.id,
        )

    lic_note = f" [licence: {candidate.license}, confirm]" if candidate.license_status == "flag_for_user" else ""
    summary = (
        f"New brain ready: {candidate.name} scored {candidate_metrics.quality_score:.0f}/100 "
        f"(+{delta:.1f} pts, {candidate_metrics.tokens_per_sec:.0f} tok/s){lic_note} — switch now, later, or never auto?"
    )
    return SwitchDecision(
        should_switch=True,
        needs_confirmation=needs_confirm,
        reason=f"Candidate beats current brain by +{delta:.1f} pts within comfort budget.",
        summary=summary,
        choices=["switch_now", "later", "never_auto"],
        candidate_id=candidate.id,
    )
