"""Weak-PC Performance Diet & Hardware Tier Scaling (ADR 0055).

Floor target: 2 GB RAM, 2-core old x86_64 CPU, HDD, no GPU.
Mid target:   4 GB RAM, 2-4 cores.
Strong target: >= 8 GB RAM, >= 4 cores, and/or dedicated GPU ("flies like a mf").
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class PerfBudgets:
    max_cli_import_ms: float
    max_first_reply_ms: float
    max_gtk_startup_ms: float
    max_gtk_pss_mb: float
    max_idle_sios_pss_mb: float
    max_qemu_boot_to_glass_s: float


@dataclass
class HardwareDietPlan:
    tier: str  # weak | mid | strong
    ram_gb: float
    cores: int
    is_hdd: bool
    has_gpu: bool
    model_tier: str
    auto_offer_borrow_power: bool
    gtk_renderer: str
    ui_style: str  # glass_lite | glass_standard | glass_full
    parallel_workers: int
    gpu_offload: bool
    prewarm_enabled: bool
    zram_percent: int
    swappiness: int
    io_scheduler: str
    readahead_kb: int
    earlyoom_protect: list[str] = field(default_factory=list)
    background_services: dict[str, bool] = field(default_factory=dict)
    budgets: PerfBudgets = field(default_factory=lambda: PerfBudgets(60.0, 150.0, 1500.0, 140.0, 220.0, 45.0))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_diet_plan(*, ram_gb: float, cores: int, is_hdd: bool = False, has_gpu: bool = False) -> HardwareDietPlan:
    """Select the exact resource & feature scaling plan for weak (2 GB), mid (4 GB), or strong (>=8 GB) hardware."""
    if ram_gb <= 2.5 or (ram_gb < 4.0 and cores <= 2):
        return HardwareDietPlan(
            tier="weak",
            ram_gb=ram_gb,
            cores=cores,
            is_hdd=is_hdd,
            has_gpu=has_gpu,
            model_tier="template_only (optional qwen2.5:0.5b on demand)",
            auto_offer_borrow_power=True,
            gtk_renderer="cairo",
            ui_style="glass_lite",
            parallel_workers=1,
            gpu_offload=False,
            prewarm_enabled=False,
            zram_percent=50,
            swappiness=100,
            io_scheduler="mq-deadline" if is_hdd else "none",
            readahead_kb=256 if is_hdd else 128,
            earlyoom_protect=["sios-ui", "sios-chat", "sios-voice"],
            background_services={
                "ants_daemon": False,
                "privacy_observer": True,  # lightweight on-demand socket
                "rewind_hourly_timer": False,
                "resume_autosnapshot": False,
                "personal_prewarm": False,
                "voice_wake_word": False,
                "helper_socket_activated": True,
            },
            budgets=PerfBudgets(
                max_cli_import_ms=80.0,
                max_first_reply_ms=150.0,
                max_gtk_startup_ms=1500.0,
                max_gtk_pss_mb=140.0,
                max_idle_sios_pss_mb=220.0,  # strict ceiling well under 600 MB on 2 GB RAM
                max_qemu_boot_to_glass_s=45.0,
            ),
        )

    if ram_gb < 8.0 and not has_gpu:
        return HardwareDietPlan(
            tier="mid",
            ram_gb=ram_gb,
            cores=cores,
            is_hdd=is_hdd,
            has_gpu=has_gpu,
            model_tier="qwen2.5:1.5b_or_3b",
            auto_offer_borrow_power=True,
            gtk_renderer="auto",
            ui_style="glass_standard",
            parallel_workers=max(2, min(4, cores)),
            gpu_offload=False,
            prewarm_enabled=False,
            zram_percent=35,
            swappiness=60,
            io_scheduler="mq-deadline" if is_hdd else "none",
            readahead_kb=256 if is_hdd else 128,
            earlyoom_protect=["sios-ui", "sios-chat", "sios-voice"],
            background_services={
                "ants_daemon": False,  # opt-in
                "privacy_observer": True,
                "rewind_hourly_timer": True,
                "resume_autosnapshot": True,
                "personal_prewarm": False,
                "voice_wake_word": False,
                "helper_socket_activated": True,
            },
            budgets=PerfBudgets(
                max_cli_import_ms=80.0,
                max_first_reply_ms=150.0,
                max_gtk_startup_ms=1500.0,
                max_gtk_pss_mb=160.0,
                max_idle_sios_pss_mb=320.0,
                max_qemu_boot_to_glass_s=35.0,
            ),
        )

    return HardwareDietPlan(
        tier="strong",
        ram_gb=ram_gb,
        cores=cores,
        is_hdd=is_hdd,
        has_gpu=has_gpu,
        model_tier="7b_plus_gpu_offload" if has_gpu else "7b_cpu_parallel",
        auto_offer_borrow_power=False,
        gtk_renderer="gl" if has_gpu else "auto",
        ui_style="glass_full",
        parallel_workers=max(4, min(8, cores)),
        gpu_offload=has_gpu,
        prewarm_enabled=True,
        zram_percent=25,
        swappiness=20,
        io_scheduler="mq-deadline" if is_hdd else "none",
        readahead_kb=128,
        earlyoom_protect=["sios-ui", "sios-chat", "sios-voice"],
        background_services={
            "ants_daemon": False,  # opt-in by privacy policy
            "privacy_observer": True,
            "rewind_hourly_timer": True,
            "resume_autosnapshot": True,
            "personal_prewarm": True,
            "voice_wake_word": True,
            "helper_socket_activated": True,
        },
        budgets=PerfBudgets(
            max_cli_import_ms=80.0,
            max_first_reply_ms=150.0,
            max_gtk_startup_ms=1500.0,
            max_gtk_pss_mb=200.0,
            max_idle_sios_pss_mb=450.0,
            max_qemu_boot_to_glass_s=30.0,
        ),
    )


def generate_systemd_diet_configs(plan: HardwareDietPlan, out_dir: Path) -> list[Path]:
    """Write deployable zram, sysctl, HDD udev, earlyoom, and socket-activated systemd units."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    zram = out_dir / "zram-generator.conf"
    zram.write_text(
        f"[zram0]\nzram-size = min(ram * {plan.zram_percent} / 100, 4096)\ncompression-algorithm = zstd\n",
        encoding="utf-8",
    )
    written.append(zram)

    sysctl = out_dir / "99-sios-diet.conf"
    sysctl.write_text(
        f"vm.swappiness = {plan.swappiness}\nvm.vfs_cache_pressure = 120\nvm.page-cluster = 0\n",
        encoding="utf-8",
    )
    written.append(sysctl)

    udev = out_dir / "60-sios-hdd-scheduler.rules"
    udev.write_text(
        f'ACTION=="add|change", KERNEL=="sd[a-z]", ATTR{{queue/rotational}}=="1", ATTR{{queue/scheduler}}="{plan.io_scheduler}", ATTR{{bdi/read_ahead_kb}}="{plan.readahead_kb}"\n',
        encoding="utf-8",
    )
    written.append(udev)

    oom = out_dir / "earlyoom.conf"
    avoid = "|".join(plan.earlyoom_protect)
    oom.write_text(
        f'EARLYOOM_ARGS="-r 60 -m 5 -s 5 --avoid ^({avoid})$"\n',
        encoding="utf-8",
    )
    written.append(oom)

    sock = out_dir / "sios-helper.socket"
    sock.write_text(
        "[Unit]\nDescription=SiOS Helper Socket (on-demand, 0 MB idle)\n\n[Socket]\nListenStream=%t/sios-helper.sock\n\n[Install]\nWantedBy=sockets.target\n",
        encoding="utf-8",
    )
    written.append(sock)

    svc = out_dir / "sios-helper.service"
    svc.write_text(
        "[Unit]\nDescription=SiOS Helper (socket-activated, idle-exit)\n\n[Service]\nExecStart=/usr/bin/python3 -m sios.cli status\nOOMScoreAdjust=-300\nMemoryMax=128M\n",
        encoding="utf-8",
    )
    written.append(svc)
    return written
