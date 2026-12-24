#!/usr/bin/env bash
# End-to-end QEMU test for SiOS "alongside" installation on a fake Windows GPT disk.
# Verifies:
#   1. NTFS partition is shrunk IN PLACE (never deleted; same GPT unique GUID).
#   2. Fake Windows files on NTFS have identical SHA-256 before and after.
#   3. Existing ESP is reused and EFI/Microsoft/Boot/bootmgfw.efi SHA-256 is unchanged.
#   4. GRUB menu has exact entries: ["SiOS", "Your old OS"].
#   5. Installed SiOS boots cleanly from the disk under UEFI Secure Boot (no CD-ROM).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
ISO_PATH="${1:-/workspace/sios-iso/sios-0.1.0-amd64.iso}"
WORK_DIR="/tmp/sios-vm-alongside"
DISK_IMG="$WORK_DIR/fake-windows.img"
HARNESS="$REPO_ROOT/tests/vm/qemu_boot_test.py"

rm -rf "$WORK_DIR"
mkdir -p "$WORK_DIR"

echo "==> [1/4] Creating 12 GiB fake Windows GPT disk (512 MiB ESP + 11.4 GiB NTFS)..."
truncate -s 12G "$DISK_IMG"
parted -s "$DISK_IMG" mklabel gpt
parted -s "$DISK_IMG" mkpart ESP fat32 1MiB 513MiB
parted -s "$DISK_IMG" set 1 esp on
parted -s "$DISK_IMG" mkpart Windows ntfs 513MiB 100%

WIN_PART_GUID_BEFORE="$(sgdisk -i 2 "$DISK_IMG" | awk '/Partition unique GUID:/ {print $4}')"
WIN_PART_SECTORS_BEFORE="$(sgdisk -i 2 "$DISK_IMG" | awk '/Partition size:/ {print $3}')"
echo "    Windows partition GUID before: $WIN_PART_GUID_BEFORE ($WIN_PART_SECTORS_BEFORE sectors)"

cat > "$WORK_DIR/guest-alongside.sh" <<'GUEST_EOF'
#!/usr/bin/env bash
set -euo pipefail

echo "--- Guest: formatting fake Windows ESP + NTFS on /dev/vda ---"
mkfs.vfat -F 32 -n WINDOWS_ESP /dev/vda1 >/dev/null
mkfs.ntfs -F -Q -L Windows /dev/vda2 >/dev/null

mkdir -p /mnt/esp /mnt/win
mount /dev/vda1 /mnt/esp
mkdir -p /mnt/esp/EFI/Microsoft/Boot
printf 'FAKE_WINDOWS_BOOTMGFW_BINARY_PAYLOAD_1234567890' > /mnt/esp/EFI/Microsoft/Boot/bootmgfw.efi
BOOTMGFW_SHA_BEFORE="$(sha256sum /mnt/esp/EFI/Microsoft/Boot/bootmgfw.efi | awk '{print $1}')"
umount /mnt/esp

mount -t ntfs3 /dev/vda2 /mnt/win || ntfs-3g /dev/vda2 /mnt/win
mkdir -p /mnt/win/Windows/System32 /mnt/win/Users/Alex/Documents
printf 'FAKE_NTOSKRNL_CONTENT_DO_NOT_CORRUPT' > /mnt/win/Windows/System32/ntoskrnl.exe
printf 'Master thesis draft in systems engineering - Harbor Technical Institute\n' > /mnt/win/Users/Alex/Documents/thesis.txt
dd if=/dev/urandom of=/mnt/win/Users/Alex/Documents/data.bin bs=1M count=8 status=none
WIN_HASHES_BEFORE="$(cd /mnt/win && sha256sum Windows/System32/ntoskrnl.exe Users/Alex/Documents/thesis.txt Users/Alex/Documents/data.bin)"
echo "Windows hashes BEFORE:"
echo "$WIN_HASHES_BEFORE"
echo "bootmgfw.efi BEFORE: $BOOTMGFW_SHA_BEFORE"
umount /mnt/win

WIN_GUID_BEFORE="$(sgdisk -i 2 /dev/vda | awk '/Partition unique GUID:/ {print $4}')"
WIN_SEC_BEFORE="$(sgdisk -i 2 /dev/vda | awk '/Partition size:/ {print $3}')"

