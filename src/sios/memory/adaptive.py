"""100% Local SQLite FTS5 Adaptive Memory, Habit Learning & Signed Knowledge Transfer (ADR 0085).

Security & privacy invariants:
- 100% local only: zero outbound network calls, never sends personal memory to Ants or cloud.
- Hard-filters secrets (API keys, passwords, private keys, ~/.ssh, tokens, seed phrases)
  before storage or export.
- Knowledge transfer bundles are model-agnostic, SHA-256 digested, and Ed25519-signed with
  a KeySealManager-sealed local key; imports fail closed on any tamper, missing signature,
  or oversized bundle.
"""

from __future__ import annotations

import base64
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Iterator
import uuid

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from sios.core.atomic import write_atomic_json
from sios.paths import sios_home
from sios.security.key_sealing import KeySealManager, KeyUnsealError

BUNDLE_FORMAT = "sios-adaptive-knowledge-v1"
BUNDLE_SCHEMA_VERSION = 1
MAX_BUNDLE_BYTES = 4 * 1024 * 1024  # 4 MiB hard cap
SEALED_KEY_NAME = "adaptive_memory_ed25519"
SEALED_KEY_PURPOSE = "adaptive_memory_knowledge_transfer"

VALID_ITEM_KINDS = frozenset({"preference", "workflow", "shortcut", "fact"})
VALID_EVENT_TYPES = frozenset(
    {"app_launch", "goal_run", "workspace_switch", "tool_use", "shortcut", "model_transfer"}
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_pem", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", re.I)),
    ("ssh_secret_path", re.compile(r"(?:~|/home/[^/\s]+|/root)?/\.ssh(?:/|\b)|\bid_(?:rsa|ed25519|ecdsa|dsa)\b|\.gnupg/|\.aws/credentials", re.I)),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.I)),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,}\b")),
    ("api_key_prefix", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{12,}|AIza[0-9A-Za-z_-]{20,})\b")),
    ("credential_assignment", re.compile(r"\b(?:password|passwd|pwd|api[_-]?key|secret[_-]?key|private[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret)\s*[:=]\s*\S{4,}", re.I)),
    ("seed_phrase", re.compile(r"\b(?:seed\s+phrase|recovery\s+phrase|bip39|mnemonic\s+phrase)\b", re.I)),
)

_FTS_TOKEN_RE = re.compile(r"[a-zA-Z0-9_\u00c0-\u024f\u0400-\u04ff]{1,64}")


class SecretRejectedError(ValueError):
    """Raised when a secret or credential is detected and blocked from memory storage."""


class BundleVerificationError(ValueError):
    """Raised when a knowledge transfer bundle fails cryptographic or structural verification."""


def contains_secret(text: str) -> tuple[bool, str]:
    """Return (is_secret, reason) if text matches any credential or private key pattern."""
    sample = str(text or "")
    if not sample:
        return False, ""
    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(sample):
            return True, f"Blocked sensitive material ({label}) from local adaptive memory."
    return False, ""


def scrub_secret_check(*values: Any) -> None:
    """Raise SecretRejectedError if any supplied value contains secret material."""
    for val in values:
        if val is None:
            continue
        if isinstance(val, dict):
            for k, v in val.items():
                scrub_secret_check(k, v)
            continue
        if isinstance(val, (list, tuple, set)):
            for item in val:
                scrub_secret_check(item)
            continue
        blocked, reason = contains_secret(str(val))
        if blocked:
            raise SecretRejectedError(reason)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso_utc(raw: str) -> datetime:
    txt = (raw or "").strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _time_bucket(hour: int) -> str:
    if 6 <= hour <= 11:
        return "morning"
    if 12 <= hour <= 17:
        return "afternoon"
    if 18 <= hour <= 22:
        return "evening"
    return "night"


