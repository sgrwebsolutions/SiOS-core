#!/usr/bin/env bash
# Build the SiOS Debian 13 hybrid live/install ISO (BIOS + UEFI + Secure Boot, < 2 GB).
# Includes SiOS, Ollama CPU/Vulkan runtime, and pre-imported qwen2.5:0.5b offline fallback model.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT_DIR="${SIOS_ISO_OUT_DIR:-/workspace/sios-iso}"
ISO_NAME="${SIOS_ISO_NAME:-sios-0.2.0-stage5-amd64.iso}"
ISO_PATH="$OUT_DIR/$ISO_NAME"
WORK_DIR="${SIOS_ISO_WORK_DIR:-/tmp/sios-iso-work}"
ROOTFS="$WORK_DIR/rootfs"
ISO_DIR="$WORK_DIR/iso"
MODEL_GGUF="${SIOS_TINY_MODEL:-/workspace/sios-models/qwen2.5-0.5b-instruct-q4_k_m.gguf}"
MODEL_SHA256="74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db"
MAX_ISO_BYTES=$((2 * 1024 * 1024 * 1024))

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root (sudo $0)" >&2
  exit 1
fi

if [ ! -f "$MODEL_GGUF" ]; then
  echo "Tiny offline fallback model missing: $MODEL_GGUF" >&2
  exit 1
fi

echo "==> Verifying tiny fallback model SHA-256..."
ACTUAL_SHA="$(sha256sum "$MODEL_GGUF" | awk '{print $1}')"
if [ "$ACTUAL_SHA" != "$MODEL_SHA256" ]; then
  echo "SHA-256 mismatch for $MODEL_GGUF: expected $MODEL_SHA256, got $ACTUAL_SHA" >&2
  exit 1
fi

safe_unmount_tree() {
  local target_dir="${1:-}"
  [ -n "$target_dir" ] || return 0
  [ -e "$target_dir" ] || return 0
  local real_target
  real_target="$(readlink -f "$target_dir" 2>/dev/null || printf '%s' "$target_dir")"
  real_target="${real_target%/}"
  [ -n "$real_target" ] && [ "$real_target" != "/" ] || {
    echo "Refusing to unmount root directory" >&2
    return 1
  }

  local mounts
  mounts="$(awk -v prefix="$real_target" '
    {
      mp = $2
      gsub(/\\040/, " ", mp)
      if (mp == prefix || index(mp, prefix "/") == 1) {
        print length(mp) "	" mp
      }
    }
  ' /proc/mounts | sort -rn | cut -f2-)"

  if [ -n "$mounts" ]; then
    while IFS= read -r mp; do
      [ -n "$mp" ] || continue
      umount "$mp" 2>/dev/null || umount -R "$mp" 2>/dev/null || true
    done <<< "$mounts"
  fi

  local remaining
  remaining="$(awk -v prefix="$real_target" '
    {
      mp = $2
      gsub(/\\040/, " ", mp)
      if (mp == prefix || index(mp, prefix "/") == 1) {
        print mp
      }
    }
  ' /proc/mounts)"

  if [ -n "$remaining" ]; then
    echo "ERROR: Refusing to delete $target_dir — active mountpoints remain:" >&2
    printf '%s\n' "$remaining" >&2
    return 1
  fi
  return 0
}


# Persistent package download cache (see scripts/iso_pkg_cache_proxy.py).
# SIOS_ISO_CACHE_DIR overrides the location; SIOS_ISO_NO_CACHE=1 disables it.
PKG_CACHE_DIR="${SIOS_ISO_CACHE_DIR:-/workspace/sios-cache}"
PKG_PROXY_PID=""
PKG_PROXY_PORT_FILE=""
stop_pkg_cache_proxy() {
  if [ -n "$PKG_PROXY_PID" ]; then
    kill "$PKG_PROXY_PID" 2>/dev/null || true
    wait "$PKG_PROXY_PID" 2>/dev/null || true
    PKG_PROXY_PID=""
  fi
  if [ -n "$PKG_PROXY_PORT_FILE" ]; then
    rm -f "$PKG_PROXY_PORT_FILE"
  fi
}
cleanup_mounts() {
  safe_unmount_tree "$WORK_DIR" || true
  stop_pkg_cache_proxy
}
trap cleanup_mounts EXIT INT TERM

APT_PROXY_URL=""
if [ "${SIOS_ISO_NO_CACHE:-0}" != "1" ] && mkdir -p "$PKG_CACHE_DIR/apt" 2>/dev/null; then
  PKG_PROXY_PORT_FILE="$(mktemp /tmp/sios-iso-cache-port-XXXXXX)"
  rm -f "$PKG_PROXY_PORT_FILE"
  python3 "$REPO_ROOT/scripts/iso_pkg_cache_proxy.py" --cache-dir "$PKG_CACHE_DIR/apt" \
    --port-file "$PKG_PROXY_PORT_FILE" > "$PKG_CACHE_DIR/proxy.log" 2>&1 &
  PKG_PROXY_PID=$!
  for _ in $(seq 1 50); do
    [ -s "$PKG_PROXY_PORT_FILE" ] && break
    sleep 0.1
  done
  if [ -s "$PKG_PROXY_PORT_FILE" ]; then
    APT_PROXY_URL="http://127.0.0.1:$(cat "$PKG_PROXY_PORT_FILE")"
    echo "==> Package cache: $PKG_CACHE_DIR/apt (proxy $APT_PROXY_URL)"
  else
    echo "==> Package cache proxy did not start; continuing without cache" >&2
    stop_pkg_cache_proxy
  fi
fi

mkdir -p "$OUT_DIR"
if ! safe_unmount_tree "$WORK_DIR"; then
  echo "ERROR: Cannot safely clean $WORK_DIR while filesystems are still mounted. Aborting before rm -rf." >&2
  exit 1
fi
rm -rf "$WORK_DIR"
mkdir -p "$ROOTFS" "$ISO_DIR/live" "$ISO_DIR/boot/grub" "$ISO_DIR/EFI/BOOT" "$ISO_DIR/EFI/debian"

echo "==> [1/6] Bootstrapping minimal Debian 13 (trixie) rootfs..."
if [ -n "$APT_PROXY_URL" ]; then
  # Passed through the environment so no proxy setting is stored in the rootfs.
  export http_proxy="$APT_PROXY_URL"
fi
if command -v debootstrap >/dev/null 2>&1; then
  debootstrap --variant=minbase --arch=amd64 trixie "$ROOTFS" http://deb.debian.org/debian
elif command -v mmdebstrap >/dev/null 2>&1; then
  mmdebstrap --variant=minbase --arch=amd64 trixie "$ROOTFS" http://deb.debian.org/debian
else
  echo "Neither debootstrap nor mmdebstrap is installed" >&2
  exit 1
