"""Custom SiOS GRUB configuration: top-level 'SiOS' and (in alongside mode) 'Your old OS',
plus a hotkey/submenu 'SiOS (safe graphics)' recovery entry (ADR 0173)."""

from __future__ import annotations

import re


def generate_grub_theme_txt() -> str:
    """Minimal, calm SiOS GRUB theme with zero technical clutter."""
    return "\n".join([
        "# SiOS Boot Menu Theme — calm, minimal, two choices at most",
        'title-text: "SiOS"',
        'title-color: "#f2f3f8"',
        'desktop-color: "#1b1e2e"',
        'terminal-font: "Fixed Regular 13"',
        "",
        "+ boot_menu {",
        "  left = 25%",
        "  top = 36%",
        "  width = 50%",
        "  height = 30%",
        '  item_color = "#b3b7cc"',
        '  selected_item_color = "#ffffff"',
        "  item_height = 44",
        "  item_spacing = 12",
        "  item_padding = 8",
        "  icon_width = 0",
        "  icon_height = 0",
        "}",
        "",
        "+ label {",
        "  left = 25%",
        "  top = 72%",
        "  width = 50%",
        '  align = "center"',
        '  color = "#8b90a8"',
        '  text = "Use arrow keys and Enter (press S for safe graphics). SiOS remembers your last choice."',
        "}",
        "",
    ])


def generate_grub_cfg(
    *,
    root_uuid: str,
    dual_boot: bool,
    esp_uuid: str | None = None,
    old_os_efi_path: str | None = "/EFI/Microsoft/Boot/bootmgfw.efi",
    old_os_bios_root: str | None = None,
    old_os_linux_uuid: str | None = None,
    old_os_linux_kernel: str = "/boot/vmlinuz",
    old_os_linux_initrd: str = "/boot/initrd.img",
    kernel_path: str = "/@/boot/vmlinuz",
    initrd_path: str = "/@/boot/initrd.img",
    timeout: int | None = None,
    extra_cmdline: str = "quiet",
    theme_path: str | None = None,
    serial_console: bool = False,
) -> str:
    """Generate a clean grub.cfg with top-level 'SiOS' and (when dual-boot) 'Your old OS'.

    Places 'SiOS (safe graphics)' in a hotkey-accessible submenu ('S') with
    nomodeset + sios.safe_graphics=1. If the boot-safety sentinel sets
    sios_offer_safe_graphics=1 in grubenv after 2 failed graphical starts,
    GRUB automatically defaults to the safe graphics entry.
    """
    effective_timeout = (5 if dual_boot else 2) if timeout is None else int(timeout)
    lines = [
        "# SiOS Boot Menu — managed by SiOS installer",
        "# Top-level shows only 'SiOS' and 'Your old OS'. Press 'S' for safe graphics.",
        "set timeout_style=menu",
        f"set timeout={effective_timeout}",
        "if [ -s $prefix/grubenv ]; then",
        "  load_env",
        "fi",
        'if [ "${sios_offer_safe_graphics}" = "1" ]; then',
        '  set default="sios-recovery>sios-safe-graphics"',
        'elif [ "${saved_entry}" ]; then',
        '  set default="${saved_entry}"',
        "else",
        '  set default="SiOS"',
        "fi",
        "function savedefault {",
        '  saved_entry="${chosen}"',
        "  save_env saved_entry",
        "}",
        "insmod part_gpt",
        "insmod btrfs",
        "insmod ext2",
        "insmod fat",
        "insmod search_fs_uuid",
    ]

    if serial_console:
        lines += [
            "serial --speed=115200 --unit=0 --word=8 --parity=no --stop=1",
            "terminal_input console serial",
            "terminal_output console serial",
        ]
    elif theme_path:
        lines += [
            "if loadfont unicode ; then",
            "  set gfxmode=auto",
            "  insmod all_video",
            "  insmod gfxterm",
            "  terminal_output gfxterm",
            f"  set theme={theme_path}",
            "else",
            "  terminal_output console",
            "fi",
        ]
    else:
        lines.append("terminal_output console")

    lines += [
        "",
        'menuentry "SiOS" --id sios {',
        "  savedefault",
        f"  search --no-floppy --fs-uuid --set=root {root_uuid}",
        f"  linux {kernel_path} root=UUID={root_uuid} rootflags=subvol=@ ro {extra_cmdline}".rstrip(),
        f"  initrd {initrd_path}",
        "}",
    ]

    if dual_boot:
        lines.append("")
        lines.append('menuentry "Your old OS" --id old-os {')
        lines.append("  savedefault")
        if esp_uuid and old_os_efi_path:
            lines.append("  insmod chain")
            lines.append(f"  search --no-floppy --fs-uuid --set=root {esp_uuid}")
            lines.append(f"  chainloader {old_os_efi_path}")
        elif old_os_linux_uuid:
            lines.append(f"  search --no-floppy --fs-uuid --set=root {old_os_linux_uuid}")
            lines.append(f"  linux {old_os_linux_kernel} root=UUID={old_os_linux_uuid} ro quiet")
            lines.append(f"  initrd {old_os_linux_initrd}")
        elif old_os_bios_root:
            lines.append("  insmod chain")
            lines.append(f"  set root={old_os_bios_root}")
            lines.append("  chainloader +1")
        else:
            lines.append("  insmod chain")
            lines.append("  search --no-floppy --file --set=root /EFI/Microsoft/Boot/bootmgfw.efi")
            lines.append("  chainloader /EFI/Microsoft/Boot/bootmgfw.efi")
        lines.append("}")

    safe_cmdline = f"nomodeset sios.safe_graphics=1 {extra_cmdline}".strip()
    lines += [
        "",
        'submenu "Recovery & Safe Graphics" --id sios-recovery --hotkey=s {',
        '  menuentry "SiOS (safe graphics)" --id sios-safe-graphics --hotkey=s {',
        f"    search --no-floppy --fs-uuid --set=root {root_uuid}",
        f"    linux {kernel_path} root=UUID={root_uuid} rootflags=subvol=@ ro {safe_cmdline}".rstrip(),
        f"    initrd {initrd_path}",
        "  }",
        "}",
        "",
    ]
    return "\n".join(lines)


def parse_menu_entries(grub_cfg: str) -> list[str]:
    """Extract top-level menuentry titles from a grub.cfg string (excluding submenus)."""
    return re.findall(r'^menuentry\s+["\']([^"\']+)["\']', grub_cfg, re.M)


def parse_all_menu_entries(grub_cfg: str) -> list[str]:
    """Extract all menuentry titles including those nested inside submenus."""
    return re.findall(r'^\s*menuentry\s+["\']([^"\']+)["\']', grub_cfg, re.M)