echo "--- Guest: running sios install --choice alongside --real ---"
sios install \
  --choice alongside \
  --target-disk /dev/vda \
  --min-sios-gb 4 \
  --min-old-free-gb 2 \
  --extra-cmdline "console=tty0 console=ttyS0,115200n8" \
  --real \
  --i-understand-this-will-modify-disks \
  --json > /tmp/install-result.json
cat /tmp/install-result.json

python3 - <<'PYEOF'
import json
data = json.load(open("/tmp/install-result.json"))
assert data["ok"] is True, f"Install failed: {data}"
assert data["mode"] == "alongside"
assert data["boot_menu_entries"] == ["SiOS", "Your old OS"], f"Bad menu: {data['boot_menu_entries']}"
print("INSTALL_JSON_OK menu=", data["boot_menu_entries"], "snapshot=", data["initial_snapshot"])
PYEOF

WIN_GUID_AFTER="$(sgdisk -i 2 /dev/vda | awk '/Partition unique GUID:/ {print $4}')"
WIN_SEC_AFTER="$(sgdisk -i 2 /dev/vda | awk '/Partition size:/ {print $3}')"
echo "Windows GUID before=$WIN_GUID_BEFORE after=$WIN_GUID_AFTER"
echo "Windows sectors before=$WIN_SEC_BEFORE after=$WIN_SEC_AFTER"
test "$WIN_GUID_BEFORE" = "$WIN_GUID_AFTER"
test "$WIN_SEC_AFTER" -lt "$WIN_SEC_BEFORE"

echo "--- Guest: verifying ESP reused & bootmgfw.efi intact ---"
ESP_COUNT="$(sgdisk -p /dev/vda | grep -c 'EF00' || true)"
echo "ESP_COUNT=$ESP_COUNT"
test "$ESP_COUNT" -eq 1
mount /dev/vda1 /mnt/esp
BOOTMGFW_SHA_AFTER="$(sha256sum /mnt/esp/EFI/Microsoft/Boot/bootmgfw.efi | awk '{print $1}')"
echo "bootmgfw.efi AFTER: $BOOTMGFW_SHA_AFTER"
test "$BOOTMGFW_SHA_BEFORE" = "$BOOTMGFW_SHA_AFTER"
umount /mnt/esp

echo "--- Guest: verifying NTFS files intact after shrink ---"
mount -t ntfs3 -o ro /dev/vda2 /mnt/win || ntfs-3g -o ro /dev/vda2 /mnt/win
WIN_HASHES_AFTER="$(cd /mnt/win && sha256sum Windows/System32/ntoskrnl.exe Users/Alex/Documents/thesis.txt Users/Alex/Documents/data.bin)"
echo "Windows hashes AFTER:"
echo "$WIN_HASHES_AFTER"
test "$WIN_HASHES_BEFORE" = "$WIN_HASHES_AFTER"
umount /mnt/win

echo "ALONGSIDE_INSTALL_AND_VERIFY_PASSED"
GUEST_EOF
chmod +x "$WORK_DIR/guest-alongside.sh"

echo "==> [2/4] Booting ISO + fake Windows disk in QEMU (UEFI Secure Boot) and running alongside install..."
python3 "$HARNESS" \
  --mode uefi-secboot \
  --kind "cdrom+disk:$DISK_IMG" \
  --image "$ISO_PATH" \
  --ram 2560 \
  --timeout 300 \
  --script-file "$WORK_DIR/guest-alongside.sh" \
  --log "$WORK_DIR/install.log"

echo "==> [3/4] Booting the INSTALLED disk directly (no CD-ROM) under UEFI Secure Boot..."
python3 "$HARNESS" \
  --mode uefi-secboot \
  --kind disk \
  --image "$DISK_IMG" \
  --ram 2048 \
  --timeout 240 \
  --cmd "echo INSTALLED_ALONGSIDE_BOOT_OK && findmnt / && lsblk -o NAME,FSTYPE,SIZE,MOUNTPOINT && grep menuentry /boot/grub/grub.cfg" \
  --log "$WORK_DIR/boot-installed.log"

echo "==> [4/4] Cleaning up virtual disk image..."
rm -rf "$WORK_DIR"
echo "ALL ALONGSIDE QEMU CHECKS PASSED!"
