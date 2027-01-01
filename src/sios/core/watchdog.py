"""Live Self-Healing OS Watchdog with real Linux /proc telemetry and bounded recovery (ADR 0076)."""

from __future__ import annotations

import json
import os
import socket
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal

from sios.core.atomic import (
    fsync_dir,
    read_json_with_recovery,
    recover_jsonl_tail,
    write_atomic_json,
)
from sios.paths import sios_home

if TYPE_CHECKING:
    from sios.security.broker import PermissionBroker

PressureLevel = Literal["normal", "elevated", "critical"]
ProbeFn = Callable[[], tuple[bool, str]]

_MODEL_STEP_DOWN: dict[str, str] = {
    "large": "medium",
    "medium": "small",
    "small": "tiny",
    "14b": "7b",
    "7b": "3b",
    "3b": "1.5b",
    "1.5b": "0.5b",
}

_PROTECTED_DIR_NAMES = frozenset(
    {
        "rewind",
        "security",
        "keys",
        "sealed",
        "backup",
        "backups",
        "improve",
        "memory",
        "privacy",
        "phone",
        "ants",
        "hive",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class MemoryTelemetry:
    total_mb: float
    available_mb: float
    used_percent: float
    swap_total_mb: float
    swap_free_mb: float
    pressure: PressureLevel
    source: str = "/proc/meminfo"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DiskTelemetry:
    mount_label: str
    path: str
    total_gb: float
    free_gb: float
    free_percent: float
    pressure: PressureLevel

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CpuThermalTelemetry:
    cores: int
    load_1m: float
    load_5m: float
    load_15m: float
    load_per_core: float
    max_temp_c: float | None
    thermal_sensors: list[dict[str, Any]] = field(default_factory=list)
    pressure: PressureLevel = "normal"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ServiceProbeResult:
    name: str
    healthy: bool
    detail: str
    latency_ms: float
    checked_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class WatchdogSnapshot:
    timestamp: str
    overall_status: str
    memory: MemoryTelemetry
    disks: list[DiskTelemetry]
    cpu: CpuThermalTelemetry
    services: list[ServiceProbeResult]
    recommended_model_tier: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "overall_status": self.overall_status,
            "memory": self.memory.to_dict(),
            "disks": [d.to_dict() for d in self.disks],
            "cpu": self.cpu.to_dict(),
            "services": [s.to_dict() for s in self.services],
            "recommended_model_tier": self.recommended_model_tier,
        }


def parse_meminfo_text(text: str, source: str = "/proc/meminfo") -> MemoryTelemetry:
    """Parse Linux /proc/meminfo contents into MemoryTelemetry."""
    values_kb: dict[str, float] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.strip().split()
        if not parts:
            continue
        try:
            values_kb[key.strip()] = float(parts[0])
        except ValueError:
            continue

    total_kb = max(values_kb.get("MemTotal", 0.0), 0.0)
    if "MemAvailable" in values_kb:
        avail_kb = max(values_kb["MemAvailable"], 0.0)
    else:
        avail_kb = max(
            values_kb.get("MemFree", 0.0)
            + values_kb.get("Buffers", 0.0)
            + values_kb.get("Cached", 0.0),
            0.0,
        )
    swap_total_kb = max(values_kb.get("SwapTotal", 0.0), 0.0)
    swap_free_kb = max(values_kb.get("SwapFree", 0.0), 0.0)

    total_mb = round(total_kb / 1024.0, 1)
    avail_mb = round(avail_kb / 1024.0, 1)
    used_pct = round(((total_kb - avail_kb) / total_kb) * 100.0, 1) if total_kb > 0 else 0.0

    pressure: PressureLevel = "normal"
    if total_mb > 0:
        if avail_mb < 512.0 or used_pct >= 92.0:
            pressure = "critical"
        elif avail_mb < 1536.0 or used_pct >= 82.0:
            pressure = "elevated"

    return MemoryTelemetry(
        total_mb=total_mb,
        available_mb=avail_mb,
        used_percent=used_pct,
        swap_total_mb=round(swap_total_kb / 1024.0, 1),
        swap_free_mb=round(swap_free_kb / 1024.0, 1),
        pressure=pressure,
        source=source,
    )


def collect_memory_telemetry(meminfo_path: Path = Path("/proc/meminfo")) -> MemoryTelemetry:
    """Read live Linux RAM and swap pressure from /proc/meminfo."""
    text = meminfo_path.read_text(encoding="utf-8", errors="replace")
    return parse_meminfo_text(text, source=str(meminfo_path))


def collect_disk_telemetry(path: Path | str, *, mount_label: str = "sios_home") -> DiskTelemetry:
    """Collect real filesystem capacity and pressure via os.statvfs."""
    target = Path(path)
    probe = target if target.exists() else target.parent
    st = os.statvfs(str(probe))
    block_size = st.f_frsize or st.f_bsize or 4096
    total_bytes = st.f_blocks * block_size
    free_bytes = st.f_bavail * block_size
    total_gb = round(total_bytes / (1024.0**3), 2)
    free_gb = round(free_bytes / (1024.0**3), 2)
    free_pct = round((free_bytes / total_bytes) * 100.0, 1) if total_bytes > 0 else 0.0

    pressure: PressureLevel = "normal"
    if total_bytes > 0:
        if free_gb < 1.0 or free_pct < 5.0:
            pressure = "critical"
        elif free_gb < 5.0 or free_pct < 12.0:
            pressure = "elevated"

    return DiskTelemetry(
        mount_label=mount_label,
        path=str(target),
        total_gb=total_gb,
        free_gb=free_gb,
        free_percent=free_pct,
        pressure=pressure,
    )


def collect_cpu_thermal_telemetry(
    thermal_root: Path = Path("/sys/class/thermal"),
) -> CpuThermalTelemetry:
    """Collect real CPU load averages, core count, and best-effort thermal sensors."""
    cores = max(int(os.cpu_count() or 1), 1)
    try:
        load_1m, load_5m, load_15m = os.getloadavg()
    except OSError:
        load_1m, load_5m, load_15m = 0.0, 0.0, 0.0
    load_per_core = round(load_1m / cores, 2)

    sensors: list[dict[str, Any]] = []
    max_temp: float | None = None
    if thermal_root.is_dir():
        try:
            zones = sorted(thermal_root.glob("thermal_zone*"))
        except OSError:
            zones = []
        for zone in zones[:16]:
            temp_file = zone / "temp"
            type_file = zone / "type"
            try:
                raw = temp_file.read_text(encoding="utf-8").strip()
                val = float(raw)
                temp_c = round(val / 1000.0 if abs(val) > 200.0 else val, 1)
                if -40.0 <= temp_c <= 150.0:
                    ztype = zone.name
                    if type_file.is_file():
                        ztype = type_file.read_text(encoding="utf-8").strip() or zone.name
                    sensors.append({"zone": zone.name, "type": ztype, "temp_c": temp_c})
                    if max_temp is None or temp_c > max_temp:
                        max_temp = temp_c
            except (OSError, ValueError):
                continue

    pressure: PressureLevel = "normal"
    if load_per_core >= 2.0 or (max_temp is not None and max_temp >= 90.0):
        pressure = "critical"
    elif load_per_core >= 1.25 or (max_temp is not None and max_temp >= 80.0):
        pressure = "elevated"

    return CpuThermalTelemetry(
        cores=cores,
        load_1m=round(load_1m, 2),
        load_5m=round(load_5m, 2),
        load_15m=round(load_15m, 2),
        load_per_core=load_per_core,
        max_temp_c=max_temp,
        thermal_sensors=sensors,
        pressure=pressure,
    )


def recommend_step_down_tier(current_tier: str, ram_pressure: PressureLevel) -> str | None:
    """Suggest a lighter local LLM tier when RAM pressure is elevated or critical."""
    if ram_pressure == "normal":
        return None
    norm = (current_tier or "3b").strip().lower()
    next_tier = _MODEL_STEP_DOWN.get(norm)
    if next_tier is None:
        return "1.5b" if ram_pressure == "critical" else None
    if ram_pressure == "critical":
        return _MODEL_STEP_DOWN.get(next_tier, next_tier) if norm in ("14b", "7b") else next_tier
    return next_tier


def _probe_tcp_local(host: str, port: int, timeout: float = 0.15) -> tuple[bool, str]:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, f"listening on {host}:{port}"
    except OSError as exc:
        return False, f"not reachable on {host}:{port} ({exc.__class__.__name__})"


def _default_probes(home: Path) -> dict[str, ProbeFn]:
    def probe_ollama() -> tuple[bool, str]:
        raw = os.environ.get("OLLAMA_HOST", "127.0.0.1:11434").replace("http://", "").replace("https://", "")
        host, _, port_s = raw.partition(":")
        try:
            port = int(port_s) if port_s else 11434
        except ValueError:
            port = 11434
        return _probe_tcp_local(host or "127.0.0.1", port)

    def probe_web_shell() -> tuple[bool, str]:
        ui_index = Path(__file__).resolve().parent.parent / "ui" / "web" / "index.html"
        if ui_index.is_file():
            return True, "Breath Evolved web shell assets ready"
        return False, "web shell index.html missing"

    def probe_rewind() -> tuple[bool, str]:
        rw_dir = home / "rewind"
        try:
            from sios.rewind.store import RewindStore

            snaps = RewindStore(rw_dir).load_index()
            return True, f"{len(snaps)} snapshot(s) indexed"
        except (ImportError, OSError, ValueError) as exc:
            return False, f"rewind unavailable: {exc}"

    def probe_ants() -> tuple[bool, str]:
        try:
            from sios.ants import settings as ants_settings

            level = ants_settings.get_level() if hasattr(ants_settings, "get_level") else "off"
            return True, f"ants level={level}"
        except (ImportError, OSError, ValueError) as exc:
            return False, f"ants check error: {exc}"

    def probe_voice() -> tuple[bool, str]:
        try:
            import importlib.util

            spec = importlib.util.find_spec("sios.voice")
            return (True, "voice module installed") if spec is not None else (False, "voice module absent")
        except (ImportError, ValueError) as exc:
            return False, f"voice check error: {exc}"

    return {
        "ollama": probe_ollama,
        "web_shell": probe_web_shell,
        "rewind": probe_rewind,
        "ants": probe_ants,
        "voice": probe_voice,
    }


def _safe_reclaim_directory(root_dir: Path, home: Path) -> tuple[int, int]:
    """Delete files inside a strictly verified temp/cache directory under home.

    Never follows symlinks and never touches protected user or key directories.
    """
    home_resolved = home.resolve()
    if not root_dir.exists() or root_dir.is_symlink():
        return 0, 0
    resolved = root_dir.resolve()
    if resolved == home_resolved or home_resolved not in resolved.parents:
        return 0, 0
    if resolved.name in _PROTECTED_DIR_NAMES:
        return 0, 0

    bytes_reclaimed = 0
    files_removed = 0
    for dirpath, dirnames, filenames in os.walk(str(resolved), topdown=False, followlinks=False):
        dp = Path(dirpath)
        if dp.is_symlink():
            continue
        for fname in filenames:
            fp = dp / fname
            if fp.is_symlink():
                continue
            try:
                sz = fp.stat().st_size
                fp.unlink()
                bytes_reclaimed += sz
                files_removed += 1
            except OSError:
                continue
        for dname in dirnames:
            sub = dp / dname
            if sub.is_symlink():
                continue
            try:
                sub.rmdir()
            except OSError:
                continue
    return bytes_reclaimed, files_removed


class SelfHealingWatchdog:
    """Real telemetry collector and bounded, auditable self-healing supervisor."""

    def __init__(
        self,
        *,
        home: Path | None = None,
        cooldown_seconds: float = 300.0,
        max_retries_per_window: int = 3,
        crash_window_seconds: float = 600.0,
        crash_loop_threshold: int = 3,
        broker: PermissionBroker | None = None,
        current_model_tier: str = "3b",
    ) -> None:
        self.home = Path(home).resolve() if home is not None else sios_home().resolve()
        self.watchdog_dir = self.home / "watchdog"
        self.events_path = self.watchdog_dir / "events.jsonl"
        self.state_path = self.watchdog_dir / "state.json"
        self.hints_path = self.watchdog_dir / "runtime_hints.json"
        self.cooldown_seconds = max(float(cooldown_seconds), 0.0)
        self.max_retries_per_window = max(int(max_retries_per_window), 1)
        self.crash_window_seconds = max(float(crash_window_seconds), 10.0)
        self.crash_loop_threshold = max(int(crash_loop_threshold), 2)
        self.broker = broker
        self.current_model_tier = current_model_tier
        self._probes: dict[str, ProbeFn] = _default_probes(self.home)

    def register_probe(self, name: str, probe: ProbeFn) -> None:
        self._probes[str(name)] = probe

    # ------------------------------------------------------------ persistence

    def _load_state(self) -> dict[str, Any]:
        data, _ = read_json_with_recovery(
            self.state_path,
            default={"cooldowns": {}, "action_attempts": {}, "failures": {}},
        )
        if not isinstance(data, dict):
            return {"cooldowns": {}, "action_attempts": {}, "failures": {}}
        data.setdefault("cooldowns", {})
        data.setdefault("action_attempts", {})
        data.setdefault("failures", {})
        return data

    def _save_state(self, state: dict[str, Any]) -> None:
        self.watchdog_dir.mkdir(parents=True, exist_ok=True)
        write_atomic_json(self.state_path, state, keep_backup=True)

    def append_event(
        self,
        event_type: str,
        *,
        status: str = "ok",
        summary: str = "",
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append one crash-safe JSONL event with fsync."""
        self.watchdog_dir.mkdir(parents=True, exist_ok=True)
        entry = {
            "timestamp": _utc_now_iso(),
            "event_type": event_type,
            "status": status,
            "summary": summary,
            "details": details or {},
        }
        line = (json.dumps(entry, sort_keys=True) + "\n").encode("utf-8")
        fd = os.open(str(self.events_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
        fsync_dir(self.watchdog_dir)
        return entry

    def read_events(self, limit: int = 50) -> list[dict[str, Any]]:
        """Read recent watchdog events newest-first, recovering any truncated tail."""
        if not self.events_path.is_file():
            return []
        recover_jsonl_tail(self.events_path)
        items: list[dict[str, Any]] = []
        try:
            text = self.events_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        for raw in text.splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    items.append(obj)
            except json.JSONDecodeError:
                continue
        items.reverse()
        return items[: max(limit, 1)]

    # ------------------------------------------------------------ cooldowns

    def _can_run_action(self, state: dict[str, Any], action_key: str, now: float) -> tuple[bool, str]:
        last_ts = float(state.get("cooldowns", {}).get(action_key, 0.0) or 0.0)
        if last_ts > 0 and (now - last_ts) < self.cooldown_seconds:
            remaining = round(self.cooldown_seconds - (now - last_ts), 1)
            return False, f"cooldown active ({remaining}s remaining)"

        attempts = [
            float(ts)
            for ts in state.get("action_attempts", {}).get(action_key, [])
            if (now - float(ts)) <= self.crash_window_seconds
        ]
        state["action_attempts"][action_key] = attempts
        if len(attempts) >= self.max_retries_per_window:
            return False, f"max retries reached ({self.max_retries_per_window} in window)"
        return True, "ready"

    def _record_action_run(self, state: dict[str, Any], action_key: str, now: float) -> None:
        state["cooldowns"][action_key] = now
        attempts = list(state.get("action_attempts", {}).get(action_key, []))
        attempts.append(now)
        state["action_attempts"][action_key] = attempts[-self.max_retries_per_window :]
        self._save_state(state)

    # ------------------------------------------------------------ telemetry

    def run_service_probes(self) -> list[ServiceProbeResult]:
        results: list[ServiceProbeResult] = []
        for name, fn in self._probes.items():
            t0 = time.monotonic()
            try:
                healthy, detail = fn()
            except (OSError, RuntimeError, ValueError) as exc:
                healthy, detail = False, f"probe error: {exc}"
            latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
            results.append(
                ServiceProbeResult(
                    name=name,
                    healthy=bool(healthy),
                    detail=str(detail),
                    latency_ms=latency_ms,
                    checked_at=_utc_now_iso(),
                )
            )
        return results

    def collect_snapshot(self) -> WatchdogSnapshot:
        """Collect real Linux RAM, disk, CPU/thermal, and service probe telemetry."""
        mem = collect_memory_telemetry()
        disks = [collect_disk_telemetry(self.home, mount_label="sios_home")]
        try:
            root_disk = collect_disk_telemetry(Path("/"), mount_label="root")
            disks.append(root_disk)
        except OSError:
            pass
        cpu = collect_cpu_thermal_telemetry()
        services = self.run_service_probes()

        pressures = [mem.pressure, cpu.pressure] + [d.pressure for d in disks]
        if "critical" in pressures:
            overall = "critical"
        elif "elevated" in pressures or any(not s.healthy for s in services if s.name in ("web_shell", "rewind")):
            overall = "degraded"
        else:
            overall = "healthy"

        recommended_tier = recommend_step_down_tier(self.current_model_tier, mem.pressure)
        return WatchdogSnapshot(
            timestamp=_utc_now_iso(),
            overall_status=overall,
            memory=mem,
            disks=disks,
            cpu=cpu,
            services=services,
            recommended_model_tier=recommended_tier,
        )

    # ------------------------------------------------------------ healing

    def heal_disk_pressure(self, *, now: float | None = None) -> dict[str, Any]:
        """Safely reclaim $SIOS_HOME/cache and $SIOS_HOME/tmp only, respecting cooldowns."""
        ts = time.time() if now is None else float(now)
        state = self._load_state()
        allowed, why = self._can_run_action(state, "disk_reclaim", ts)
        if not allowed:
            return self.append_event("disk_reclaim", status="skipped", summary=why)

        total_bytes = 0
        total_files = 0
        targets = [self.home / "cache", self.home / "tmp"]
        per_dir: dict[str, int] = {}
        for target in targets:
            reclaimed, count = _safe_reclaim_directory(target, self.home)
            total_bytes += reclaimed
            total_files += count
            per_dir[target.name] = reclaimed

        self._record_action_run(state, "disk_reclaim", ts)
        return self.append_event(
            "disk_reclaim",
            status="healed",
            summary=f"Reclaimed {total_bytes} bytes across {total_files} temp/cache file(s).",
            details={"bytes_reclaimed": total_bytes, "files_removed": total_files, "per_dir": per_dir},
        )

    def heal_ram_pressure(
        self,
        ram_pressure: PressureLevel,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Recommend and persist a graceful model-tier step-down + pause background indexing."""
        ts = time.time() if now is None else float(now)
        state = self._load_state()
        allowed, why = self._can_run_action(state, "ram_step_down", ts)
        if not allowed:
            return self.append_event("ram_step_down", status="skipped", summary=why)

        target_tier = recommend_step_down_tier(self.current_model_tier, ram_pressure) or "1.5b"
        hints = {
            "updated_at": _utc_now_iso(),
            "ram_pressure": ram_pressure,
            "previous_model_tier": self.current_model_tier,
            "recommended_model_tier": target_tier,
            "pause_background_indexing": True,
        }
        self.watchdog_dir.mkdir(parents=True, exist_ok=True)
        write_atomic_json(self.hints_path, hints, keep_backup=True)
        self._record_action_run(state, "ram_step_down", ts)
        return self.append_event(
            "ram_step_down",
            status="healed",
            summary=f"Stepped down recommended model tier {self.current_model_tier} -> {target_tier} and paused background indexing.",
            details=hints,
        )

    def record_service_failure(
        self,
        component: str,
        reason: str = "crash",
        *,
        now: float | None = None,
        trigger_rollback: bool = False,
    ) -> dict[str, Any]:
        """Record a component failure and detect crash loops (>= threshold in window)."""
        ts = time.time() if now is None else float(now)
        state = self._load_state()
        comp = str(component).strip() or "unknown"
        history = [
            float(t)
            for t in state.get("failures", {}).get(comp, [])
            if (ts - float(t)) <= self.crash_window_seconds
        ]
        history.append(ts)
        state["failures"][comp] = history
        self._save_state(state)

        self.append_event(
            "service_failure",
            status="warning",
            summary=f"{comp} failed ({len(history)}/{self.crash_loop_threshold} in window): {reason}",
            details={"component": comp, "reason": reason, "failures_in_window": len(history)},
        )

        crash_loop = len(history) >= self.crash_loop_threshold
        rollback_event: dict[str, Any] | None = None
        if crash_loop:
            self.append_event(
                "crash_loop_alert",
                status="critical",
                summary=f"Crash loop detected for {comp} ({len(history)} failures in {int(self.crash_window_seconds)}s).",
                details={"component": comp, "failures_in_window": len(history)},
            )
            if trigger_rollback:
                rollback_event = self.trigger_safe_rewind_rollback(comp, now=ts)

        return {
            "component": comp,
            "failures_in_window": len(history),
            "crash_loop": crash_loop,
            "rollback_event": rollback_event,
        }

    def trigger_safe_rewind_rollback(
        self,
        component: str,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Trigger a bounded, safe Rewind rollback to the last known-good checkpoint."""
        ts = time.time() if now is None else float(now)
        state = self._load_state()
        action_key = f"rewind_rollback:{component}"
        allowed, why = self._can_run_action(state, action_key, ts)
        if not allowed:
            return self.append_event("crash_loop_rollback", status="skipped", summary=why, details={"component": component})

        if self.broker is not None:
            decision = self.broker.authorize(
                "rollback",
                "confirm",
                {"component": component, "source": "watchdog"},
                f"roll back {component} to the last known-good Rewind snapshot after repeated crashes",
            )
            if not decision.allowed:
                return self.append_event(
                    "crash_loop_rollback",
                    status="blocked",
                    summary=decision.reason,
                    details={"component": component},
                )

        try:
            from sios.rewind.engine import RewindBootWatchdog
            from sios.rewind.store import RewindStore

            store = RewindStore(self.home / "rewind")
            latest = store.latest_snapshot()
            if latest is None:
                return self.append_event(
                    "crash_loop_rollback",
                    status="skipped",
                    summary="No known-good Rewind snapshot available for rollback.",
                    details={"component": component},
                )

            boot_wd = RewindBootWatchdog(self.home / "rewind" / "boot_watchdog.json")
            staged = boot_wd.stage(target_snapshot_id=latest.id, pre_rewind_snapshot_id=latest.id)
            self._record_action_run(state, action_key, ts)
            return self.append_event(
                "crash_loop_rollback",
                status="healed",
                summary=f"Staged safe Rewind rollback to known-good checkpoint {latest.id} for {component}.",
                details={
                    "component": component,
                    "target_snapshot_id": latest.id,
                    "staged_boot_rewind": staged.to_dict(),
                },
            )
        except (ImportError, OSError, RuntimeError, ValueError) as exc:
            return self.append_event(
                "crash_loop_rollback",
                status="error",
                summary=f"Rollback failed safely without modifying boot/chat core: {exc}",
                details={"component": component},
            )

    def check_and_heal(
        self,
        *,
        heal: bool = False,
        snapshot: WatchdogSnapshot | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Run telemetry check and, when heal=True, execute bounded self-healing actions."""
        snap = snapshot or self.collect_snapshot()
        actions: list[dict[str, Any]] = []

        if heal:
            if any(d.pressure in ("elevated", "critical") for d in snap.disks):
                actions.append(self.heal_disk_pressure(now=now))
            if snap.memory.pressure in ("elevated", "critical"):
                actions.append(self.heal_ram_pressure(snap.memory.pressure, now=now))
            state = self._load_state()
            ts = time.time() if now is None else float(now)
            for comp, times in list(state.get("failures", {}).items()):
                recent = [float(t) for t in times if (ts - float(t)) <= self.crash_window_seconds]
                if len(recent) >= self.crash_loop_threshold:
                    actions.append(self.trigger_safe_rewind_rollback(comp, now=ts))

        if snap.overall_status != "healthy" or actions:
            self.append_event(
                "health_check",
                status=snap.overall_status,
                summary=(
                    f"status={snap.overall_status}, ram={snap.memory.pressure} ({snap.memory.available_mb} MB free), "
                    f"cpu={snap.cpu.pressure} (load {snap.cpu.load_1m}), actions={len(actions)}"
                ),
                details={
                    "overall_status": snap.overall_status,
                    "ram_pressure": snap.memory.pressure,
                    "cpu_pressure": snap.cpu.pressure,
                    "actions_run": len(actions),
                },
            )

        return {
            "snapshot": snap.to_dict(),
            "actions": actions,
            "recent_events": self.read_events(limit=20),
        }
