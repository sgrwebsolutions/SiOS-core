#!/usr/bin/env bash
set -euo pipefail
# Real-world proof 9: first boot + install alongside a real NTFS "Windows" disk.
#
# Part A (host, real disk image): 12 GiB GPT image with a FAT32 ESP (Windows bootmgfw.efi)
#   and a real mkntfs NTFS partition holding user files. SiOS's own installer
#   (sios.install.executor.execute_install, mode=alongside) runs the smart shrink:
#   ntfsresize dry-run, ntfsresize, in-place GPT shrink, new SiOS partition.
#   We verify SHA-256 of every NTFS file, the Windows EFI loader and the NTFS
#   partition GUID. The host kernel of this box has no btrfs/vfat modules, so the
#   install stops when it mounts the new Btrfs partition; the full install, GRUB
#   menu and first boot are proven inside QEMU in Part B.
# Part B: existing QEMU UEFI proof (tests/vm/qemu_first_boot_proof.py): real
#   alongside install on NTFS + ext4 disks, replace, first-boot experience, and a
#   direct Secure Boot reboot showing the GRUB menu "SiOS" / "Your old OS".
# CI skip-if-missing: SKIP lines when prerequisites are absent.

cd "$(dirname "$0")/../.."
export PATH="/usr/sbin:/sbin:$PATH"
export PYTHONPATH="${PYTHONPATH:-src}"

SUDO=""
if [ "$(id -u)" -ne 0 ]; then SUDO="sudo -n"; fi

WORK_DIR="$(mktemp -d -t sios-real-ntfs-XXXXXX)"
cleanup() {
  for ld in $(sudo -n losetup -j "$WORK_DIR/win_disk.img" 2>/dev/null | cut -d: -f1); do $SUDO losetup -d "$ld" 2>/dev/null || true; done
  $SUDO umount "$WORK_DIR/old" 2>/dev/null || true
  $SUDO rm -rf "$WORK_DIR" 2>/dev/null || rm -rf "$WORK_DIR"
}
trap cleanup EXIT

if command -v mkntfs >/dev/null && command -v ntfsresize >/dev/null && command -v losetup >/dev/null && command -v ntfs-3g >/dev/null && command -v mcopy >/dev/null && $SUDO true 2>/dev/null; then
  $SUDO env PATH="$PATH" PYTHONPATH=src WORK_DIR="$WORK_DIR" python3 - <<'PY'
import hashlib, json, os, subprocess, sys, time
from pathlib import Path

from sios.install.executor import execute_install, _ensure_partition_nodes
from sios.install.planner import GIB

work = Path(os.environ["WORK_DIR"])
img = work / "win_disk.img"


def run(c, check=True):
    p = subprocess.run(c, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"{c}: {p.stderr or p.stdout}")
    return p


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def efi_sha(part):
    return hashlib.sha256(subprocess.run(["mtype", "-i", part, "::/EFI/Microsoft/Boot/bootmgfw.efi"], capture_output=True).stdout).hexdigest()


def parts_of(loop):
    return json.loads(run(["sfdisk", "-J", loop]).stdout)["partitiontable"]["partitions"]


def ntfs_hashes(loop):
    old = work / "old"
    old.mkdir(exist_ok=True)
    run(["mount", "-t", "ntfs-3g", "-o", "ro", f"{loop}p2", str(old)])
    try:
        return {str(p.relative_to(old)): sha(p) for p in sorted(old.rglob("*")) if p.is_file()}
    finally:
        run(["umount", str(old)])


t0 = time.time()
run(["truncate", "-s", "12G", str(img)])
run(["parted", "-s", str(img), "mklabel", "gpt", "mkpart", "ESP", "fat32", "1MiB", "513MiB",
     "set", "1", "esp", "on", "mkpart", "Windows", "ntfs", "513MiB", "100%"])
