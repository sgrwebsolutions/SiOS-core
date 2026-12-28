#!/usr/bin/env bash
# Zero-root, reversible user-level installer for trying SiOS as an app on an
# existing Linux PC (ADR 0133). Never requires sudo and never touches system files.
set -euo pipefail

DRY_RUN=0
PREFIX="${PREFIX:-${HOME}/.local}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --prefix)
      shift
      PREFIX="${1:?missing value for --prefix}"
      shift
      ;;
    --prefix=*)
      PREFIX="${1#--prefix=}"
      shift
      ;;
    -h|--help)
      echo "Usage: $0 [--dry-run] [--prefix DIR]"
      echo "Installs SiOS as a reversible user-level Linux app (no sudo, no disk wipe)."
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

BIN_DIR="${PREFIX}/bin"
APP_DIR="${PREFIX}/share/applications"
LAUNCHER="${BIN_DIR}/sios-app"
DESKTOP_FILE="${APP_DIR}/sios.desktop"

if [ "$DRY_RUN" -eq 1 ]; then
  echo "[dry-run] Would install launcher: ${LAUNCHER}"
  echo "[dry-run] Would install desktop entry: ${DESKTOP_FILE}"
  echo "[dry-run] Repo root: ${REPO_ROOT}"
  exit 0
fi

mkdir -p "${BIN_DIR}" "${APP_DIR}"

cat > "${LAUNCHER}" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH="${REPO_ROOT}/src\${PYTHONPATH:+:\${PYTHONPATH}}"
exec python3 -m sios web "\$@"
EOF
chmod 0755 "${LAUNCHER}"

cat > "${DESKTOP_FILE}" <<EOF
[Desktop Entry]
Type=Application
Name=SiOS
Comment=Try SiOS + Undo-for-Everything locally without wiping your disk
Exec=${LAUNCHER}
Terminal=false
Categories=Utility;System;
StartupNotify=true
EOF
chmod 0644 "${DESKTOP_FILE}"

echo "Installed SiOS user app:"
echo "  Launcher : ${LAUNCHER}"
echo "  Desktop  : ${DESKTOP_FILE}"
echo "Run 'sios-app' (or '${LAUNCHER}') to launch, or './scripts/uninstall_linux_app.sh' to remove cleanly."
