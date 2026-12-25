"""Knowledge transfer across brain swaps, background semantic re-indexing, and LoRA hook.

Core principle:
User knowledge (preferences, facts, habits, goal history, learned recipes, improvement
journal) lives in SiOS's own local model-agnostic stores under $SIOS_HOME, NEVER
inside model weights. Swapping the LLM plugs the new brain directly into the same
knowledge layer, rebuilds the semantic index atomically, adapts prompting to the new
model family, and re-validates learned recipes in a sandbox dry-run.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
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


def _read_improvement_journal(limit: int = 50) -> list[dict[str, Any]]:
    """Read recent self-improvement journal entries without depending on model state."""
    try:
        from sios.self_improve.journal import read_journal

        out: list[dict[str, Any]] = []
        for entry in read_journal(limit=limit):
            if isinstance(entry, dict):
                out.append(entry)
            elif hasattr(entry, "to_dict"):
                out.append(entry.to_dict())
        return out
    except Exception:
        return []


_TOKEN_RE = re.compile(r"[a-zA-Z0-9\u00c0-\u024f\u0400-\u04ff]{2,}")


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall((text or "").lower())


def _lightweight_embed(text: str, embedding_model: str, dims: int = 32) -> list[float]:
    """Deterministic local token+trigram projection for offline semantic indexing."""
    vec = [0.0] * dims
    tokens = _tokenize(text)
    features: list[str] = list(tokens)
    for tok in tokens:
        if len(tok) >= 4:
            for i in range(len(tok) - 2):
                features.append(tok[i : i + 3])
    for feat in features:
        h = hashlib.sha256(f"{embedding_model}:{feat}".encode("utf-8")).digest()
        for i in range(dims):
            vec[i] += (h[i % len(h)] / 255.0) - 0.5
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [round(v / norm, 4) for v in vec]


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (na * nb)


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


def _collect_indexable_docs() -> list[dict[str, str]]:
    """Collect all model-agnostic knowledge documents for semantic indexing."""
    docs: list[dict[str, str]] = []
    mem = load_memory()
    for fact in mem.get("facts") or []:
        if isinstance(fact, dict) and fact.get("text"):
            docs.append({"kind": "fact", "text": str(fact["text"])})
    for k, v in (mem.get("preferences") or {}).items():
        docs.append({"kind": "preference", "text": f"{k}: {v}"})
    for h in read_history(limit=50):
        req_txt = h.get("user") or h.get("request")
        if req_txt:
            docs.append({"kind": "history", "text": str(req_txt)})
    for rid, rec in load_learned_recipes().items():
        title = getattr(rec, "title", "") or rid
        cap = getattr(rec, "capability", "") or ""
        docs.append({"kind": "recipe", "text": f"{rid}: {title} ({cap})"})
    for entry in _read_improvement_journal(limit=50):
        summary = entry.get("summary") or entry.get("title") or entry.get("kind") or ""
        if summary:
            docs.append({"kind": "improvement", "text": str(summary)})
    return docs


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
    docs = _collect_indexable_docs()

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


def search_memory_index(
    query: str,
    *,
    top_k: int = 5,
    kinds: set[str] | None = None,
    embed_fn: Callable[[str, str], list[float]] | None = None,
) -> list[dict[str, Any]]:
    """Search the rebuilt semantic index for relevant facts, preferences, recipes, or history."""
    idx = load_memory_index()
    entries = idx.get("entries") or []
    if not entries:
        return []
    emb_model = str(idx.get("embedding_model") or "local-default")
    embed = embed_fn or _lightweight_embed
    q_vec = embed(query, emb_model)
    q_tokens = set(_tokenize(query))

    scored: list[tuple[float, dict[str, Any]]] = []
    for ent in entries:
        if not isinstance(ent, dict):
            continue
        kind = str(ent.get("kind") or "")
        if kinds and kind not in kinds:
            continue
        text = str(ent.get("text") or "")
        vec = ent.get("vector") or []
        cos = _cosine(q_vec, vec)
        e_tokens = set(_tokenize(text))
        overlap = len(q_tokens & e_tokens) / max(1, len(q_tokens)) if q_tokens else 0.0
        score = round(cos * 0.55 + overlap * 0.45, 4)
        scored.append((score, {"kind": kind, "text": text, "score": score}))

    scored.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in scored[: max(1, top_k)] if item[0] > 0.05]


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


@dataclass
class KnowledgeInventory:
    """Model-agnostic snapshot of all persistent user knowledge stores."""

    facts_count: int
    preferences_count: int
    history_count: int
    learned_recipes_count: int
    improvement_journal_count: int
    index_embedding_model: str
    index_entries_count: int
    skills_count: int = 0
    week_one_learning_count: int = 0
    rewind_snapshots_count: int = 0
    store_digests: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _stable_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def collect_knowledge_inventory() -> KnowledgeInventory:
    """Snapshot counts and SHA-256 digests of every model-agnostic knowledge store."""
    mem = load_memory()
    facts = list(mem.get("facts") or [])
    prefs = dict(mem.get("preferences") or {})
    hist = read_history(limit=200)
    recipes = load_learned_recipes()
    imp = _read_improvement_journal(limit=200)
    idx = load_memory_index()

    home = sios_home()
    skills_dir = home / "skills"
    skills_map: dict[str, str] = {}
    if skills_dir.is_dir():
        for p in sorted(skills_dir.rglob("*")):
            if p.is_file():
                try:
                    skills_map[str(p.relative_to(skills_dir))] = hashlib.sha256(p.read_bytes()).hexdigest()
                except OSError:
                    pass

    personal_dir = home / "personal"
    personal_map: dict[str, str] = {}
    if personal_dir.is_dir():
        for p in sorted(personal_dir.rglob("*")):
            if p.is_file():
                try:
                    personal_map[str(p.relative_to(personal_dir))] = hashlib.sha256(p.read_bytes()).hexdigest()
                except OSError:
                    pass

    rewind_idx_path = home / "rewind" / "index.json"
    rewind_entries: list[Any] = []
    if rewind_idx_path.is_file():
        try:
            raw_rw = json.loads(rewind_idx_path.read_text(encoding="utf-8"))
            if isinstance(raw_rw, list):
                rewind_entries = raw_rw
            elif isinstance(raw_rw, dict) and isinstance(raw_rw.get("snapshots"), list):
                rewind_entries = raw_rw["snapshots"]
        except (OSError, json.JSONDecodeError):
            pass

    digests = {
        "facts": _stable_sha256(facts),
        "preferences": _stable_sha256(prefs),
        "history": _stable_sha256(hist),
        "learned_recipes": _stable_sha256({k: getattr(v, "to_dict", lambda: str(v))() for k, v in recipes.items()}),
        "improvement_journal": _stable_sha256(imp),
        "skills": _stable_sha256(skills_map),
        "week_one_learning": _stable_sha256(personal_map),
        "rewind_links": _stable_sha256(rewind_entries),
    }
    return KnowledgeInventory(
        facts_count=len(facts),
        preferences_count=len(prefs),
        history_count=len(hist),
        learned_recipes_count=len(recipes),
        improvement_journal_count=len(imp),
        index_embedding_model=str(idx.get("embedding_model") or ""),
        index_entries_count=len(idx.get("entries") or []),
        skills_count=len(skills_map),
        week_one_learning_count=len(personal_map),
        rewind_snapshots_count=len(rewind_entries),
        store_digests=digests,
    )


@dataclass
class TransferVerificationReport:
    ok: bool
    new_model_id: str
    preserved_stores: dict[str, bool] = field(default_factory=dict)
    index_rebuilt: bool = False
    recipes_revalidated: int = 0
    recipes_failed: dict[str, str] = field(default_factory=dict)
    issues: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def verify_knowledge_transfer(
    before: KnowledgeInventory,
    new_model_id: str,
    *,
    expected_embedding_model: str | None = None,
) -> TransferVerificationReport:
    """Verify that every knowledge store survived a model switch with zero data loss."""
    after = collect_knowledge_inventory()
    preserved: dict[str, bool] = {}
    issues: list[str] = []
    for store, before_sha in before.store_digests.items():
        same = after.store_digests.get(store) == before_sha
        preserved[store] = same
        if not same:
            issues.append(f"Store {store!r} digest changed during model switch.")

    recipe_rep = revalidate_learned_recipes()
    if recipe_rep.failed:
        issues.append(f"{len(recipe_rep.failed)} learned recipe(s) failed sandbox dry-run.")

    expected_emb = expected_embedding_model or f"embed:{new_model_id}"
    index_rebuilt = after.index_embedding_model == expected_emb
    if expected_embedding_model and not index_rebuilt:
        issues.append(f"Semantic index embedding_model={after.index_embedding_model!r} != {expected_emb!r}.")

    return TransferVerificationReport(
        ok=not issues,
        new_model_id=new_model_id,
        preserved_stores=preserved,
        index_rebuilt=index_rebuilt,
        recipes_revalidated=len(recipe_rep.passed),
        recipes_failed=dict(recipe_rep.failed),
        issues=issues,
    )


def build_knowledge_context(
    query: str = "",
    *,
    max_facts: int = 6,
    max_recipes: int = 6,
) -> str:
    """Build a concise, model-agnostic knowledge prompt block from local SiOS stores."""
    mem = load_memory()
    prefs = mem.get("preferences") or {}
    facts = [str(f.get("text")) for f in (mem.get("facts") or []) if isinstance(f, dict) and f.get("text")]
    recipes = load_learned_recipes()

    lines: list[str] = []
    if prefs:
        pref_str = ", ".join(f"{k}={v}" for k, v in list(prefs.items())[:10])
        lines.append(f"User preferences: {pref_str}")

    recalled: list[str] = []
    if query.strip():
        for hit in search_memory_index(query, top_k=max_facts, kinds={"fact", "preference"}):
            txt = str(hit.get("text") or "")
            if txt and txt not in recalled:
                recalled.append(txt)
    for f in reversed(facts):
        if len(recalled) >= max_facts:
            break
        if f not in recalled:
            recalled.append(f)
    if recalled:
        lines.append("Remembered user facts: " + "; ".join(recalled[:max_facts]))

    if recipes:
        rec_names = [f"{rid} ({getattr(r, 'title', rid)})" for rid, r in list(recipes.items())[:max_recipes]]
        lines.append("Learned reusable skills: " + ", ".join(rec_names))

    if not lines:
        return ""
    return "SiOS persistent user knowledge (model-agnostic):\n" + "\n".join(f"- {ln}" for ln in lines)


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
