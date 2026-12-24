"""Candidate model tryout and evaluation harness.

Evaluates a candidate LLM on:
1. A local private eval set built from the user's own past requests (scrubbed with hive/scrub.py).
2. A built-in SiOS task suite covering:
   - Intent parsing (EN / FR / RU)
   - Tool calling JSON validity
   - Recipe composition JSON validity (whitelisted primitives)
   - Plain-language EN / FR / RU answers

Measures quality score, tokens/sec, time-to-first-token (TTFT), and estimated/observed RAM,
checks the comfort budget, and decides whether switching is justified.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from sios.brain.catalog import ModelCandidate
from sios.brain.fit import HardwareFitEstimate, estimate_hardware_fit
from sios.goals.schema import COMPOSER_ALLOWED_ACTIONS, validate_goal_recipe
from sios.hardware import HardwareProfile, detect_hardware
from sios.ants.scrub import scrub_text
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


def _extract_json(text: str) -> dict[str, Any] | None:
    text = (text or "").strip()
    fence = chr(96) * 3
    if text.startswith(fence):
        text = re.sub(r"^" + fence + r"(?:json)?s*", "", text)
        text = re.sub(r"s*" + fence + r"$", "", text)
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    m = re.search(r"{[sS]*}", text)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def _score_task(task: dict[str, Any], text: str, tool_calls: list[Any]) -> float:
    cat = task["category"]
    raw = (text or "").strip()

    if cat == "intent":
        expected = task["expected"]
        obj = _extract_json(raw)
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
        obj = _extract_json(raw)
        if obj and isinstance(obj.get("tool_calls"), list):
            names = [str(c.get("name", "")) for c in obj["tool_calls"] if isinstance(c, dict)]
            if expected_tool in names:
                return 100.0
            return 60.0
        return 0.0

    if cat == "recipe":
        obj = _extract_json(raw)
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
            return 100.0 if re.search(r"(le|la|les|un|une|des|est|annul|retour|changement|permet)", raw, re.I) else 50.0
        return 100.0 if len(raw.split()) >= 3 else 40.0

    if tool_calls or len(raw) >= 12:
        return 100.0
    if len(raw) >= 4:
        return 60.0
    return 0.0


def evaluate_model(
    model_id: str,
    backend: Any,
    *,
    candidate: ModelCandidate | None = None,
    hw: HardwareProfile | None = None,
    private_tasks: list[dict[str, str]] | None = None,
    max_ram_mb: int | None = None,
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
    notes: list[str] = []

    for task in all_tasks:
        t0 = time.perf_counter()
        resp = None
        try:
            resp = backend.complete([{"role": "user", "content": task["prompt"]}], [])
            elapsed = max(0.001, time.perf_counter() - t0)
            text = getattr(resp, "text", "") or ""
            tcalls = list(getattr(resp, "tool_calls", []) or [])
        except Exception as exc:
            elapsed = max(0.001, time.perf_counter() - t0)
            text = ""
            tcalls = []
            notes.append(f"Task {task['id']} errored: {exc}")

        score = _score_task(task, text, tcalls)
        by_cat.setdefault(task["category"], []).append(score)

        toks = max(1, (len(text) + len(str(tcalls))) // 4)
        total_tokens += toks
        total_s += elapsed
        reported_ttft = getattr(resp, "ttft_ms", None) if resp is not None else None
        ttfts_ms.append(float(reported_ttft) if reported_ttft is not None else min(elapsed * 1000.0, elapsed * 300.0))

    def _avg(vals: list[float], default: float = 100.0) -> float:
        return round(sum(vals) / len(vals), 2) if vals else default

    intent_s = _avg(by_cat["intent"], 0.0)
    tool_s = _avg(by_cat["tool_json"], 0.0)
    recipe_s = _avg(by_cat["recipe"], 0.0)
    lang_s = _avg(by_cat["multilingual"], 0.0)
    user_s = _avg(by_cat["user_task"], 100.0)

    if priv:
        quality = round(
            intent_s * 0.25 + tool_s * 0.25 + recipe_s * 0.20 + lang_s * 0.15 + user_s * 0.15,
            2,
        )
    else:
        quality = round(
            intent_s * 0.30 + tool_s * 0.30 + recipe_s * 0.20 + lang_s * 0.20,
            2,
        )

    tps = round(total_tokens / max(0.001, total_s), 2)
    avg_ttft = round(sum(ttfts_ms) / max(1, len(ttfts_ms)), 1)

    fit: HardwareFitEstimate | None = estimate_hardware_fit(candidate, hw) if candidate else None
    peak_ram_mb = int(round((fit.ram_needed_gb if fit else 1.0) * 1024))
    usable_ram_mb = max_ram_mb if max_ram_mb is not None else int(hw.ram_mb * 0.75)

    within_comfort = True
    if fit is not None and not fit.fits:
        within_comfort = False
        notes.append(f"Exceeds hardware fit: {fit.reason}")
    if peak_ram_mb > usable_ram_mb:
        within_comfort = False
        notes.append(f"Peak RAM {peak_ram_mb} MB exceeds comfort ceiling {usable_ram_mb} MB.")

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
        tasks_run=len(all_tasks),
        private_tasks_run=len(priv),
        notes=notes,
    )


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
            reason="Candidate exceeds this PC's comfort budget (RAM/disk headroom).",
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
                f"Improvement +{delta:.1f} pts is below required margin +{min_margin:.1f} pts "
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
