"""SiOS local memory package: legacy JSON memory + SQLite FTS5 Adaptive Memory (ADR 0085)."""

from __future__ import annotations

from sios.memory.adaptive import (
    BUNDLE_FORMAT,
    BUNDLE_SCHEMA_VERSION,
    MAX_BUNDLE_BYTES,
    AdaptiveMemoryStore,
    BundleVerificationError,
    HabitLearner,
    KnowledgeTransfer,
    LearnedHabit,
    MemoryItem,
    SecretRejectedError,
    UsageEvent,
    contains_secret,
    scrub_secret_check,
)
from sios.memory.legacy import (
    MAX_FACTS,
    forget,
    history_path,
    load_memory,
    log_task,
    memory_context,
    memory_path,
    read_history,
    recall,
    remember,
    save_memory,
)

__all__ = [
    "AdaptiveMemoryStore",
    "BUNDLE_FORMAT",
    "BUNDLE_SCHEMA_VERSION",
    "BundleVerificationError",
    "HabitLearner",
    "KnowledgeTransfer",
    "LearnedHabit",
    "MAX_BUNDLE_BYTES",
    "MAX_FACTS",
    "MemoryItem",
    "SecretRejectedError",
    "UsageEvent",
    "contains_secret",
    "forget",
    "history_path",
    "load_memory",
    "log_task",
    "memory_context",
    "memory_path",
    "read_history",
    "recall",
    "remember",
    "save_memory",
    "scrub_secret_check",
]
