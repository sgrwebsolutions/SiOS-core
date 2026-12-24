"""Observe stage: local, redacted, bounded private telemetry store for SiOS.

Collects operational signals without ever storing personal data, file contents,
credentials, usernames, or raw user prompts:
  - goal_failure
  - goal_retry
  - slow_step
  - user_cancel
  - user_undo
  - helper_event
  - app_crash
  - launch_time
  - comfort_breach

Stored in $SIOS_HOME/telemetry/events.jsonl with strict ring-buffer caps
(max events + max bytes) so it never grows unbounded on weak hardware.
"""

from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.paths import ensure_home, sios_home

SIGNAL_TYPES = frozenset({
    "goal_failure",
    "goal_retry",
    "slow_step",
    "user_cancel",
    "user_undo",
    "helper_event",
    "app_crash",
    "launch_time",
    "comfort_breach",
})

DEFAULT_MAX_EVENTS = 1000
DEFAULT_MAX_BYTES = 512 * 1024  # 512 KB hard cap

# Strict PII & secret redaction patterns
_RE_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_RE_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_RE_HOME_UNIX = re.compile(r"/(?:home|Users)/[^/\s'\"]+")
_RE_HOME_WIN = re.compile(r"[A-Za-z]:\\Users\\[^\\\s'\"]+")
_RE_TOKEN = re.compile(
    r"(?i)(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9]{16,}|"
    r"Bearer\s+[A-Za-z0-9._~+/-]{12,}|(?:token|password|passwd|secret|api[_-]?key)\s*[=:]\s*\S+)"
)
_RE_URL_QUERY = re.compile(r"(https?://[^\s?]+)\?[^\s'\"]+")


def redact_text(text: str, *, max_len: int = 200) -> str:
    """Scrub personal paths, emails, IPs, tokens, and query strings from a string."""
    s = str(text)
    s = _RE_TOKEN.sub("[REDACTED_SECRET]", s)
    s = _RE_EMAIL.sub("[REDACTED_EMAIL]", s)
    s = _RE_HOME_UNIX.sub("/home/[USER]", s)
    s = _RE_HOME_WIN.sub(lambda _m: "C:\\Users\\[USER]", s)
    s = _RE_IPV4.sub("[REDACTED_IP]", s)
    s = _RE_URL_QUERY.sub(r"\1?[REDACTED]", s)
    # Also redact current OS username if non-trivial
    user = os.environ.get("USER") or os.environ.get("USERNAME") or ""
    if len(user) >= 3 and user.lower() not in {"root", "box", "user", "sios"}:
        s = re.sub(r"\b" + re.escape(user) + r"\b", "[USER]", s)
    if len(s) > max_len:
        s = s[: max_len - 1] + "…"
    return s


def redact_dict(data: dict[str, Any] | None) -> dict[str, Any]:
    """Recursively redact a small metadata dictionary; drop sensitive keys."""
    if not isinstance(data, dict):
        return {}
    banned_keys = {"password", "token", "secret", "api_key", "raw_prompt", "file_content", "cookie", "authorization"}
    out: dict[str, Any] = {}
    for k, v in list(data.items())[:16]:
        ks = str(k)[:48]
        if ks.lower() in banned_keys:
            out[ks] = "[REDACTED]"
            continue
        if isinstance(v, (int, float, bool)) or v is None:
            out[ks] = v
        elif isinstance(v, str):
            out[ks] = redact_text(v, max_len=160)
        elif isinstance(v, list):
            out[ks] = [redact_text(x, max_len=80) if isinstance(x, str) else x for x in v[:8] if isinstance(x, (str, int, float, bool))]
        elif isinstance(v, dict):
            out[ks] = redact_dict(v)
        else:
            out[ks] = redact_text(str(v), max_len=120)
    return out