loop = run(["losetup", "-f", "--show", "-P", str(img)]).stdout.strip()
try:
    _ensure_partition_nodes(loop)
    run(["mkfs.vfat", "-F", "32", "-n", "WIN_ESP", f"{loop}p1"])
    run(["mkfs.ntfs", "-F", "-Q", "-L", "Windows", f"{loop}p2"])
    boot = work / "bootmgfw.efi"
    boot.write_bytes(os.urandom(4096))
    run(["mmd", "-i", f"{loop}p1", "::/EFI", "::/EFI/Microsoft", "::/EFI/Microsoft/Boot"])
    run(["mcopy", "-i", f"{loop}p1", str(boot), "::/EFI/Microsoft/Boot/bootmgfw.efi"])
    old = work / "old"
    old.mkdir()
    run(["mount", "-t", "ntfs-3g", f"{loop}p2", str(old)])
    docs = old / "Users" / "Alex" / "Documents"
    docs.mkdir(parents=True)
    (docs / "thesis.docx").write_bytes(os.urandom(3_000_000))
    (docs / "notes.txt").write_text("Hello from Windows\n" * 1000)
    pics = old / "Users" / "Alex" / "Pictures"
    pics.mkdir(parents=True)
    (pics / "photo.jpg").write_bytes(os.urandom(5_000_000))
    run(["sync"])
    run(["umount", str(old)])

    before = ntfs_hashes(loop)
    efi_before = efi_sha(f"{loop}p1")
    guid_before = run(["sfdisk", "--part-uuid", loop, "2"]).stdout.strip()
    size_before = int(run(["blockdev", "--getsize64", f"{loop}p2"]).stdout)
    ntfs_type = run(["blkid", "-p", "-o", "value", "-s", "TYPE", f"{loop}p2"]).stdout.strip()

    rootfs = work / "rootfs"
    (rootfs / "etc").mkdir(parents=True)
    (rootfs / "etc" / "hostname").write_text("SiOS\n")
    dry = execute_install(mode="alongside", target_disk=loop, real=False, min_sios_bytes=2 * GIB, min_old_os_free_bytes=1 * GIB)
    assert dry.ok and dry.dry_run, dry.message

    t1 = time.time()
    completed = False
    stop_reason = ""
    try:
        res = execute_install(mode="alongside", target_disk=loop, rootfs_source=rootfs, real=True, understand=True,
                              min_sios_bytes=2 * GIB, min_old_os_free_bytes=1 * GIB)
        completed = bool(res.ok and not res.dry_run)
        if not completed:
            stop_reason = res.message
    except RuntimeError as exc:
        stop_reason = " | ".join(l.strip() for l in str(exc).strip().splitlines())
    install_s = time.time() - t1

    _ensure_partition_nodes(loop)
    parts = parts_of(loop)
    guid_after = run(["sfdisk", "--part-uuid", loop, "2"]).stdout.strip()
    size_after = int(run(["blockdev", "--getsize64", f"{loop}p2"]).stdout)
    after = ntfs_hashes(loop)
    efi_after = efi_sha(f"{loop}p1")
    names = [p.get("name", "") for p in parts]

    assert len(before) == 3 and before == after, (before, after)
    assert efi_before == efi_after, "Windows bootmgfw.efi changed"
    assert guid_before == guid_after, "NTFS partition GUID changed (partition was recreated)"
    assert size_after < size_before, "NTFS partition was not shrunk"
    assert len(parts) == 3 and any("SiOS" in n for n in names), names
    host_fs = Path("/proc/filesystems").read_text()
    if not completed:
        assert "btrfs" in stop_reason and "btrfs" not in host_fs, f"unexpected install failure: {stop_reason}"
    print("PASS sios_alongside_ntfs_smart_shrink", json.dumps({
        "ntfs_type": ntfs_type,
        "dry_run_plan_ok": True,
        "dry_run_boot_menu": dry.boot_menu_entries,
        "ntfs_files_checked": len(before),
        "ntfs_sha256_identical": before == after,
        "windows_bootmgfw_unchanged": efi_before == efi_after,
        "ntfs_partition_guid_preserved": guid_before == guid_after,
        "ntfs_part_gib_before": round(size_before / GIB, 2),
        "ntfs_part_gib_after": round(size_after / GIB, 2),
        "partitions_after": names,
        "install_completed_on_host": completed,
        "host_stop_reason": None if completed else stop_reason,
        "host_kernel_has_btrfs": "btrfs" in host_fs,
        "host_kernel_has_vfat": "vfat" in host_fs,
        "install_seconds": round(install_s, 1),
        "total_seconds": round(time.time() - t0, 1),
    }))
finally:
    subprocess.run(["losetup", "-d", loop], check=False)
PY
else
  echo "SKIP: mkntfs/ntfsresize/losetup/ntfs-3g/mtools or sudo not available"
fi

if command -v qemu-system-x86_64 >/dev/null 2>&1 && [ -f tests/vm/qemu_first_boot_proof.py ] && [ -f "${SIOS_ISO:-/workspace/sios-iso/sios-0.2.0-stage5-amd64.iso}" ]; then
  python3 tests/vm/qemu_first_boot_proof.py
  echo "PASS qemu_first_boot_proof"
else
  echo "SKIP: qemu-system-x86_64, proof script or SiOS ISO not present"
fi

echo "AREA 9 DONE"
