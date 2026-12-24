"""SiOS smart bootable installer, pre-checks, GRUB menu, and Btrfs snapshots."""

from sios.install.checks import (
    CheckItem,
    PrecheckReport,
    check_bitlocker_header,
    check_disk_health,
    check_ntfs_state,
    check_power,
    detect_esp_bootloaders,
    run_prechecks,
)
from sios.install.grub import generate_grub_cfg, parse_menu_entries
from sios.install.planner import (
    DEFAULT_MAX_SIOS_BYTES,
    DEFAULT_MIN_SIOS_BYTES,
    PartitionInfo,
    SmartPlan,
    build_smart_plan,
    choose_sios_size,
)
from sios.install.snapshots import (
    Snapshot,
    create_snapshot,
    list_snapshots,
    rollback_snapshot,
)
from sios.install.ui import (
    InstallerChoice,
    InstallerScreen,
    build_installer_screen,
    run_text_installer,
)

__all__ = [
    "CheckItem",
    "PrecheckReport",
    "check_bitlocker_header",
    "check_disk_health",
    "check_ntfs_state",
    "check_power",
    "detect_esp_bootloaders",
    "run_prechecks",
    "generate_grub_cfg",
    "parse_menu_entries",
    "DEFAULT_MAX_SIOS_BYTES",
    "DEFAULT_MIN_SIOS_BYTES",
    "PartitionInfo",
    "SmartPlan",
    "build_smart_plan",
    "choose_sios_size",
    "Snapshot",
    "create_snapshot",
    "list_snapshots",
    "rollback_snapshot",
    "InstallerChoice",
    "InstallerScreen",
    "build_installer_screen",
    "run_text_installer",
]
