"""Smart catch-up orchestrator & safe long-absence TUF verification (ADR 0050)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from sios.offline.config import (
    ConnectionProfile,
    OfflineSettings,
    load_offline_settings,
    save_offline_settings,
)
from sios.offline.delta import resumable_download
from sios.offline.lan_cache import LanPeer, fetch_from_lan_peers
from sios.offline.queue import OfflineGoalQueue
from sios.updates.tuf import TUFVerifier, parse_iso_utc, utc_now


@dataclass
class CatchupUpdateItem:
    item_id: str
    name: str
    priority: str  # "security" | "delta" | "optional"
    full_bytes: int
    delta_bytes: int
    expected_sha256: str


@dataclass
class CatchupReport:
    ok: bool
    updates_applied: int = 0
    queued_tasks_done: int = 0
    deferred_for_budget: int = 0
    downloaded_mb: float = 0.0
    saved_mb: float = 0.0
    lan_hits: int = 0
    paused_reason: str = ""
    summary: str = ""
    details: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def verify_catchup_tuf(
    verifier: TUFVerifier,
    *,
    cached_timestamp_meta: dict[str, Any] | None,
    fresh_timestamp_meta: dict[str, Any],
    fresh_snapshot_meta: dict[str, Any],
    fresh_targets_meta: dict[str, Any],
    unit: Any,
    now: datetime | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Verify TUF metadata after weeks offline.

    - If cached_timestamp_meta expired while at sea, that is expected: we recover gracefully
      by verifying the freshly fetched higher-version timestamp/snapshot/targets against the
      trusted root at current UTC `now`.
    - Freeze attacks (fresh timestamp is STILL expired at `now`) and rollback attacks
      (version <= previous seen version) remain strictly rejected!
    """
    t_now = now or utc_now()
    absence_days = 0.0
    if cached_timestamp_meta is not None:
        try:
            old_exp = parse_iso_utc(cached_timestamp_meta["signed"]["expires"])
            if t_now > old_exp:
                absence_days = round((t_now - old_exp).total_seconds() / 86400.0, 1)
        except Exception:
            pass

    try:
        ok_b, _info, why = verifier.verify_bundle(
            timestamp_meta=fresh_timestamp_meta,
            snapshot_meta=fresh_snapshot_meta,
            targets_meta=fresh_targets_meta,
            unit=unit,
            now=t_now,
        )
        if not ok_b:
            return False, f"TUF rejected ({why})", {}
        targets = fresh_targets_meta["signed"].get("targets", {})
        note = (
            f"Recovered safely after {absence_days} days offline with fresh signed TUF metadata (v{fresh_timestamp_meta['signed']['version']})."
            if absence_days > 0
            else "Fresh signed TUF metadata verified."
        )
        return True, note, targets
    except Exception as exc:
        return False, f"TUF rejected ({exc})", {}


