"""Custom SiOS GRUB configuration: strictly 'SiOS' and (in alongside mode) 'Your old OS'."""

from __future__ import annotations

import re


def generate_grub_cfg(
    *,
    root_uuid: str,
    dual_boot: bool,
    esp_uuid: str | None = None,
    old_os_efi_path: str | None = "/EFI/Microsoft/Boot/bootmgfw.efi",
    old_os_bios_root: str | None = None,
    kernel_path: str = "/@/boot/vmlinuz",
    initrd_path: str = "/@/boot/initrd.img",
    timeout: int = 5,
    extra_cmdline: str = "quiet",
) -> str:
    """Generate a clean grub.cfg with ONLY 'SiOS' and (when dual-boot) 'Your old OS'."""
    lines = [
        "# SiOS Boot Menu — managed by SiOS installer",
        "# Shows only 'SiOS' and 'Your old OS'. Remembers last choice.",
        "set timeout_style=menu",
        f"set timeout={timeout}",
        "if [ -s $prefix/grubenv ]; then",
        "  load_env",
        "fi",
        'if [ "${saved_entry}" ]; then',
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
        "insmod fat",
        "insmod search_fs_uuid",
        "terminal_output console",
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
        elif old_os_bios_root:
            lines.append("  insmod chain")
            lines.append(f"  set root={old_os_bios_root}")
            lines.append("  chainloader +1")
        else:
            lines.append("  insmod chain")
            lines.append("  search --no-floppy --file --set=root /EFI/Microsoft/Boot/bootmgfw.efi")
            lines.append("  chainloader /EFI/Microsoft/Boot/bootmgfw.efi")
        lines.append("}")

    lines.append("")
    return "\n".join(lines)


def parse_menu_entries(grub_cfg: str) -> list[str]:
    """Extract all menuentry titles from a grub.cfg string."""
    return re.findall(r'^\s*menuentry\s+["\']([^"\']+)["\']', grub_cfg, re.M)