@dataclass
class TelemetryEvent:
    signal: str
    component: str
    timestamp: str
    duration_ms: float | None = None
    ok: bool = True
    error_code: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PainPoint:
    fingerprint: str
    signal: str
    component: str
    count: int
    severity: float
    avg_duration_ms: float | None = None
    sample_error: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class TelemetryStore:
    """Bounded, redacted local JSONL telemetry store."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        max_events: int = DEFAULT_MAX_EVENTS,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        if path is None:
            ensure_home()
            path = sios_home() / "telemetry" / "events.jsonl"
        self.path = Path(path)
        self.max_events = max(10, int(max_events))
        self.max_bytes = max(2048, int(max_bytes))

    def record(
        self,
        signal: str,
        component: str,
        *,
        duration_ms: float | None = None,
        ok: bool = True,
        error_code: str = "",
        meta: dict[str, Any] | None = None,
        timestamp: str | None = None,
    ) -> TelemetryEvent:
        if signal not in SIGNAL_TYPES:
            raise ValueError(f"Unknown telemetry signal: {signal!r}")
        ev = TelemetryEvent(
            signal=signal,
            component=redact_text(component, max_len=80),
            timestamp=timestamp or datetime.now(timezone.utc).isoformat(timespec="seconds"),
            duration_ms=round(float(duration_ms), 2) if duration_ms is not None else None,
            ok=bool(ok),
            error_code=redact_text(error_code, max_len=120),
            meta=redact_dict(meta),
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(ev.to_dict(), sort_keys=True, ensure_ascii=False) + "\n"
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line)
        self._enforce_bounds()
        return ev

    def _enforce_bounds(self) -> None:
        if not self.path.is_file():
            return
        try:
            size = self.path.stat().st_size
            raw_lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        if len(raw_lines) <= self.max_events and size <= self.max_bytes:
            return
        # Keep newest lines that fit both max_events and max_bytes
        kept = raw_lines[-self.max_events :]
        while kept and sum(len(l.encode("utf-8")) + 1 for l in kept) > self.max_bytes:
            kept.pop(0)
        tmp = self.path.with_suffix(".jsonl.tmp")
        tmp.write_text(("\n".join(kept) + "\n") if kept else "", encoding="utf-8")
        os.replace(tmp, self.path)

    def read_events(self, *, limit: int = 200, signal: str | None = None) -> list[TelemetryEvent]:
        if not self.path.is_file():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        out: list[TelemetryEvent] = []
        for ln in lines:
            if not ln.strip():
                continue
            try:
                d = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if signal and d.get("signal") != signal:
                continue
            out.append(
                TelemetryEvent(
                    signal=str(d.get("signal", "")),
                    component=str(d.get("component", "")),
                    timestamp=str(d.get("timestamp", "")),
                    duration_ms=d.get("duration_ms"),
                    ok=bool(d.get("ok", True)),
                    error_code=str(d.get("error_code", "")),
                    meta=dict(d.get("meta") or {}),
                )
            )
        return out[-limit:]

    def clear(self) -> None:
        if self.path.is_file():
            self.path.unlink()

    def summarize(self) -> dict[str, Any]:
        events = self.read_events(limit=self.max_events)
        by_signal: dict[str, int] = defaultdict(int)
        by_component: dict[str, int] = defaultdict(int)
        for ev in events:
            by_signal[ev.signal] += 1
            by_component[ev.component] += 1
        return {
            "total_events": len(events),
            "bytes": self.path.stat().st_size if self.path.is_file() else 0,
            "by_signal": dict(by_signal),
            "by_component": dict(by_component),
        }

    def detect_pain_points(
        self,
        *,
        min_count: int = 2,
        slow_threshold_ms: float = 1500.0,
    ) -> list[PainPoint]:
        """Aggregate recent events into ranked actionable pain points."""
        events = self.read_events(limit=self.max_events)
        groups: dict[tuple[str, str], list[TelemetryEvent]] = defaultdict(list)
        for ev in events:
            if ev.signal in {"slow_step", "launch_time"}:
                if ev.duration_ms is not None and ev.duration_ms >= slow_threshold_ms:
                    groups[(ev.signal, ev.component)].append(ev)
            elif ev.signal in {
                "goal_failure",
                "goal_retry",
                "user_cancel",
                "user_undo",
                "app_crash",
                "comfort_breach",
                "helper_event",
            }:
                groups[(ev.signal, ev.component)].append(ev)

        weights = {
            "goal_failure": 3.0,
            "app_crash": 3.0,
            "comfort_breach": 2.5,
            "slow_step": 2.0,
            "launch_time": 1.8,
            "goal_retry": 1.5,
            "user_undo": 1.5,
            "user_cancel": 1.2,
            "helper_event": 1.0,
        }

        points: list[PainPoint] = []
        for (sig, comp), evs in groups.items():
            if len(evs) < min_count:
                continue
            durs = [e.duration_ms for e in evs if e.duration_ms is not None]
            avg_dur = round(sum(durs) / len(durs), 2) if durs else None
            err = next((e.error_code for e in reversed(evs) if e.error_code), "")
            meta = dict(evs[-1].meta) if evs else {}
            sev = round(len(evs) * weights.get(sig, 1.0), 2)
            points.append(
                PainPoint(
                    fingerprint=f"{sig}:{comp}",
                    signal=sig,
                    component=comp,
                    count=len(evs),
                    severity=sev,
                    avg_duration_ms=avg_dur,
                    sample_error=err,
                    meta=meta,
                )
            )
        points.sort(key=lambda p: (-p.severity, -p.count, p.fingerprint))
        return points


def record_signal(
    signal: str,
    component: str,
    *,
    duration_ms: float | None = None,
    ok: bool = True,
    error_code: str = "",
    meta: dict[str, Any] | None = None,
) -> TelemetryEvent | None:
    """Best-effort global helper so subsystems can record signals safely."""
    try:
        return TelemetryStore().record(
            signal,
            component,
            duration_ms=duration_ms,
            ok=ok,
            error_code=error_code,
            meta=meta,
        )
    except Exception:
        return None
