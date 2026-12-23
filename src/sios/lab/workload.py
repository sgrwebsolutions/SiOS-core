"""A small, measurable workload used by the improvement-loop demo.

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
    """Return a display name. Baseline: strip surrounding whitespace."""
    return name.strip()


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