fi

echo "==> [2/6] Configuring system and installing kernel, live-boot, and installer tools..."
cat > "$ROOTFS/etc/apt/sources.list" <<'EOF'
deb http://deb.debian.org/debian trixie main contrib non-free-firmware
deb http://deb.debian.org/debian-security trixie-security main contrib non-free-firmware
EOF

echo "sios" > "$ROOTFS/etc/hostname"
cat > "$ROOTFS/etc/hosts" <<'EOF'
127.0.0.1 localhost
127.0.1.1 sios
EOF

mount --bind /dev "$ROOTFS/dev"
mount --bind /dev/pts "$ROOTFS/dev/pts"
mount -t proc proc "$ROOTFS/proc"
mount -t sysfs sys "$ROOTFS/sys"

if [ -n "$APT_PROXY_URL" ]; then
  printf 'Acquire::http::Proxy "%s";\n' "$APT_PROXY_URL" > "$ROOTFS/etc/apt/apt.conf.d/01sios-build-cache"
fi
chroot "$ROOTFS" /bin/bash -e <<'CHROOT_EOF'
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends   linux-image-amd64 live-boot systemd-sysv initramfs-tools   btrfs-progs ntfs-3g parted gdisk fdisk dosfstools os-prober smartmontools   grub-pc-bin grub-efi-amd64-bin grub-efi-amd64-signed shim-signed   bubblewrap python3 python3-minimal python3-cryptography python3-seccomp curl ca-certificates iproute2 dhcpcd-base   network-manager wpasupplicant firmware-linux-free firmware-iwlwifi firmware-realtek firmware-atheros firmware-brcm80211   polkitd pkexec nftables rsync sudo zstd squashfs-tools util-linux udev kmod procps \
  labwc xwayland gir1.2-gtk-4.0 gir1.2-gtk4layershell-1.0 python3-gi python3-gi-cairo librsvg2-common fonts-cantarell foot wlr-randr alsa-utils pulseaudio-utils wireplumber pipewire-pulse libpipewire-0.3-modules libspa-0.2-modules brightnessctl grim slurp wlsunset swaylock libdrm2 systemd-zram-generator earlyoom bluez cups-client power-profiles-daemon xdg-utils

# Start NetworkManager asynchronously via timers.target (Upgrade 107 / ADR 0183):
# Ethernet and Wi-Fi start immediately in parallel with dbus/login without blocking multi-user.target (+4.4 s critical chain).
rm -f /etc/systemd/system/multi-user.target.wants/NetworkManager.service \
      /etc/systemd/system/multi-user.target.wants/NetworkManager-dispatcher.service 2>/dev/null || true
cat > /etc/systemd/system/sios-network-boot.timer <<'NMTIMER_EOF'
[Unit]
Description=Start NetworkManager asynchronously on boot

[Timer]
OnActiveSec=0
AccuracySec=50ms
Unit=NetworkManager.service

[Install]
WantedBy=timers.target
NMTIMER_EOF
mkdir -p /etc/systemd/system/timers.target.wants
ln -sf /etc/systemd/system/sios-network-boot.timer /etc/systemd/system/timers.target.wants/sios-network-boot.timer

# Boot-time diet (Upgrade 103 / ADR 0179): disable/mask non-essential boot waiters & background timers
systemctl disable NetworkManager-wait-online.service 2>/dev/null || true
systemctl mask NetworkManager-wait-online.service 2>/dev/null || true
systemctl mask ModemManager.service 2>/dev/null || true
systemctl disable apt-daily.timer apt-daily-upgrade.timer dpkg-db-backup.timer fstrim.timer 2>/dev/null || true
systemctl disable smartmontools.service systemd-pstore.service remote-fs.target grub-common.service 2>/dev/null || true

# Everyday-task daemons on-demand (Upgrade 106 / ADR 0182): keep D-Bus activation, skip eager boot start
# udev starts bluetooth.target only when a Bluetooth adapter exists, allowing paired devices to reconnect.
mkdir -p /etc/systemd/system/bluetooth.target.wants
ln -sf /usr/lib/systemd/system/bluetooth.service /etc/systemd/system/bluetooth.target.wants/bluetooth.service
rm -f /etc/systemd/system/multi-user.target.wants/bluetooth.service \
      /etc/systemd/system/graphical.target.wants/power-profiles-daemon.service \
      /etc/systemd/system/multi-user.target.wants/power-profiles-daemon.service 2>/dev/null || true
if [ -f /usr/lib/systemd/system/bluetooth.service ]; then
  ln -sf /usr/lib/systemd/system/bluetooth.service /etc/systemd/system/dbus-org.bluez.service
fi

# Boot critical-chain diet (Upgrade 106 / ADR 0182): let local user session start without blocking on network.target;
# NetworkManager still starts in parallel for Wi-Fi/Ethernet.
# Use a full unit override: ordering is preserved for local filesystems and user lookup,
# while NetworkManager and wpasupplicant continue to start independently.
mkdir -p /etc/NetworkManager/conf.d
rm -f /etc/systemd/system/systemd-user-sessions.service.d/10-sios-no-network-wait.conf
sed '/^After=/s/ network\.target//' /usr/lib/systemd/system/systemd-user-sessions.service > /etc/systemd/system/systemd-user-sessions.service
if grep -Eq '^After=(.* )?network\.target( |$)' /etc/systemd/system/systemd-user-sessions.service; then
  echo "Failed to remove network ordering from systemd-user-sessions.service" >&2
  exit 1
fi
cat > /etc/NetworkManager/conf.d/10-sios-fastboot.conf <<'NM_EOF'
[connectivity]
enabled=false
NM_EOF

# Weak-PC Performance Diet (ADR 0055 / ADR 0178 / ADR 0183): zram swap, journald RAM cap, sysctl, and earlyoom protecting SiOS UI
mkdir -p /etc/systemd /etc/systemd/journald.conf.d /etc/sysctl.d /etc/default
cat > /etc/systemd/journald.conf.d/10-sios-diet.conf <<'JOURNALD_EOF'
[Journal]
RuntimeMaxUse=8M
RuntimeKeepFree=32M
SystemMaxUse=32M
JOURNALD_EOF
cat > /etc/systemd/zram-generator.conf <<'ZRAM_EOF'
[zram0]
zram-size = min(ram / 2, 4096)
compression-algorithm = zstd
ZRAM_EOF
cat > /etc/sysctl.d/99-sios-diet.conf <<'SYSCTL_EOF'
vm.swappiness = 100
vm.vfs_cache_pressure = 120
vm.page-cluster = 0
SYSCTL_EOF
cat > /etc/default/earlyoom <<'OOM_EOF'
EARLYOOM_ARGS="-r 60 -m 5 -s 5 --avoid ^(sios-ui|labwc|sios-chat|sios-voice)$"
OOM_EOF
systemctl enable earlyoom.service || ln -sf /usr/lib/systemd/system/earlyoom.service /etc/systemd/system/multi-user.target.wants/earlyoom.service