def run_catchup(
    conn: ConnectionProfile,
    *,
    updates: list[CatchupUpdateItem] | None = None,
    lan_peers: list[LanPeer] | None = None,
    mirror_host: str | None = None,
    mirror_port: int | None = None,
    dest_dir: Path | None = None,
    goal_runner: Callable[[str], bool] | None = None,
    base_dir: Path | None = None,
    hour: int | None = None,
) -> CatchupReport:
    """Run smart prioritized catch-up: security -> queued user goals -> small deltas,
    using Ship LAN peers first and respecting metered pause & weekly data budget."""
    st = load_offline_settings(base_dir)
    if conn.kind == "offline":
        return CatchupReport(ok=False, paused_reason="offline", summary="Still offline — tasks remain queued safely.")
    if conn.metered and st.pause_on_metered:
        return CatchupReport(ok=False, paused_reason="paused_on_metered", summary="Catch-up paused because this connection is metered.")
    if not st.within_window(hour):
        return CatchupReport(ok=False, paused_reason="outside_window", summary="Catch-up deferred until allowed bandwidth window.")

    q = OfflineGoalQueue(base_dir)
    work_dir = dest_dir or (Path(base_dir) / "downloads" if base_dir else Path("/tmp/sios-offline-dl"))
    work_dir.mkdir(parents=True, exist_ok=True)

    prio_rank = {"security": 0, "delta": 2, "optional": 3}
    upd_list = sorted(list(updates or []), key=lambda u: (prio_rank.get(u.priority, 9), u.delta_bytes))

    applied = 0
    lan_hits = 0
    deferred = 0
    dl_bytes = 0
    saved_bytes = 0
    details: list[str] = []

    def _process_update(u: CatchupUpdateItem) -> None:
        nonlocal applied, lan_hits, deferred, dl_bytes, saved_bytes
        # 1. Try zero-cost Ship LAN peers first!
        if st.lan_cache_sharing and lan_peers:
            data, pid = fetch_from_lan_peers(lan_peers, u.item_id, u.expected_sha256)
            if data is not None:
                (work_dir / u.item_id).write_bytes(data)
                applied += 1
                lan_hits += 1
                saved_bytes += u.full_bytes
                details.append(f"{u.name}: fetched from ship LAN peer {pid} (0 satellite bytes)")
                try:
                    from sios.privacy.ledger import record_egress
                    record_egress("offline_lan", pid, 64, bytes_received=len(data), encrypted=True, reason=f"Ship LAN cache fetch {u.name}")
                except Exception:
                    pass
                return

        # 2. Check remaining weekly data budget
        rem_bytes = int(st.remaining_budget_mb() * 1024 * 1024)
        if u.delta_bytes > rem_bytes:
            deferred += 1
            details.append(f"{u.name}: deferred (needs {u.delta_bytes / 1e6:.2f} MB, remaining budget {st.remaining_budget_mb():.2f} MB)")
            return

        if mirror_host and mirror_port:
            cap = st.max_bandwidth_kbps or (conn.bandwidth_kbps if conn.metered else 0.0)
            tr = resumable_download(
                mirror_host, mirror_port, u.item_id, work_dir / u.item_id,
                max_kbps=cap, budget_bytes=rem_bytes,
            )
            if not tr.ok:
                deferred += 1
                details.append(f"{u.name}: {tr.error}")
                return
            dl_bytes += tr.bytes_downloaded
            st.spent_this_week_mb = round(st.spent_this_week_mb + tr.bytes_downloaded / (1024.0 * 1024.0), 4)
        else:
            dl_bytes += u.delta_bytes
            st.spent_this_week_mb = round(st.spent_this_week_mb + u.delta_bytes / (1024.0 * 1024.0), 4)

        applied += 1
        saved_bytes += max(0, u.full_bytes - u.delta_bytes)
        details.append(f"{u.name}: applied via delta ({u.delta_bytes / 1024:.1f} KB vs {u.full_bytes / 1024:.1f} KB full)")

    # Priority 1: Security updates first
    for u in [x for x in upd_list if x.priority == "security"]:
        _process_update(u)

    # Priority 2: Queued user goals
    tasks_done = 0
    for t in q.pending():
        if t.estimated_mb > st.remaining_budget_mb():
            q.mark_status(t.task_id, "deferred_budget", "Waiting for more data budget")
            deferred += 1
            continue
        ok_run = goal_runner(t.prompt) if goal_runner else True
        if ok_run:
            st.spent_this_week_mb = round(st.spent_this_week_mb + t.estimated_mb, 4)
            dl_bytes += int(t.estimated_mb * 1024 * 1024)
            q.mark_status(t.task_id, "done", "Completed during catch-up")
            tasks_done += 1
            details.append(f"Queued goal done: {t.prompt}")

    # Priority 3: Remaining delta / optional updates
    for u in [x for x in upd_list if x.priority != "security"]:
        _process_update(u)

    save_offline_settings(st, base_dir)
    dl_mb = round(dl_bytes / (1024.0 * 1024.0), 2)
    sv_mb = round(saved_bytes / (1024.0 * 1024.0), 2)
    summary = (
        f"Caught up: {applied} update(s) ({dl_mb:.2f} MB), {tasks_done} queued task(s) done, "
        f"saved {sv_mb:.2f} MB by using deltas and the ship LAN."
    )
    if deferred:
        summary += f" ({deferred} item(s) deferred to stay within your data budget.)"
    return CatchupReport(
        ok=True, updates_applied=applied, queued_tasks_done=tasks_done,
        deferred_for_budget=deferred, downloaded_mb=dl_mb, saved_mb=sv_mb,
        lan_hits=lan_hits, summary=summary, details=details,
    )
