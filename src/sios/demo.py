"""End-to-end demo: hardware, mock chat, one improvement cycle, rollback."""

from __future__ import annotations

from sios.agent import build_agent
from sios.config import run_first_boot
from sios.hardware import AdaptiveConfig, GpuInfo, HardwareProfile, format_hardware_report
from sios.improve import core_still_intact, measure_workload, rollback_last, run_improvement_cycle
from sios.installer import CHOICE_DUAL, build_plan, format_plan
from sios.lab.workload import quality
from sios.paths import ensure_home, project_root


def _print_header(title: str) -> None:
    print()
    print("=" * 60)
    print(title)
    print("=" * 60)


def run_demo() -> int:
    ensure_home()
    root = project_root()
    _print_header("1. First boot: hardware detection and adaptive profile")
    cfg = run_first_boot(force=True)
    hw = cfg["hardware"]
    ad = cfg["adaptive"]
    profile = HardwareProfile(
        hostname=hw["hostname"],
        os_name=hw["os_name"],
        os_version=hw["os_version"],
        kernel=hw["kernel"],
        arch=hw["arch"],
        cpu_model=hw["cpu_model"],
        cpu_cores=hw["cpu_cores"],
        cpu_threads=hw["cpu_threads"],
        ram_mb=hw["ram_mb"],
        ram_available_mb=hw["ram_available_mb"],
        gpus=[GpuInfo(**g) for g in hw.get("gpus") or []],
        storage_total_gb=hw["storage_total_gb"],
        storage_free_gb=hw["storage_free_gb"],
        storage_path=hw.get("storage_path") or "/",
        has_battery=hw.get("has_battery", False),
    )
    adaptive = AdaptiveConfig(**ad)
    print(format_hardware_report(profile, adaptive))

    _print_header("2. Chat in mock mode (no model required)")
    agent = build_agent(mock=True, auto_confirm=True)
    for message in (
        "Hello",
        "What hardware am I running on?",
        "What mode are you in?",
    ):
        turn = agent.handle(message)
        print(f"You: {message}")
        print(f"SiOS: {turn.reply}")
        print()

    _print_header("3. Improvement loop: sandbox, measure, apply")
    before = quality()
    print(f"Baseline workload score: {before:.2f}")
    result = run_improvement_cycle(demo=True, root=root)
    print(result.summary())
    after = measure_workload(root)
    print(f"Score after cycle: {after:.2f}")
    if not result.accepted:
        print("The demo expected the safe patch to be accepted.")
        return 1

    _print_header("4. Rollback")
    if not rollback_last():
        print("Rollback failed: no snapshot found.")
        return 1
    restored = measure_workload(root)
    print(f"Score after rollback: {restored:.2f}")
    if abs(restored - before) > 1e-9:
        print("Rollback did not restore the baseline score.")
        return 1
    if not core_still_intact(root):
        print("Recovery core is missing after the cycle.")
        return 1
    print("Recovery core is intact. Chat can still start.")

    _print_header("5. Installer dry-run (no disks changed)")
    plan = build_plan(CHOICE_DUAL, dry_run=True)
    print(format_plan(plan))

    _print_header("Demo finished")
    print("SiOS skeleton is working: hardware, chat, safe improvement, rollback, installer plan.")
    return 0