# Ensure btrfs is in initramfs for booting installed Btrfs @ subvolume
grep -qxF btrfs /etc/initramfs-tools/modules || echo btrfs >> /etc/initramfs-tools/modules
update-initramfs -u -k all

# Mark rootfs as live ISO (removed by installer when copying to installed disk)
touch /etc/sios-live-iso

# Lock root account; create unprivileged sios user in sudo group (password set during first-boot setup)
passwd -l root
useradd -m -s /bin/bash -G sudo,input sios || true
passwd -l sios

# Narrow allowlisted privilege helper (strict command allowlist + live-ISO guard)
mkdir -p /usr/local/libexec /usr/share/polkit-1/actions
cat > /usr/local/libexec/sios-priv-helper <<'HELPER_EOF'
#!/usr/bin/env bash
set -euo pipefail
case "${1:-}" in
  apt-update)
    exec /usr/bin/apt-get update -qq
    ;;
  apt-install)
    shift
    [ "$#" -ge 1 ] || { echo "missing package" >&2; exit 1; }
    for pkg in "$@"; do
      [[ "$pkg" =~ ^[a-z0-9][a-z0-9+.-]{0,63}$ ]] || { echo "Invalid package name: $pkg" >&2; exit 1; }
    done
    for pkg in "$@"; do
      if [ "$pkg" = wine32 ] || [ "$pkg" = "wine32:i386" ]; then
        if ! /usr/bin/dpkg --print-foreign-architectures 2>/dev/null | /bin/grep -qx i386; then
          /usr/bin/dpkg --add-architecture i386
          /usr/bin/apt-get update -qq
        fi
      fi
    done
    /usr/bin/apt-get install -y --no-install-recommends -- "$@"
    # Finish deferred package triggers before returning: Wine creates its
    # /usr/bin/wine alternative and copies required DLLs in these triggers.
    /usr/bin/dpkg --configure --pending
    /usr/bin/dpkg --triggers-only --pending
    for pkg in "$@"; do
      if [ "$pkg" = wine ] || [ "$pkg" = wine64 ]; then
        if [ ! -x /usr/bin/wine ] || [ ! -f /usr/lib/x86_64-linux-gnu/wine/x86_64-windows/zlib1.dll ]; then
          /usr/bin/dpkg-trigger wine
          /usr/bin/dpkg-trigger /usr/x86_64-w64-mingw32/lib/zlib1.dll
          /usr/bin/dpkg --configure --pending
        fi
      fi
    done
    /bin/sync
    exit 0
    ;;
  app-install)
    # Narrowly scoped app/Wine installer backed by first-run permission ("Let SiOS install and set up apps for me", ADR 0187).
    # Fail-closed if user revoked permission in Control Center OR if any package is outside the curated allowlist.
    if [ -f /home/sios/.sios/app_install_permission_revoked ]; then
      echo "Automatic app installs are turned off by the user" >&2
      exit 1
    fi
    shift
    [ "$#" -ge 1 ] || { echo "missing package" >&2; exit 1; }
    for pkg in "$@"; do
      case "$pkg" in
        wine|wine64|wine32|wine32:i386|vlc|gimp|inkscape|libreoffice|firefox-esr|chromium|audacity|obs-studio|blender|kdenlive|krita|thunderbird|evince|file-roller|p7zip-full|unrar-free|ffmpeg|imagemagick|fuse|libfuse2|squashfs-tools|flatpak|mpv|shotwell|rhythmbox|simple-scan|transmission-gtk|htop|wmctrl|xdotool|xclip|wl-clipboard|grim|slurp|scrot|flameshot)
          ;;
        *)
          echo "Package not in SiOS app-install allowlist: $pkg" >&2
          exit 1
          ;;
      esac
    done
    # Fresh installs ship with empty apt lists (build_iso removes them).
    # Refresh missing or stale lists only in Connected mode while online.
    # If a refresh is required but not allowed or fails, stop before install.
    _lists_missing=1
    _lists_stale=0
    _newest=0
    if [ -d /var/lib/apt/lists ]; then
      while IFS= read -r _lf; do
        case "$_lf" in
          *lock|*/partial/*) continue ;;
        esac
        _lists_missing=0
        _mt=$(stat -c %Y "$_lf" 2>/dev/null || echo 0)
        if [ "$_mt" -gt "$_newest" ]; then _newest=$_mt; fi
      done < <(find /var/lib/apt/lists -type f ! -name lock 2>/dev/null || true)
    fi
    if [ "$_lists_missing" -eq 0 ]; then
      _now=$(date +%s)
      if [ $((_now - _newest)) -gt 86400 ]; then _lists_stale=1; fi
    fi
    if [ "$_lists_missing" -eq 1 ] || [ "$_lists_stale" -eq 1 ]; then
      _mode=local
      _user="${SUDO_USER:-}"
      if [ -z "$_user" ] && [ -n "${PKEXEC_UID:-}" ]; then
        _user=$(getent passwd "$PKEXEC_UID" | cut -d: -f1 || true)
      fi
      _uhome=""
      if [ -n "$_user" ]; then
        _uhome=$(getent passwd "$_user" | cut -d: -f6 || true)
      fi
      _cfg=""
      if [ -n "${SIOS_HOME:-}" ] && [ -f "${SIOS_HOME}/config.json" ]; then
        _cfg="${SIOS_HOME}/config.json"
      elif [ -n "$_uhome" ] && [ -f "$_uhome/.sios/config.json" ]; then
        _cfg="$_uhome/.sios/config.json"
      elif [ -f /home/sios/.sios/config.json ]; then
        _cfg=/home/sios/.sios/config.json
      fi
      if [ -n "$_cfg" ]; then
        _mode=$(python3 -c 'import json,sys
try:
 print(json.load(open(sys.argv[1])).get("mode","local"))
except Exception:
 print("local")' "$_cfg" 2>/dev/null || echo local)
      fi
      if [ "$_mode" != connected ]; then
        echo "Package lists are missing or stale, and SiOS is in Local mode, so they were not refreshed. Nothing was installed." >&2
        exit 1
      fi
      if [ "${SIOS_OFFLINE:-}" = 1 ]; then
        echo "Package lists are missing or stale, and this PC is offline, so they were not refreshed. Nothing was installed." >&2
        exit 1
      fi
      if ! /bin/ip route show default 2>/dev/null | /bin/grep -q .; then
        echo "Package lists are missing or stale, and this PC is offline, so they were not refreshed. Nothing was installed." >&2
        exit 1
      fi
      if ! /usr/bin/timeout 90 /usr/bin/apt-get update -qq; then
        echo "Could not refresh package lists. Nothing was installed." >&2
        exit 1
      fi
    fi
    /usr/bin/apt-get install -y --no-install-recommends -- "$@"
    /usr/bin/dpkg --configure --pending
    /usr/bin/dpkg --triggers-only --pending
    for pkg in "$@"; do
      if [ "$pkg" = wine ] || [ "$pkg" = wine64 ]; then
        if [ ! -x /usr/bin/wine ] || [ ! -f /usr/lib/x86_64-linux-gnu/wine/x86_64-windows/zlib1.dll ]; then
          /usr/bin/dpkg-trigger wine
          /usr/bin/dpkg-trigger /usr/x86_64-w64-mingw32/lib/zlib1.dll
          /usr/bin/dpkg --configure --pending
        fi
      fi
    done
    /bin/sync
    exit 0
    ;;
  apt-remove)
    pkg="${2:?missing package}"
    [[ "$pkg" =~ ^[a-z0-9][a-z0-9+.-]{0,63}$ ]] || { echo "Invalid package name" >&2; exit 1; }
    exec /usr/bin/apt-get remove -y -- "$pkg"
    ;;
  apt-purge)
    shift
    [ "$#" -ge 1 ] || { echo "missing package" >&2; exit 1; }
    for pkg in "$@"; do
      [[ "$pkg" =~ ^[a-z0-9][a-z0-9+.-]{0,63}$ ]] || { echo "Invalid package name: $pkg" >&2; exit 1; }
    done
    exec /usr/bin/apt-get purge -y -- "$@"
    ;;
  apt-autoremove)
    exec /usr/bin/apt-get autoremove -y --purge
    ;;
  dpkg-add-arch)
    arch="${2:?missing arch}"
    [[ "$arch" =~ ^[a-z0-9]{2,16}$ ]] || { echo "Invalid arch" >&2; exit 1; }
    exec /usr/bin/dpkg --add-architecture "$arch"
    ;;
  dpkg-remove-arch)
    arch="${2:?missing arch}"
    [[ "$arch" =~ ^[a-z0-9]{2,16}$ ]] || { echo "Invalid arch" >&2; exit 1; }
    exec /usr/bin/dpkg --remove-architecture "$arch"
    ;;
  apt-sources-write)
    src="${2:?missing src}"
    dst="${3:?missing dst}"
    [[ "$dst" == "/etc/apt/sources.list" || "$dst" == /etc/apt/sources.list.d/*.list || "$dst" == /etc/apt/sources.list.d/*.sources ]] || { echo "Invalid apt sources target" >&2; exit 1; }
    exec /bin/cp -- "$src" "$dst"
    ;;
  steam-debconf)
    printf 'steam steam/question select I AGREE\nsteam steam/license note\n' | /usr/bin/debconf-set-selections
    ;;
  flatpak-remote-add)
    exec /usr/bin/flatpak remote-add --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
    ;;
  flatpak-install)
    app="${2:?missing app}"
    [[ "$app" =~ ^[A-Za-z0-9._-]{3,128}$ ]] || { echo "Invalid flatpak id" >&2; exit 1; }
    exec /usr/bin/flatpak install -y flathub "$app"
    ;;
  flatpak-uninstall)
    app="${2:?missing app}"
    [[ "$app" =~ ^[A-Za-z0-9._-]{3,128}$ ]] || { echo "Invalid flatpak id" >&2; exit 1; }
    exec /usr/bin/flatpak uninstall -y "$app"
    ;;
  systemctl-enable)
    svc="${2:?missing service}"
    [[ "$svc" =~ ^[A-Za-z0-9@_.-]{1,64}$ ]] || { echo "Invalid service" >&2; exit 1; }
    exec /usr/bin/systemctl enable --now -- "$svc"
    ;;
  systemctl-disable)
    svc="${2:?missing service}"
    [[ "$svc" =~ ^[A-Za-z0-9@_.-]{1,64}$ ]] || { echo "Invalid service" >&2; exit 1; }
    exec /usr/bin/systemctl disable --now -- "$svc"
    ;;
  useradd-family)
    uname="${2:?missing username}"
    [[ "$uname" =~ ^sios-[a-z0-9_-]{1,26}$ ]] || { echo "Invalid family username" >&2; exit 1; }
    exec /usr/sbin/useradd -m -s /usr/sbin/nologin -- "$uname"
    ;;
  family-prep-home)
    uname="${2:?missing username}"
    [[ "$uname" =~ ^sios-[a-z0-9_-]{1,26}$ ]] || { echo "Invalid family username" >&2; exit 1; }
    home_dir="$(getent passwd "$uname" | cut -d: -f6)"
    [ -n "$home_dir" ] && [ -d "$home_dir" ] || { echo "Home not found" >&2; exit 1; }
    mkdir -p "$home_dir/Documents" "$home_dir/.sios/personal" "$home_dir/.sios/privacy"
    chown -R "$uname:$uname" "$home_dir"
    chmod 700 "$home_dir"
    ;;
  family-chmod-home)
    uname="${2:?missing username}"
    [[ "$uname" =~ ^sios-[a-z0-9_-]{1,26}$ ]] || { echo "Invalid family username" >&2; exit 1; }
    home_dir="$(getent passwd "$uname" | cut -d: -f6)"
    [ -n "$home_dir" ] && [ -d "$home_dir" ] || { echo "Home not found" >&2; exit 1; }
    chmod 700 "$home_dir"
    ;;
  family-seat-start)
    uname="${2:?missing username}"
    sock="${3:?missing sock}"
    home_dir="${4:?missing home}"
    [[ "$uname" =~ ^sios-[a-z0-9_-]{1,26}$ ]] || { echo "Invalid family username" >&2; exit 1; }
    exec /usr/sbin/runuser -u "$uname" -- /usr/bin/python3 -m sios.family.seat_worker "$sock" "$home_dir"
    ;;
  family-seat-call)
    sock="${2:?missing sock}"
    exec /usr/bin/python3 -c 'import socket,sys; c=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM); c.settimeout(5); c.connect(sys.argv[1]); c.sendall((sys.stdin.read().strip()+"\n").encode()); d=b"";
while not d.endswith(b"\n"):
 ch=c.recv(65536)
 if not ch: break
 d+=ch
c.close(); sys.stdout.write(d.decode())' "$sock"
    ;;
  family-seat-signal)
    sig="${2:?missing sig}"
    pid="${3:?missing pid}"
    [[ "$sig" =~ ^(STOP|CONT|TERM)$ ]] || { echo "Invalid signal" >&2; exit 1; }
    [[ "$pid" =~ ^[0-9]{1,9}$ ]] || { echo "Invalid pid" >&2; exit 1; }
    owner="$(ps -o user= -p "$pid" 2>/dev/null | tr -d ' ' || true)"
    [[ "$owner" =~ ^sios-[a-z0-9_-]{1,26}$ ]] || { echo "Denied: target pid not owned by sios family account" >&2; exit 1; }
    exec /bin/kill "-$sig" "$pid"
    ;;
  guest-start)
    /usr/sbin/userdel -r sios-guest >/dev/null 2>&1 || true
    /usr/sbin/useradd -m -s /usr/sbin/nologin sios-guest
    home_dir="$(getent passwd sios-guest | cut -d: -f6)"
    chmod 700 "$home_dir"
    echo "$home_dir"
    ;;
  guest-end)
    /usr/bin/pkill -u sios-guest >/dev/null 2>&1 || true
    for folder in /tmp /var/tmp /dev/shm; do
      /usr/bin/find "$folder" -xdev -user sios-guest -delete 2>/dev/null || true
    done
    home_dir="$(getent passwd sios-guest | cut -d: -f6 || true)"
    /usr/sbin/userdel -r sios-guest >/dev/null 2>&1 || true
    if [ -n "$home_dir" ] && [ -d "$home_dir" ]; then
      rm -rf -- "$home_dir"
    fi
    ;;
  guest-check-leftovers)
    for folder in /tmp /var/tmp /dev/shm; do
      /usr/bin/find "$folder" -xdev -user sios-guest 2>/dev/null || true
    done
    ;;
  kidnet-clear)
    /usr/sbin/nft delete table ip sios_kid 2>/dev/null || true
    /usr/sbin/nft delete table ip6 sios_kid 2>/dev/null || true
    /usr/sbin/nft delete table inet sios_kid 2>/dev/null || true
    ;;
  kidnet-apply)
    shift
    exec /usr/sbin/nft "$@"
    ;;
  init-sios-password)
    # One-time first-boot password setup ONLY while sios account is still locked
    pw_status="$(/usr/bin/passwd -S sios 2>/dev/null | awk '{print $2}' || true)"
    if [ "$pw_status" != "L" ] || [ -f /home/sios/.sios/admin_password_set ]; then
      echo "Denied: initial password already set; use authenticated set-sios-password" >&2
      exit 1
    fi
    IFS= read -r newpw
    [ -n "$newpw" ] || { echo "Empty password rejected" >&2; exit 1; }
    printf 'sios:%s\n' "$newpw" | /usr/sbin/chpasswd
    /usr/bin/passwd -u sios >/dev/null 2>&1 || true
    ;;
  set-sios-password)
    IFS= read -r newpw
    [ -n "$newpw" ] || { echo "Empty password rejected" >&2; exit 1; }
    printf 'sios:%s\n' "$newpw" | /usr/sbin/chpasswd
    /usr/bin/passwd -u sios >/dev/null 2>&1 || true
    ;;
  timedatectl-set)
    tz="${2:?missing timezone}"
    [[ "$tz" =~ ^[A-Za-z0-9_/+.-]{1,64}$ ]] || { echo "Invalid timezone" >&2; exit 1; }
    exec /usr/bin/timedatectl set-timezone -- "$tz"
    ;;
  nmcli-status)
    exec /usr/bin/nmcli general status
    ;;
  backlight-set)
    pct="${2:?missing brightness percent}"
    [[ "$pct" =~ ^[0-9]{1,3}$ ]] && [ "$pct" -ge 5 ] && [ "$pct" -le 100 ] || { echo "Invalid brightness percent" >&2; exit 1; }
    for bl in /sys/class/backlight/*; do
      [ -r "$bl/max_brightness" ] && [ -w "$bl/brightness" ] || continue
      max_b="$(cat "$bl/max_brightness")"
      val=$(( (max_b * pct) / 100 ))
      [ "$val" -lt 1 ] && val=1
      printf '%s\n' "$val" > "$bl/brightness"
      exit 0
    done
    echo "No controllable backlight found" >&2
    exit 1
    ;;
  install-disk)
    if [ ! -f /etc/sios-live-iso ] && [ ! -d /run/live/medium ]; then
      echo "Denied: install-disk is only allowed when booted on the live ISO" >&2
      exit 1
    fi
    shift
    exec /usr/local/bin/sios installer "$@"
    ;;
  *)
    echo "Denied: unallowlisted privileged operation" >&2
    exit 1
    ;;
esac
HELPER_EOF
chown root:root /usr/local/libexec/sios-priv-helper
chmod 0755 /usr/local/libexec/sios-priv-helper

# Polkit policy: require admin/user password for pkexec /usr/local/libexec/sios-priv-helper
cat > /usr/share/polkit-1/actions/org.sios.priv-helper.policy <<'POLKIT_EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE policyconfig PUBLIC
 "-//freedesktop//DTD PolicyKit Policy Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/PolicyKit/1/policyconfig.dtd">
<policyconfig>
  <action id="org.sios.priv-helper.exec">
    <description>Run SiOS privileged system operation</description>
    <message>Authentication is required to perform this SiOS system operation</message>
    <defaults>
      <allow_any>auth_admin</allow_any>
      <allow_inactive>auth_admin</allow_inactive>
      <allow_active>auth_admin</allow_active>
    </defaults>
    <annotate key="org.freedesktop.policykit.exec.path">/usr/local/libexec/sios-priv-helper</annotate>
  </action>
  <action id="org.sios.priv-helper.app-install">
    <description>Install allowlisted apps and Wine compatibility for SiOS</description>
    <message>Install an allowlisted app for SiOS</message>
    <defaults>
      <allow_any>auth_admin</allow_any>
      <allow_inactive>auth_admin</allow_inactive>
      <allow_active>yes</allow_active>
    </defaults>
    <annotate key="org.freedesktop.policykit.exec.path">/usr/local/libexec/sios-priv-helper</annotate>
    <annotate key="org.freedesktop.policykit.exec.argv1">app-install</annotate>
  </action>
</policyconfig>
POLKIT_EOF

# Narrowly scoped polkit rule for allowlisted app-install only (ADR 0187); all other ops stay auth_admin
mkdir -p /etc/polkit-1/rules.d
cat > /etc/polkit-1/rules.d/49-sios-app-install.rules <<'POLKIT_RULE_EOF'
polkit.addRule(function(action, subject) {
    if (action.id == "org.sios.priv-helper.app-install" &&
        subject.user == "sios" &&
        subject.local &&
        subject.active) {
        return polkit.Result.YES;
    }
});
POLKIT_RULE_EOF
chmod 644 /etc/polkit-1/rules.d/49-sios-app-install.rules

# Sudoers: NEVER NOPASSWD for install-disk, set-sios-password, apt-install, or firewall (kidnet-*)!
cat > /etc/sudoers.d/sios-helper <<'SUDOERS_EOF'
# Sensitive operations (disk install, password change, software install, firewall mutations) require user's account password
sios ALL=(root) /usr/local/libexec/sios-priv-helper install-disk *, /usr/local/libexec/sios-priv-helper set-sios-password, /usr/local/libexec/sios-priv-helper apt-install *, /usr/local/libexec/sios-priv-helper kidnet-clear, /usr/local/libexec/sios-priv-helper kidnet-apply *
# Narrow non-destructive / session / family operations
sios ALL=(root) NOPASSWD: /usr/local/libexec/sios-priv-helper init-sios-password, /usr/local/libexec/sios-priv-helper apt-update, /usr/local/libexec/sios-priv-helper app-install *, /usr/local/libexec/sios-priv-helper nmcli-status, /usr/local/libexec/sios-priv-helper backlight-set *, /usr/local/libexec/sios-priv-helper timedatectl-set *, /usr/local/libexec/sios-priv-helper useradd-family *, /usr/local/libexec/sios-priv-helper family-prep-home *, /usr/local/libexec/sios-priv-helper family-chmod-home *, /usr/local/libexec/sios-priv-helper family-seat-start *, /usr/local/libexec/sios-priv-helper family-seat-call *, /usr/local/libexec/sios-priv-helper family-seat-signal *, /usr/local/libexec/sios-priv-helper guest-start, /usr/local/libexec/sios-priv-helper guest-end, /usr/local/libexec/sios-priv-helper guest-check-leftovers
SUDOERS_EOF
chmod 440 /etc/sudoers.d/sios-helper

# Unprivileged live session on tty1 (never auto-root login)
mkdir -p /etc/systemd/system/getty@tty1.service.d
cat > /etc/systemd/system/getty@tty1.service.d/autologin.conf <<'EOF'
[Service]
Type=simple
ExecStart=
ExecStart=-/sbin/agetty --autologin sios --noclear %I $TERM
EOF

# Strip apt caches and docs to keep ISO well under 2 GB
apt-get clean
rm -rf /var/lib/apt/lists/* /usr/share/doc/* /usr/share/man/* /usr/share/info/* /tmp/*
# PipeWire WebRTC acoustic echo cancellation & noise suppression for SiOS (Upgrade 115 / ADR 0189)
mkdir -p /etc/pipewire/pipewire.conf.d
cat > /etc/pipewire/pipewire.conf.d/60-sios-echo-cancel.conf <<'PWAEC_EOF'
# SiOS real-mic acoustic echo cancellation & noise suppression (ADR 0189)
context.modules = [
  { name = libpipewire-module-echo-cancel
    args = {
      library.name = aec/libspa-aec-webrtc
      node.latency = 480/16000
      aec.args = {
        webrtc.gain_control = true
        webrtc.extended_filter = true
        webrtc.noise_suppression = true
        webrtc.high_pass_filter = true
        webrtc.voice_detection = true
      }
      capture.props = {
        node.name = "sios-aec-capture"
        node.description = "SiOS Echo-Cancel Mic Input"
        node.passive = true
      }
      source.props = {
        node.name = "sios-aec-source"
        node.description = "SiOS Echo-Cancelled Microphone"
        media.class = Audio/Source
        audio.rate = 16000
        audio.channels = 1
      }
      sink.props = {
        node.name = "sios-aec-sink"
        node.description = "SiOS Echo-Cancel Speaker Reference"
        media.class = Audio/Sink
      }
      playback.props = {
        node.name = "sios-aec-playback"
        node.description = "SiOS Echo-Cancel Output"
        node.passive = true
      }
    }
  }
]
PWAEC_EOF
chmod 0644 /etc/pipewire/pipewire.conf.d/60-sios-echo-cancel.conf

CHROOT_EOF
# The build-only proxy setting must never ship in the ISO.
rm -f "$ROOTFS/etc/apt/apt.conf.d/01sios-build-cache"

# Ensure /boot/vmlinuz and /boot/initrd.img symlinks exist
KVER="$(basename "$(ls "$ROOTFS"/boot/vmlinuz-* | sort -V | tail -n1)" | sed 's/^vmlinuz-//')"
ln -sf "vmlinuz-$KVER" "$ROOTFS/boot/vmlinuz"
ln -sf "initrd.img-$KVER" "$ROOTFS/boot/initrd.img"

echo "==> [3/6] Installing SiOS package and Ollama CPU/Vulkan runtime..."
mkdir -p "$ROOTFS/opt/sios" "$ROOTFS/opt/sios/voice/piper" "$ROOTFS/usr/local/bin" "$ROOTFS/usr/local/lib/ollama" "$ROOTFS/var/lib/ollama/models"
cp -a "$REPO_ROOT/src" "$REPO_ROOT/pyproject.toml" "$ROOTFS/opt/sios/"
find "$ROOTFS/opt/sios" -name "__pycache__" -type d -exec rm -rf {} +
chroot "$ROOTFS" python3 -m compileall -q /opt/sios/src || true

cat > "$ROOTFS/usr/local/bin/sios" <<'EOF'
#!/usr/bin/env bash
export PYTHONPATH="/opt/sios/src${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m sios "$@"
EOF
chmod +x "$ROOTFS/usr/local/bin/sios"
cp -a "$REPO_ROOT/scripts/sios-session" "$ROOTFS/usr/local/bin/sios-session"
chmod +x "$ROOTFS/usr/local/bin/sios-session"

# Default labwc keybind: Super+Space raises SiOS and opens the omnipresent command overlay
mkdir -p "$ROOTFS/etc/xdg/labwc"
cat > "$ROOTFS/etc/xdg/labwc/rc.xml" <<'EOF'
<?xml version="1.0"?>
<labwc_config>
  <windowRules>
    <windowRule identifier="org.sios.BreathShell" title="Ask SiOS" serverDecoration="no">
      <action name="ToggleAlwaysOnTop" />
    </windowRule>
  </windowRules>
  <keyboard>
    <default />
    <keybind key="W-space">
      <action name="Execute" command="sios ui --summon" />
      <action name="ForEach">
        <query identifier="org.sios.BreathShell" title="Ask SiOS" />
        <then>
          <action name="Focus" />
          <action name="Raise" />
        </then>
      </action>
    </keybind>
    <keybind key="W-S-space">
      <action name="Execute" command="sios ui --summon --voice" />
      <action name="ForEach">
        <query identifier="org.sios.BreathShell" title="Ask SiOS" />
        <then>
          <action name="Focus" />
          <action name="Raise" />
        </then>
      </action>
    </keybind>
  </keyboard>
</labwc_config>
EOF

# Bundle clean-licensed Piper fallback voices (CC0 + Public Domain) for instant offline voice on first boot
PIPER_SRC="${SIOS_PIPER_SRC:-/workspace/sios-voice/models/piper}"
for vf in en_US-joe-medium.onnx en_US-joe-medium.onnx.json en_US-kristin-medium.onnx en_US-kristin-medium.onnx.json; do
  if [ -f "$PIPER_SRC/$vf" ]; then
    cp -a "$PIPER_SRC/$vf" "$ROOTFS/opt/sios/voice/piper/$vf"
  fi
done

# Auto-start Breath evolved graphical session on tty1 for unprivileged sios user (never /root)
mkdir -p "$ROOTFS/home/sios/.sios"
cat > "$ROOTFS/home/sios/.bash_profile" <<'EOF'
# First-boot admin password setup so sios is not left permanently locked
if [ ! -f "$HOME/.sios/admin_password_set" ] && [ -t 0 ] && [ -x /usr/local/libexec/sios-priv-helper ]; then
  echo "Welcome to SiOS! Please choose an account password for 'sios':"
  read -r -s -p "New password: " _sios_pw1; echo
  read -r -s -p "Confirm password: " _sios_pw2; echo
  if [ -n "$_sios_pw1" ] && [ "$_sios_pw1" = "$_sios_pw2" ]; then
    if printf '%s\n' "$_sios_pw1" | sudo -n /usr/local/libexec/sios-priv-helper init-sios-password; then
      mkdir -p "$HOME/.sios"
      touch "$HOME/.sios/admin_password_set"
      echo "Password set for user 'sios'."
    fi
  fi
  unset _sios_pw1 _sios_pw2
fi
if [ "$(tty 2>/dev/null || true)" = "/dev/tty1" ] && [ -z "${SIOS_NO_UI:-}" ]; then
  exec /usr/local/bin/sios-session
fi
EOF
cp -a "$ROOTFS/home/sios/.bash_profile" "$ROOTFS/home/sios/.profile"
# Create standard user folders for Manual Mode under /home/sios
mkdir -p "$ROOTFS/home/sios/Documents" "$ROOTFS/home/sios/Pictures" "$ROOTFS/home/sios/Music" "$ROOTFS/home/sios/Downloads" "$ROOTFS/home/sios/Videos" "$ROOTFS/home/sios/Games"
chroot "$ROOTFS" bash -c 'chown -R sios /home/sios && chgrp -R sios /home/sios'

# Copy Ollama binary + CPU/Vulkan libraries (skip 2.5 GB CUDA dirs!)
cp -a /usr/local/bin/ollama "$ROOTFS/usr/local/bin/ollama"
for item in /usr/local/lib/ollama/*; do
  base="$(basename "$item")"
  case "$base" in
    cuda_*) continue ;;
    *) cp -a "$item" "$ROOTFS/usr/local/lib/ollama/" ;;
  esac
done

# Pre-import qwen2.5:0.5b into the rootfs Ollama store using host ollama (only 1 copy stored!)
echo "==> [4/6] Pre-importing tiny offline fallback model (qwen2.5:0.5b)..."
TMP_OLLAMA_PORT=11499
OLLAMA_HOST="127.0.0.1:$TMP_OLLAMA_PORT" OLLAMA_MODELS="$ROOTFS/var/lib/ollama/models" /usr/local/bin/ollama serve >/tmp/sios-iso-ollama.log 2>&1 &
OLLAMA_PID=$!
sleep 2
cat > "$WORK_DIR/Modelfile.0.5b" <<EOF
FROM $MODEL_GGUF
SYSTEM """You are SiOS, a calm, simple assistant that runs the computer for the user."""
PARAMETER stop "<|im_start|>"
PARAMETER stop "<|im_end|>"
PARAMETER temperature 0.2
EOF
OLLAMA_HOST="127.0.0.1:$TMP_OLLAMA_PORT" /usr/local/bin/ollama create qwen2.5:0.5b -f "$WORK_DIR/Modelfile.0.5b"
# The system model store stays owned by root. Weak PCs request the system service through a path unit.
kill "$OLLAMA_PID" 2>/dev/null || true
wait "$OLLAMA_PID" 2>/dev/null || true

# Systemd service for Ollama in SiOS
cat > "$ROOTFS/etc/systemd/system/ollama.service" <<'EOF'
[Unit]
Description=Ollama Local AI Service (SiOS)
After=local-fs.target

[Service]
Type=simple
Environment="HOME=/var/lib/ollama"
Environment="OLLAMA_HOST=127.0.0.1:11434"
Environment="OLLAMA_MODELS=/var/lib/ollama/models"
ExecStart=/usr/local/bin/ollama serve
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
# Weak-tier memory diet (ADR 0178): auto-start Ollama at boot only when RAM >= 3 GiB.
# On <=2 GiB weak PCs, ollama.service remains available on-demand (saves ~45 MiB idle PSS).
cat > "$ROOTFS/etc/systemd/system/sios-ollama-autostart.service" <<'EOF'
[Unit]
Description=Auto-start Ollama Local AI on Mid/Strong Hardware (>=3 GiB RAM)
After=local-fs.target
ConditionMemory=>=3072M

[Service]
Type=oneshot
ExecStart=/usr/bin/systemctl start --no-block ollama.service

[Install]
WantedBy=multi-user.target
EOF
ln -sf /etc/systemd/system/sios-ollama-autostart.service "$ROOTFS/etc/systemd/system/multi-user.target.wants/sios-ollama-autostart.service"

# On-demand start for weak PCs: creating one trigger file starts only the fixed system service.
# The desktop user does not get write access to the model store or a privileged helper.
mkdir -p "$ROOTFS/etc/tmpfiles.d" "$ROOTFS/etc/systemd/system/multi-user.target.wants"
cat > "$ROOTFS/etc/tmpfiles.d/sios-ollama.conf" <<'EOF'
d /run/sios-ollama 0700 sios sios -
EOF
cat > "$ROOTFS/etc/systemd/system/sios-ollama-ondemand.service" <<'EOF'
[Unit]
Description=Start Ollama Local AI on demand

[Service]
Type=oneshot
ExecStart=/usr/bin/rm -f -- /run/sios-ollama/start
ExecStart=/usr/bin/systemctl start --no-block ollama.service
EOF
cat > "$ROOTFS/etc/systemd/system/sios-ollama-ondemand.path" <<'EOF'
[Unit]
Description=Watch for on-demand Ollama start requests
After=systemd-tmpfiles-setup.service

[Path]
PathExists=/run/sios-ollama/start
Unit=sios-ollama-ondemand.service

[Install]
WantedBy=multi-user.target
EOF
ln -sf /etc/systemd/system/sios-ollama-ondemand.path "$ROOTFS/etc/systemd/system/multi-user.target.wants/sios-ollama-ondemand.path"

# Persistent per-user service for encrypted nearby transfer & one-time share links (ADR 0195)
# Inbox autostarts ONLY if the user enabled receiving in SIOS_HOME/send_inbox.json.
mkdir -p "$ROOTFS/usr/lib/systemd/user/default.target.wants"
cat > "$ROOTFS/usr/lib/systemd/user/sios-nearby.service" <<'EOF'
[Unit]
Description=SiOS Nearby Encrypted Transfer and Share-Link Service
After=default.target

[Service]
Type=simple
Environment=PYTHONPATH=/opt/sios/src
ExecStart=/usr/bin/python3 -m sios.core.nearby_service
Restart=on-failure
RestartSec=3
NoNewPrivileges=yes
PrivateTmp=yes

[Install]
WantedBy=default.target
EOF
ln -sf /usr/lib/systemd/user/sios-nearby.service "$ROOTFS/usr/lib/systemd/user/default.target.wants/sios-nearby.service"

# Also set OLLAMA_MODELS globally in /etc/environment
echo "OLLAMA_MODELS=/var/lib/ollama/models" >> "$ROOTFS/etc/environment"
echo "OLLAMA_HOST=127.0.0.1:11434" >> "$ROOTFS/etc/environment"

# Create SiOS live welcome banner
cat > "$ROOTFS/etc/motd" <<'EOF'

  Welcome to SiOS — talk to your computer.
  - Talk to SiOS:      sios chat
  - Install to disk:   sios install --interactive
  - Fetch full model:  sios model fetch

EOF

cleanup_mounts

echo "==> [5/6] Building SquashFS image (zstd)..."
cp "$ROOTFS/boot/vmlinuz-$KVER" "$ISO_DIR/live/vmlinuz"
cp "$ROOTFS/boot/initrd.img-$KVER" "$ISO_DIR/live/initrd.img"
mksquashfs "$ROOTFS" "$ISO_DIR/live/filesystem.squashfs"   -comp zstd -Xcompression-level 12 -b 1M -no-recovery -noappend

echo "==> [6/6] Building hybrid BIOS + UEFI + Secure Boot ISO..."
cat > "$ISO_DIR/boot/grub/grub.cfg" <<'EOF'
set timeout=3
set default=0
serial --unit=0 --speed=115200
terminal_input console serial
terminal_output console serial

menuentry "SiOS Live & Installer" {
  linux /live/vmlinuz boot=live quiet console=tty0 console=ttyS0,115200n8
  initrd /live/initrd.img
}

submenu "Recovery & Safe Graphics" --id sios-live-recovery --hotkey=s {
  menuentry "SiOS (safe graphics)" --id sios-safe-graphics --hotkey=s {
    linux /live/vmlinuz boot=live nomodeset sios.safe_graphics=1 console=tty0 console=ttyS0,115200n8
    initrd /live/initrd.img
  }
}
EOF

# Stub grub.cfg for Debian signed gcdx64.efi.signed (looks in /EFI/debian/grub.cfg)
cat > "$ISO_DIR/EFI/debian/grub.cfg" <<'EOF'
insmod iso9660
insmod search_label
search --no-floppy --label --set=root SIOS_LIVE
set prefix=($root)/boot/grub
configfile /boot/grub/grub.cfg
EOF

# UEFI Secure Boot files on ISO root + inside efi.img (FAT image for El Torito)
cp /usr/lib/shim/shimx64.efi.signed "$ISO_DIR/EFI/BOOT/BOOTX64.EFI"
cp /usr/lib/grub/x86_64-efi-signed/gcdx64.efi.signed "$ISO_DIR/EFI/BOOT/grubx64.efi"
cp /usr/lib/shim/mmx64.efi.signed "$ISO_DIR/EFI/BOOT/mmx64.efi"

EFI_IMG="$ISO_DIR/boot/grub/efi.img"
dd if=/dev/zero of="$EFI_IMG" bs=1M count=12 status=none
mkfs.vfat -F 16 -n SIOS_EFI "$EFI_IMG" >/dev/null
mmd -i "$EFI_IMG" ::/EFI ::/EFI/BOOT ::/EFI/debian
mcopy -i "$EFI_IMG" "$ISO_DIR/EFI/BOOT/BOOTX64.EFI" ::/EFI/BOOT/BOOTX64.EFI
mcopy -i "$EFI_IMG" "$ISO_DIR/EFI/BOOT/grubx64.efi" ::/EFI/BOOT/grubx64.efi
mcopy -i "$EFI_IMG" "$ISO_DIR/EFI/BOOT/mmx64.efi" ::/EFI/BOOT/mmx64.efi
mcopy -i "$EFI_IMG" "$ISO_DIR/EFI/debian/grub.cfg" ::/EFI/debian/grub.cfg

# BIOS El Torito + isohybrid boot image (i386-pc) + modules
# Note: -O i386-pc-eltorito already includes cdboot.img; do NOT prepend cdboot.img again.
cp -a /usr/lib/grub/i386-pc "$ISO_DIR/boot/grub/i386-pc"
cat > "$WORK_DIR/bios-early.cfg" <<'EOF'
search --no-floppy --label --set=root SIOS_LIVE
set prefix=($root)/boot/grub
configfile /boot/grub/grub.cfg
EOF
grub-mkimage \
  -O i386-pc-eltorito \
  -c "$WORK_DIR/bios-early.cfg" \
  -p /boot/grub \
  -o "$ISO_DIR/boot/grub/bios.img" \
  biosdisk iso9660 part_gpt part_msdos normal search search_label linux configfile echo serial terminal ls minicmd

xorriso -as mkisofs   -iso-level 3   -full-iso9660-filenames   -volid "SIOS_LIVE"   -output "$ISO_PATH"   -eltorito-boot boot/grub/bios.img     -no-emul-boot -boot-load-size 4 -boot-info-table     --grub2-boot-info     --grub2-mbr /usr/lib/grub/i386-pc/boot_hybrid.img   -eltorito-alt-boot     -e boot/grub/efi.img     -no-emul-boot     -isohybrid-gpt-basdat   "$ISO_DIR"

ISO_BYTES="$(stat -c%s "$ISO_PATH")"
sha256sum "$ISO_PATH" > "$ISO_PATH.sha256"
echo "==> Built ISO: $ISO_PATH ($ISO_BYTES bytes / $((ISO_BYTES / 1024 / 1024)) MiB)"
if [ "$ISO_BYTES" -ge "$MAX_ISO_BYTES" ]; then
  echo "ERROR: ISO exceeds 2 GB GitHub release asset limit!" >&2
  exit 1
fi
echo "==> ISO size check PASSED (< 2 GB)."