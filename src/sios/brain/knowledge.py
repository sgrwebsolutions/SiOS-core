"""Knowledge transfer across brain swaps, background semantic re-indexing, and LoRA hook.

Core principle:
User knowledge (preferences, facts, habits, history, learned recipes) lives in SiOS's own
local memory ($SIOS_HOME/memory.json, history.jsonl, learned_goal_recipes.json), NEVER
inside model weights. Swapping the LLM plugs the new brain directly into the same memory.

When the embedding model changes:
- Re-index the local semantic index in the background under the comfort budget.
- Keep the old index live until the new index finishes, then swap atomically.

When the LLM changes:
- Re-validate learned recipes in a sandbox dry-run with the new brain context.

LoRA fine-tuning hook:
- Clean interface + hardware eligibility check only; disabled by default.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Protocol

from sios.goals.composer import load_learned_recipes, sandbox_dry_run_recipe
from sios.hardware import HardwareProfile, detect_hardware
from sios.memory import load_memory, read_history
from sios.paths import ensure_home, sios_home


def memory_index_path() -> Path:
    ensure_home()
    return sios_home() / "memory_index.json"


def _default_comfort_allows() -> bool:
    try:
        from sios.comfort.budget import compute
        from sios.comfort.sensors import sample

        return bool(compute(sample()).allow_background)
    except Exception:
        return True


def _lightweight_embed(text: str, embedding_model: str, dims: int = 16) -> list[float]:
    """Deterministic local bag-of-trigrams projection for offline semantic indexing."""
    vec = [0.0] * dims
    tokens = (text or "").lower().split()
    for tok in tokens:
        h = hashlib.sha256(f"{embedding_model}:{tok}".encode("utf-8")).digest()
        for i in range(dims):
            vec[i] += (h[i] / 255.0) - 0.5
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [round(v / norm, 4) for v in vec]


def load_memory_index() -> dict[str, Any]:
    path = memory_index_path()
    if not path.is_file():
        return {"embedding_model": "", "entries": [], "updated_at": ""}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"embedding_model": "", "entries": []}
    except (OSError, json.JSONDecodeError):
        return {"embedding_model": "", "entries": []}


@dataclass
class ReindexResult:
    status: str  # "completed" | "deferred_comfort" | "up_to_date"
    embedding_model: str
    previous_embedding_model: str
    entries_indexed: int
    old_index_preserved: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def reindex_memory_background(
    new_embedding_model: str,
    *,
    comfort_allows: Callable[[], bool] | None = None,
    embed_fn: Callable[[str, str], list[float]] | None = None,
    force: bool = False,
) -> ReindexResult:
    """Re-index SiOS memory for a new embedding model, keeping the old index until complete."""
    current = load_memory_index()
    prev_model = str(current.get("embedding_model") or "")
    if prev_model == new_embedding_model and not force:
        return ReindexResult(
            status="up_to_date",
            embedding_model=new_embedding_model,
            previous_embedding_model=prev_model,
            entries_indexed=len(current.get("entries") or []),
            old_index_preserved=True,
        )

    check_comfort = comfort_allows or _default_comfort_allows
    embed = embed_fn or _lightweight_embed

    mem = load_memory()
    docs: list[dict[str, str]] = []
    for fact in mem.get("facts") or []:
        if isinstance(fact, dict) and fact.get("text"):
            docs.append({"kind": "fact", "text": str(fact["text"])})
    for k, v in (mem.get("preferences") or {}).items():
        docs.append({"kind": "preference", "text": f"{k}: {v}"})
    for h in read_history(limit=50):
        req_txt = h.get("user") or h.get("request")
        if req_txt:
            docs.append({"kind": "history", "text": str(req_txt)})

    new_entries: list[dict[str, Any]] = []
    for doc in docs:
        if not check_comfort():
            return ReindexResult(
                status="deferred_comfort",
                embedding_model=new_embedding_model,
                previous_embedding_model=prev_model,
                entries_indexed=len(new_entries),
                old_index_preserved=True,
            )
        new_entries.append(
            {
                "kind": doc["kind"],
                "text": doc["text"],
                "vector": embed(doc["text"], new_embedding_model),
            }
        )

    payload = {
        "embedding_model": new_embedding_model,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "entries": new_entries,
    }
    path = memory_index_path()
    building = path.with_suffix(".building.json")
    building.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(building, path)
    return ReindexResult(
        status="completed",
        embedding_model=new_embedding_model,
        previous_embedding_model=prev_model,
        entries_indexed=len(new_entries),
        old_index_preserved=False,
    )


@dataclass
class RecipeRevalidationReport:
    total: int
    passed: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def revalidate_learned_recipes() -> RecipeRevalidationReport:
    """Dry-run every learned goal recipe in a sandbox after a model switch."""
    recipes = load_learned_recipes()
    passed: list[str] = []
    failed: dict[str, str] = {}
    for rid, rec in recipes.items():
        ok, detail = sandbox_dry_run_recipe(rec)
        if ok:
            passed.append(rid)
        else:
            failed[rid] = detail
    return RecipeRevalidationReport(total=len(recipes), passed=passed, failed=failed)


class LoRAAdapterHook(Protocol):
    """Interface for optional local LoRA fine-tuning on strong GPUs (disabled by default)."""

    enabled: bool
    min_vram_gb: float

    def is_eligible(self, hw: HardwareProfile | None = None) -> tuple[bool, str]:
        ...

    def prepare_dataset(self, output_path: Path) -> int:
        ...

    def train_adapter(self, base_model_id: str, dataset_path: Path, output_dir: Path) -> Path:
        ...


class DisabledLoRAHook:
    """Default LoRA hook: disabled by default, checks hardware eligibility only."""

    enabled: bool = False
    min_vram_gb: float = 12.0

    def is_eligible(self, hw: HardwareProfile | None = None) -> tuple[bool, str]:
        if not self.enabled:
            return False, "LoRA fine-tuning is disabled by default."
        hw = hw or detect_hardware()
        vram_gb = max(((g.memory_mb or 0) / 1024.0 for g in hw.gpus), default=0.0)
        if vram_gb < self.min_vram_gb:
            return False, f"Needs >= {self.min_vram_gb:.0f} GB VRAM (detected {vram_gb:.1f} GB)."
        return True, f"Eligible ({vram_gb:.1f} GB VRAM)."

    def prepare_dataset(self, output_path: Path) -> int:
        raise NotImplementedError("LoRA fine-tuning is disabled by default (interface reserved for strong GPUs).")

    def train_adapter(self, base_model_id: str, dataset_path: Path, output_dir: Path) -> Path:
        raise NotImplementedError("LoRA fine-tuning is disabled by default (interface reserved for strong GPUs).")