@dataclass
class MemoryItem:
    id: str
    kind: str
    key: str
    title: str
    content: str
    tags: list[str]
    frequency: int
    confidence: float
    created_at: str
    updated_at: str
    source: str = "user"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class UsageEvent:
    id: int
    event_type: str
    target: str
    workspace: str
    hour_of_day: int
    day_of_week: int
    metadata: dict[str, Any]
    occurred_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LearnedHabit:
    habit_id: str
    kind: str
    title: str
    explanation: str
    suggestion: str
    occurrences: int
    confidence: float
    requires_approval: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class AdaptiveMemoryStore:
    """100% local SQLite + FTS5 store for adaptive preferences, workflows, and usage events."""

    def __init__(self, base_dir: Path | None = None, db_path: Path | None = None) -> None:
        self.base_dir = Path(base_dir).resolve() if base_dir is not None else sios_home().resolve()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = Path(db_path).resolve() if db_path is not None else (self.base_dir / "adaptive_memory.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memory_items (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    key TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    tags TEXT NOT NULL DEFAULT '',
                    frequency INTEGER NOT NULL DEFAULT 1,
                    confidence REAL NOT NULL DEFAULT 1.0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'user'
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_items_fts USING fts5(
                    item_id UNINDEXED,
                    kind,
                    key,
                    title,
                    content,
                    tags,
                    tokenize='unicode61'
                );
                CREATE TABLE IF NOT EXISTS usage_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    target TEXT NOT NULL,
                    workspace TEXT NOT NULL DEFAULT '',
                    hour_of_day INTEGER NOT NULL,
                    day_of_week INTEGER NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    occurred_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_usage_events_time ON usage_events(occurred_at);
                CREATE INDEX IF NOT EXISTS idx_memory_items_kind ON memory_items(kind, updated_at);
                """
            )
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> MemoryItem:
        raw_tags = str(row["tags"] or "")
        tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
        return MemoryItem(
            id=str(row["id"]),
            kind=str(row["kind"]),
            key=str(row["key"]),
            title=str(row["title"]),
            content=str(row["content"]),
            tags=tags,
            frequency=int(row["frequency"]),
            confidence=round(float(row["confidence"]), 3),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            source=str(row["source"]),
        )

    def upsert_item(
        self,
        kind: str,
        title: str,
        content: str,
        *,
        key: str = "",
        tags: tuple[str, ...] | list[str] = (),
        confidence: float = 1.0,
        source: str = "user",
        item_id: str | None = None,
    ) -> MemoryItem:
        clean_kind = (kind or "").strip().lower()
        if clean_kind not in VALID_ITEM_KINDS:
            raise ValueError(f"Unsupported memory kind: {kind!r}")
        clean_title = (title or "").strip()[:200]
        clean_content = (content or "").strip()[:2000]
        clean_key = (key or "").strip().lower()[:120]
        clean_tags = [str(t).strip().lower()[:40] for t in tags if str(t).strip()]
        if not clean_title and not clean_content:
            raise ValueError("Memory item requires a title or content.")
        scrub_secret_check(clean_key, clean_title, clean_content, clean_tags)
        clamped_conf = max(0.0, min(1.0, float(confidence)))
        tags_str = ",".join(dict.fromkeys(clean_tags))
        now = _utc_now_iso()

        with self._connect() as conn:
            existing: sqlite3.Row | None = None
            if item_id:
                existing = conn.execute("SELECT * FROM memory_items WHERE id = ?", (item_id,)).fetchone()
            elif clean_key:
                existing = conn.execute(
                    "SELECT * FROM memory_items WHERE kind = ? AND key = ?",
                    (clean_kind, clean_key),
                ).fetchone()
            if existing is not None:
                mid = str(existing["id"])
                new_freq = int(existing["frequency"]) + 1
                conn.execute(
                    """
                    UPDATE memory_items
                    SET title = ?, content = ?, tags = ?, frequency = ?,
                        confidence = ?, updated_at = ?, source = ?
                    WHERE id = ?
                    """,
                    (clean_title, clean_content, tags_str, new_freq, clamped_conf, now, source, mid),
                )
                conn.execute("DELETE FROM memory_items_fts WHERE item_id = ?", (mid,))
                conn.execute(
                    "INSERT INTO memory_items_fts(item_id, kind, key, title, content, tags) VALUES (?, ?, ?, ?, ?, ?)",
                    (mid, clean_kind, clean_key, clean_title, clean_content, tags_str),
                )
                row = conn.execute("SELECT * FROM memory_items WHERE id = ?", (mid,)).fetchone()
                return self._row_to_item(row)

            mid = (item_id or f"mem_{uuid.uuid4().hex[:12]}").strip()
            conn.execute(
                """
                INSERT INTO memory_items(
                    id, kind, key, title, content, tags, frequency, confidence, created_at, updated_at, source
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (mid, clean_kind, clean_key, clean_title, clean_content, tags_str, clamped_conf, now, now, source),
            )
            conn.execute(
                "INSERT INTO memory_items_fts(item_id, kind, key, title, content, tags) VALUES (?, ?, ?, ?, ?, ?)",
                (mid, clean_kind, clean_key, clean_title, clean_content, tags_str),
            )
            row = conn.execute("SELECT * FROM memory_items WHERE id = ?", (mid,)).fetchone()
            return self._row_to_item(row)

    def record_event(
        self,
        event_type: str,
        target: str,
        *,
        workspace: str = "",
        occurred_at: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        clean_type = (event_type or "").strip().lower()
        if clean_type not in VALID_EVENT_TYPES:
            raise ValueError(f"Unsupported event_type: {event_type!r}")
        clean_target = (target or "").strip()[:160]
        clean_ws = (workspace or "").strip()[:80]
        if not clean_target:
            raise ValueError("Usage event target cannot be empty.")
        meta = dict(metadata or {})
        scrub_secret_check(clean_target, clean_ws, meta)
        ts = occurred_at or _utc_now_iso()
        dt = _parse_iso_utc(ts)
        meta_json = json.dumps(meta, sort_keys=True, ensure_ascii=False)[:1000]
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO usage_events(
                    event_type, target, workspace, hour_of_day, day_of_week, metadata_json, occurred_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (clean_type, clean_target, clean_ws, dt.hour, dt.weekday(), meta_json, ts),
            )
            return int(cur.lastrowid or 0)

    def get_item(self, item_id: str) -> MemoryItem | None:
        mid = (item_id or "").strip()
        if not mid:
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM memory_items WHERE id = ?", (mid,)).fetchone()
            return self._row_to_item(row) if row is not None else None

    def list_items(self, *, kind: str | None = None, limit: int = 50) -> list[MemoryItem]:
        lim = max(1, min(500, int(limit)))
        with self._connect() as conn:
            if kind:
                rows = conn.execute(
                    "SELECT * FROM memory_items WHERE kind = ? ORDER BY updated_at DESC, frequency DESC LIMIT ?",
                    (kind.strip().lower(), lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM memory_items ORDER BY updated_at DESC, frequency DESC LIMIT ?",
                    (lim,),
                ).fetchall()
            return [self._row_to_item(r) for r in rows]

    def list_events(self, *, event_type: str | None = None, limit: int = 500) -> list[UsageEvent]:
        lim = max(1, min(2000, int(limit)))
        with self._connect() as conn:
            if event_type:
                rows = conn.execute(
                    "SELECT * FROM usage_events WHERE event_type = ? ORDER BY occurred_at ASC, id ASC LIMIT ?",
                    (event_type.strip().lower(), lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM usage_events ORDER BY occurred_at ASC, id ASC LIMIT ?",
                    (lim,),
                ).fetchall()
        out: list[UsageEvent] = []
        for r in rows:
            try:
                meta = json.loads(str(r["metadata_json"] or "{}"))
            except json.JSONDecodeError:
                meta = {}
            out.append(
                UsageEvent(
                    id=int(r["id"]),
                    event_type=str(r["event_type"]),
                    target=str(r["target"]),
                    workspace=str(r["workspace"]),
                    hour_of_day=int(r["hour_of_day"]),
                    day_of_week=int(r["day_of_week"]),
                    metadata=meta if isinstance(meta, dict) else {},
                    occurred_at=str(r["occurred_at"]),
                )
            )
        return out

    def search(self, query: str, *, kind: str | None = None, limit: int = 25) -> list[MemoryItem]:
        q = (query or "").strip()
        lim = max(1, min(100, int(limit)))
        if not q:
            return self.list_items(kind=kind, limit=lim)
        tokens = _FTS_TOKEN_RE.findall(q)
        with self._connect() as conn:
            if tokens:
                fts_query = " AND ".join(f'"{tok}"*' for tok in tokens[:8])
                try:
                    if kind:
                        rows = conn.execute(
                            """
                            SELECT m.* FROM memory_items_fts f
                            JOIN memory_items m ON m.id = f.item_id
                            WHERE memory_items_fts MATCH ? AND m.kind = ?
                            ORDER BY bm25(memory_items_fts), m.frequency DESC
                            LIMIT ?
                            """,
                            (fts_query, kind.strip().lower(), lim),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            """
                            SELECT m.* FROM memory_items_fts f
                            JOIN memory_items m ON m.id = f.item_id
                            WHERE memory_items_fts MATCH ?
                            ORDER BY bm25(memory_items_fts), m.frequency DESC
                            LIMIT ?
                            """,
                            (fts_query, lim),
                        ).fetchall()
                    if rows:
                        return [self._row_to_item(r) for r in rows]
                except sqlite3.OperationalError:
                    pass
            like = f"%{q.lower()}%"
            if kind:
                rows = conn.execute(
                    """
                    SELECT * FROM memory_items
                    WHERE kind = ? AND (lower(title) LIKE ? OR lower(content) LIKE ? OR lower(key) LIKE ? OR lower(tags) LIKE ?)
                    ORDER BY frequency DESC, updated_at DESC LIMIT ?
                    """,
                    (kind.strip().lower(), like, like, like, like, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM memory_items
                    WHERE lower(title) LIKE ? OR lower(content) LIKE ? OR lower(key) LIKE ? OR lower(tags) LIKE ?
                    ORDER BY frequency DESC, updated_at DESC LIMIT ?
                    """,
                    (like, like, like, like, lim),
                ).fetchall()
            return [self._row_to_item(r) for r in rows]

    def delete_item(self, item_id: str) -> bool:
        mid = (item_id or "").strip()
        if not mid:
            return False
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM memory_items WHERE id = ?", (mid,))
            conn.execute("DELETE FROM memory_items_fts WHERE item_id = ?", (mid,))
            return cur.rowcount > 0

    def clear_all(self) -> dict[str, int]:
        with self._connect() as conn:
            c_items = conn.execute("DELETE FROM memory_items").rowcount
            conn.execute("DELETE FROM memory_items_fts")
            c_events = conn.execute("DELETE FROM usage_events").rowcount
        return {"items_cleared": int(c_items), "events_cleared": int(c_events)}

    def stats(self) -> dict[str, Any]:
        by_kind: dict[str, int] = {k: 0 for k in sorted(VALID_ITEM_KINDS)}
        with self._connect() as conn:
            for row in conn.execute("SELECT kind, COUNT(*) AS n FROM memory_items GROUP BY kind"):
                by_kind[str(row["kind"])] = int(row["n"])
            ev_row = conn.execute("SELECT COUNT(*) AS n FROM usage_events").fetchone()
            last_row = conn.execute("SELECT MAX(updated_at) AS ts FROM memory_items").fetchone()
        db_bytes = self.db_path.stat().st_size if self.db_path.is_file() else 0
        return {
            "total_items": sum(by_kind.values()),
            "by_kind": by_kind,
            "total_events": int(ev_row["n"]) if ev_row else 0,
            "last_updated": str(last_row["ts"] or "") if last_row else "",
            "db_path": str(self.db_path),
            "db_bytes": int(db_bytes),
        }

    @staticmethod
    def _contains_secret_path(text: str) -> bool:
        try:
            from sios.security.guard import is_secret_path
        except ImportError:
            return False
        if is_secret_path(text)[0]:
            return True
        for tok in re.findall(r"(?:~|/)[\w./~_-]+|\.[a-z0-9_-]+(?:/[\w./_-]+)+", text, re.I):
            if is_secret_path(tok)[0]:
                return True
        return False

    def forget_matching(self, query: str) -> int:
        """Delete adaptive memory items matching a natural-language query."""
        raw = (query or "").strip()
        cleaned = re.sub(r"^(?:that|about|to)\s+", "", raw, flags=re.I).strip(" .!?\"'")
        needle = cleaned.lower()
        if not needle:
            return 0
        matched_ids: list[str] = []
        seen: set[str] = set()
        for item in self.list_items(limit=250):
            hay = " ".join([item.title, item.content, item.key, " ".join(item.tags)]).lower()
            if needle in hay or hay.strip() == needle:
                if item.id not in seen:
                    seen.add(item.id)
                    matched_ids.append(item.id)
        if not matched_ids:
            for item in self.search(cleaned, limit=25):
                if item.id not in seen:
                    seen.add(item.id)
                    matched_ids.append(item.id)
        removed = 0
        for mid in matched_ids:
            if self.delete_item(mid):
                removed += 1
        return removed

    def context_summary(self, max_chars: int = 600) -> str:
        """Compact read-only summary for Agent._context() without secret-path leakage."""
        items = [
            i for i in self.list_items(limit=20)
            if not contains_secret(i.content)[0]
            and not self._contains_secret_path(i.content)
            and not self._contains_secret_path(i.title)
        ]
        habits = HabitLearner(self).detect(min_occurrences=3)[:3]
        parts: list[str] = []
        prefs = [i.content for i in items if i.kind == "preference"][:6]
        if prefs:
            parts.append("Adaptive preferences: " + "; ".join(prefs))
        facts = [i.content for i in items if i.kind == "fact"][:6]
        if facts:
            parts.append("Remembered facts: " + "; ".join(facts))
        wfs = [f"{i.title}: {i.content}" for i in items if i.kind in ("workflow", "shortcut")][:4]
        if wfs:
            parts.append("Learned workflows: " + "; ".join(wfs))
        if habits:
            parts.append("Observed habits: " + "; ".join(h.title for h in habits))
        return "\n".join(parts)[:max_chars]


class HabitLearner:
    """Deterministic local pattern detector for repeated routines and workspace habits."""

    def __init__(self, store: AdaptiveMemoryStore) -> None:
        self.store = store

    def detect(
        self,
        *,
        min_occurrences: int = 3,
        sequence_window_minutes: int = 30,
    ) -> list[LearnedHabit]:
        events = self.store.list_events(limit=1000)
        if not events:
            return []
        habits: list[LearnedHabit] = []
        habits.extend(self._detect_sequences(events, min_occurrences, sequence_window_minutes))
        habits.extend(self._detect_time_of_day(events, min_occurrences))
        habits.extend(self._detect_frequent_tools(events, max(min_occurrences, 4)))
        habits.sort(key=lambda h: (-h.confidence, -h.occurrences, h.habit_id))
        return habits[:20]

    def _detect_sequences(
        self,
        events: list[UsageEvent],
        min_occurrences: int,
        window_minutes: int,
    ) -> list[LearnedHabit]:
        pair_counts: Counter[tuple[str, str]] = Counter()
        max_delta = float(window_minutes) * 60.0
        for prev, curr in zip(events, events[1:]):
            if prev.target == curr.target:
                continue
            dt_prev = _parse_iso_utc(prev.occurred_at)
            dt_curr = _parse_iso_utc(curr.occurred_at)
            delta = (dt_curr - dt_prev).total_seconds()
            if 0.0 <= delta <= max_delta:
                pair_counts[(prev.target, curr.target)] += 1
        out: list[LearnedHabit] = []
        for (first, second), count in pair_counts.items():
            if count < min_occurrences:
                continue
            hid = "seq_" + hashlib.sha256(f"{first}->{second}".encode("utf-8")).hexdigest()[:10]
            conf = round(min(0.98, 0.55 + 0.1 * count), 2)
            out.append(
                LearnedHabit(
                    habit_id=hid,
                    kind="sequence",
                    title=f"Routine: {first} -> {second}",
                    explanation=f"Observed '{second}' right after '{first}' {count} times within {window_minutes} minutes.",
                    suggestion=f"Create a one-click shortcut to run '{first}' followed by '{second}'?",
                    occurrences=count,
                    confidence=conf,
                    requires_approval=True,
                )
            )
        return out

    def _detect_time_of_day(
        self,
        events: list[UsageEvent],
        min_occurrences: int,
    ) -> list[LearnedHabit]:
        by_key: dict[str, Counter[str]] = defaultdict(Counter)
        for ev in events:
            bucket = _time_bucket(ev.hour_of_day)
            label = f"workspace:{ev.workspace}" if ev.workspace else ev.target
            by_key[label][bucket] += 1
        out: list[LearnedHabit] = []
        for label, buckets in by_key.items():
            total = sum(buckets.values())
            top_bucket, top_count = buckets.most_common(1)[0]
            share = top_count / max(1, total)
            if top_count < min_occurrences or share < 0.60:
                continue
            hid = "tod_" + hashlib.sha256(f"{label}@{top_bucket}".encode("utf-8")).hexdigest()[:10]
            conf = round(min(0.96, 0.5 + 0.45 * share), 2)
            out.append(
                LearnedHabit(
                    habit_id=hid,
                    kind="time_of_day",
                    title=f"{top_bucket.capitalize()} preference: {label}",
                    explanation=f"Used '{label}' during the {top_bucket} {top_count} of {total} times ({int(share * 100)}%).",
                    suggestion=f"Suggest '{label}' automatically at the start of your {top_bucket} session?",
                    occurrences=top_count,
                    confidence=conf,
                    requires_approval=True,
                )
            )
        return out

    def _detect_frequent_tools(
        self,
        events: list[UsageEvent],
        min_occurrences: int,
    ) -> list[LearnedHabit]:
        counts: Counter[str] = Counter(
            ev.target for ev in events if ev.event_type in ("tool_use", "app_launch", "goal_run")
        )
        out: list[LearnedHabit] = []
        for target, count in counts.items():
            if count < min_occurrences:
                continue
            hid = "tool_" + hashlib.sha256(target.encode("utf-8")).hexdigest()[:10]
            conf = round(min(0.95, 0.5 + 0.08 * count), 2)
            out.append(
                LearnedHabit(
                    habit_id=hid,
                    kind="frequent_tool",
                    title=f"Preferred tool: {target}",
                    explanation=f"You launched or used '{target}' {count} times recently.",
                    suggestion=f"Pin '{target}' to quick actions for faster access?",
                    occurrences=count,
                    confidence=conf,
                    requires_approval=True,
                )
            )
        return out


class KnowledgeTransfer:
    """Model-agnostic, Ed25519-signed export/import using KeySealManager."""

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        seal_manager: KeySealManager | None = None,
    ) -> None:
        self.base_dir = Path(base_dir).resolve() if base_dir is not None else sios_home().resolve()
        self.seal_manager = seal_manager or KeySealManager(base_dir=self.base_dir)

    def _ensure_signing_key(self) -> tuple[Ed25519PrivateKey, str]:
        try:
            raw = self.seal_manager.unseal_key(SEALED_KEY_NAME, purpose=SEALED_KEY_PURPOSE)
            priv = Ed25519PrivateKey.from_private_bytes(raw)
        except (KeyUnsealError, ValueError):
            priv = Ed25519PrivateKey.generate()
            raw_priv = priv.private_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PrivateFormat.Raw,
                encryption_algorithm=serialization.NoEncryption(),
            )
            self.seal_manager.seal_key(SEALED_KEY_NAME, raw_priv, purpose=SEALED_KEY_PURPOSE)
        pub_bytes = priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return priv, base64.b64encode(pub_bytes).decode("ascii")

    def key_status(self) -> dict[str, Any]:
        env_path = self.seal_manager.keys_dir / f"{SEALED_KEY_NAME}.sealed.json"
        return {
            "sealed": env_path.is_file(),
            "key_name": SEALED_KEY_NAME,
            "backend": self.seal_manager.backend_name,
        }

    @staticmethod
    def _canonical_digest(payload: dict[str, Any]) -> str:
        canon = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(canon).hexdigest()

    def export_bundle(
        self,
        store: AdaptiveMemoryStore,
        output_path: Path | str,
        *,
        source_model: str = "",
    ) -> dict[str, Any]:
        items = store.list_items(limit=500)
        safe_items: list[dict[str, Any]] = []
        for item in sorted(items, key=lambda i: i.id):
            d = item.to_dict()
            scrub_secret_check(d.get("key"), d.get("title"), d.get("content"), d.get("tags"))
            safe_items.append(d)
        habits = [h.to_dict() for h in HabitLearner(store).detect()]
        payload: dict[str, Any] = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "model_agnostic": True,
            "exported_at": _utc_now_iso(),
            "source_model": str(source_model or "").strip()[:128],
            "item_count": len(safe_items),
            "habit_count": len(habits),
            "items": safe_items,
            "habits": habits,
        }
        digest = self._canonical_digest(payload)
        priv, pub_b64 = self._ensure_signing_key()
        sig_bytes = priv.sign(f"sios-knowledge-v1:{digest}".encode("utf-8"))
        envelope: dict[str, Any] = {
            "payload": payload,
            "content_sha256": digest,
            "signature": {
                "alg": "Ed25519",
                "public_key_b64": pub_b64,
                "signature_b64": base64.b64encode(sig_bytes).decode("ascii"),
                "key_backend": self.seal_manager.backend_name,
            },
        }
        dest = Path(output_path).resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        write_atomic_json(dest, envelope, keep_backup=False, mode=0o600)
        return {
            "ok": True,
            "bundle_path": str(dest),
            "content_sha256": digest,
            "public_key_b64": pub_b64,
            "key_backend": self.seal_manager.backend_name,
            "item_count": len(safe_items),
            "habit_count": len(habits),
            "signature_verified": True,
        }

    def verify_bundle(
        self,
        bundle_path: Path | str,
        *,
        expected_public_key_b64: str | None = None,
        require_local_key: bool = False,
    ) -> dict[str, Any]:
        p = Path(bundle_path)
        if not p.is_file():
            return {"verified": False, "reason": "Bundle file does not exist."}
        size = p.stat().st_size
        if size <= 0 or size > MAX_BUNDLE_BYTES:
            return {"verified": False, "reason": f"Bundle size {size} exceeds allowed bounds (1..{MAX_BUNDLE_BYTES} bytes)."}
        try:
            envelope = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            return {"verified": False, "reason": f"Malformed bundle JSON: {exc}"}
        if not isinstance(envelope, dict):
            return {"verified": False, "reason": "Bundle root must be a JSON object."}
        payload = envelope.get("payload")
        digest = str(envelope.get("content_sha256") or "")
        sig = envelope.get("signature")
        if not isinstance(payload, dict) or not isinstance(sig, dict):
            return {"verified": False, "reason": "Missing payload or signature block."}
        if payload.get("schema_version") != BUNDLE_SCHEMA_VERSION or payload.get("format") != BUNDLE_FORMAT:
            return {"verified": False, "reason": "Unsupported bundle schema or format."}
        if sig.get("alg") != "Ed25519":
            return {"verified": False, "reason": "Unsupported or missing signature algorithm."}
        computed = self._canonical_digest(payload)
        if not digest or not hmac.compare_digest(computed, digest):
            return {"verified": False, "reason": "SHA-256 content digest mismatch (bundle tampered)."}
        pub_b64 = str(sig.get("public_key_b64") or "")
        sig_b64 = str(sig.get("signature_b64") or "")
        if not pub_b64 or not sig_b64:
            return {"verified": False, "reason": "Unsigned bundle (missing public key or signature)."}
        if expected_public_key_b64 and not hmac.compare_digest(pub_b64, expected_public_key_b64):
            return {"verified": False, "reason": "Bundle public key does not match expected key."}
        if require_local_key:
            try:
                _, local_pub = self._ensure_signing_key()
            except (KeyUnsealError, ValueError):
                return {"verified": False, "reason": "Local sealed signing key unavailable."}
            if not hmac.compare_digest(pub_b64, local_pub):
                return {"verified": False, "reason": "Bundle was not signed by this machine's sealed key."}
        try:
            pub_bytes = base64.b64decode(pub_b64.encode("ascii"), validate=True)
            sig_bytes = base64.b64decode(sig_b64.encode("ascii"), validate=True)
            pub = Ed25519PublicKey.from_public_bytes(pub_bytes)
            pub.verify(sig_bytes, f"sios-knowledge-v1:{digest}".encode("utf-8"))
        except (ValueError, InvalidSignature):
            return {"verified": False, "reason": "Ed25519 signature verification failed."}
        items = payload.get("items")
        if not isinstance(items, list):
            return {"verified": False, "reason": "Bundle items field must be a list."}
        try:
            for item in items:
                if not isinstance(item, dict):
                    return {"verified": False, "reason": "Malformed memory item in bundle."}
                scrub_secret_check(item.get("key"), item.get("title"), item.get("content"), item.get("tags"))
        except SecretRejectedError as exc:
            return {"verified": False, "reason": f"Bundle contains blocked secret material: {exc}"}
        return {
            "verified": True,
            "content_sha256": digest,
            "public_key_b64": pub_b64,
            "item_count": len(items),
            "habit_count": len(payload.get("habits") or []),
            "source_model": str(payload.get("source_model") or ""),
            "exported_at": str(payload.get("exported_at") or ""),
            "payload": payload,
        }

    def import_bundle(
        self,
        store: AdaptiveMemoryStore,
        bundle_path: Path | str,
        *,
        target_model: str = "",
        expected_public_key_b64: str | None = None,
        require_local_key: bool = False,
    ) -> dict[str, Any]:
        check = self.verify_bundle(
            bundle_path,
            expected_public_key_b64=expected_public_key_b64,
            require_local_key=require_local_key,
        )
        if not check.get("verified"):
            raise BundleVerificationError(str(check.get("reason") or "Bundle verification failed."))
        payload = check["payload"]
        imported = 0
        for raw in payload.get("items") or []:
            kind = str(raw.get("kind") or "fact").strip().lower()
            if kind not in VALID_ITEM_KINDS:
                kind = "fact"
            store.upsert_item(
                kind=kind,
                title=str(raw.get("title") or ""),
                content=str(raw.get("content") or ""),
                key=str(raw.get("key") or ""),
                tags=list(raw.get("tags") or []),
                confidence=float(raw.get("confidence", 1.0)),
                source=str(raw.get("source") or "knowledge_transfer"),
                item_id=str(raw.get("id") or "") or None,
            )
            imported += 1
        if target_model or payload.get("source_model"):
            store.record_event(
                "model_transfer",
                str(target_model or payload.get("source_model") or "local_model"),
                metadata={"from": str(payload.get("source_model") or ""), "items": imported},
            )
        return {
            "ok": True,
            "verified": True,
            "imported_items": imported,
            "habit_count": int(check.get("habit_count", 0)),
            "content_sha256": check["content_sha256"],
            "source_model": check.get("source_model", ""),
            "target_model": target_model,
        }
