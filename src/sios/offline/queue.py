"""Persistent atomic queue for goals that need the internet while offline (ADR 0050)."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.offline.config import offline_root


PRIORITY_ORDER = {"security": 0, "user_goal": 1, "delta": 2, "optional": 3}


@dataclass
class QueuedTask:
    task_id: str
    prompt: str
    priority: str = "user_goal"  # security | user_goal | delta | optional
    estimated_mb: float = 1.0
    status: str = "queued"       # queued | done | deferred_budget | failed
    created_at: str = ""
    result_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "QueuedTask":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


class OfflineGoalQueue:
    """Atomic JSON queue for goals deferred while offline."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self.path = offline_root(base_dir) / "queue.json"

    def load(self) -> list[QueuedTask]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return [QueuedTask.from_dict(x) for x in raw.get("tasks", [])]
        except Exception:
            return []

    def save(self, tasks: list[QueuedTask]) -> None:
        tmp = self.path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps({"version": 1, "tasks": [t.to_dict() for t in tasks]}, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    def enqueue(self, prompt: str, *, priority: str = "user_goal", estimated_mb: float = 1.0) -> QueuedTask:
        tasks = self.load()
        t = QueuedTask(
            task_id=f"q-{uuid.uuid4().hex[:8]}",
            prompt=prompt,
            priority=priority if priority in PRIORITY_ORDER else "user_goal",
            estimated_mb=max(0.0, float(estimated_mb)),
            status="queued",
            created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        tasks.append(t)
        self.save(tasks)
        return t

    def pending(self) -> list[QueuedTask]:
        items = [t for t in self.load() if t.status in ("queued", "deferred_budget")]
        items.sort(key=lambda t: (PRIORITY_ORDER.get(t.priority, 9), t.created_at))
        return items

    def mark_status(self, task_id: str, status: str, note: str = "") -> None:
        tasks = self.load()
        for t in tasks:
            if t.task_id == task_id:
                t.status = status
                t.result_note = note
        self.save(tasks)
