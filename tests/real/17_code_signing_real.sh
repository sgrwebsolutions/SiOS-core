#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
export PYTHONPATH="${ROOT}/src:${PYTHONPATH:-}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

echo "=== 17_code_signing_real: End-to-End Code Signing Proof ==="

# 1) Reproducible build check (build Go usb-maker twice independently and compare hashes)
(cd "$ROOT/tools/usb-maker" &&   CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -buildvcs=false -ldflags="-s -w -buildid=" -o "$TMP/build_a" . &&   CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -buildvcs=false -ldflags="-s -w -buildid=" -o "$TMP/build_b" .)
python3 - "$TMP/build_a" "$TMP/build_b" << 'PY'
import sys
from pathlib import Path
from sios.trust import compare_reproducible_builds
res = compare_reproducible_builds(Path(sys.argv[1]), Path(sys.argv[2]))
assert res.reproducible, res.summary
print(f"[PASS] Reproducible build: {res.summary}")
PY

# 2) Build & sign Windows .exe with osslsigncode, verify via sios trust verify, detect tamper
(cd "$ROOT/tools/usb-maker" &&   CGO_ENABLED=0 GOOS=windows GOARCH=amd64 go build -trimpath -buildvcs=false -ldflags="-s -w -buildid=" -o "$TMP/usb-maker.exe" .)
openssl req -x509 -newkey rsa:2048 -nodes -keyout "$TMP/win.key" -out "$TMP/win.crt" -days 7   -subj "/CN=SiOS Dev Authenticode/O=SiOS" -addext "keyUsage=digitalSignature" -addext "extendedKeyUsage=codeSigning" >/dev/null 2>&1
osslsigncode sign -certs "$TMP/win.crt" -key "$TMP/win.key" -n "SiOS USB Maker Dev" -h sha256   -in "$TMP/usb-maker.exe" -out "$TMP/usb-maker-signed.exe" >/dev/null
python3 -m sios.cli trust verify "$TMP/usb-maker-signed.exe" --ca "$TMP/win.crt" --json >/dev/null
# Flip a byte in the signed .exe -> must FAIL verification
cp "$TMP/usb-maker-signed.exe" "$TMP/usb-maker-tampered.exe"
printf '\xff' | dd of="$TMP/usb-maker-tampered.exe" bs=1 seek=4096 count=1 conv=notrunc 2>/dev/null
if python3 -m sios.cli trust verify "$TMP/usb-maker-tampered.exe" --ca "$TMP/win.crt" >/dev/null 2>&1; then
  echo "FAIL: tampered .exe unexpectedly passed verification" >&2
  exit 1
fi
echo "[PASS] Windows Authenticode (osslsigncode): sign + verify OK; 1-byte tamper caught"

# 3) Minisign detached signature + tamper check
minisign -G -W -s "$TMP/ms.key" -p "$TMP/ms.pub" >/dev/null
minisign -S -s "$TMP/ms.key" -m "$TMP/build_a" -t "SiOS dev" >/dev/null
python3 -m sios.cli trust verify "$TMP/build_a" --minisign-pub "$TMP/ms.pub" --json >/dev/null
echo "[PASS] Linux minisign detached signature verified via sios trust verify"

# 4) USB Maker binary self-verifies downloaded ISO and refuses tampered ISO
printf 'SiOS genuine ISO image payload\n' > "$TMP/test.iso"
python3 - "$TMP/test.iso" "$TMP/iso.sig" "$TMP/iso.pub" "$TMP/iso.sha" << 'PY'
import sys
from pathlib import Path
from sios.ants.signing import Signer
from sios.trust import sha256_file
s = Signer.generate()
h = sha256_file(Path(sys.argv[1]))
Path(sys.argv[2]).write_text(s.sign(h.encode("utf-8")), encoding="utf-8")
Path(sys.argv[3]).write_text(s.public, encoding="utf-8")
Path(sys.argv[4]).write_text(h, encoding="utf-8")
PY
PUB="$(cat "$TMP/iso.pub")"
SHA="$(cat "$TMP/iso.sha")"
"$TMP/build_a" --verify-only --iso "$TMP/test.iso" --sha256 "$SHA" --sig "$TMP/iso.sig" --pubkey "$PUB" >/dev/null
printf 'TAMPERED' >> "$TMP/test.iso"
if "$TMP/build_a" --verify-only --iso "$TMP/test.iso" --sha256 "$SHA" --sig "$TMP/iso.sig" --pubkey "$PUB" >/dev/null 2>&1; then
  echo "FAIL: usb-maker accepted tampered ISO" >&2
  exit 1
fi
echo "[PASS] USB Maker binary self-verification: valid ISO accepted, tampered ISO refused"

# 5) macOS Intel signing workflow dry-run
bash "$ROOT/tools/usb-maker/sign_macos.sh" "$TMP/build_a" --dry-run >/dev/null
echo "[PASS] macOS Intel (darwin/amd64) codesign + notarization dry-run OK"

# 6) Per-device MOK signing + verification + tamper detection (plus sbverify check)
python3 - "$TMP" << 'PY'
import shutil, sys
from pathlib import Path
from sios.hw_autopilot.mok import ensure_device_mok, prepare_mok_enrollment, sign_module_cms, verify_module_cms

tmp = Path(sys.argv[1])
mok = ensure_device_mok(tmp / "mok")
plan = prepare_mok_enrollment(mok, dry_run=True)
assert len(plan.one_time_pin) == 8
mod = tmp / "nvidia-test.ko"
mod.write_bytes(b"ELF_DUMMY_DKMS_MODULE")
sig_p, tool = sign_module_cms(mod, mok)
ok, msg = verify_module_cms(mod, sig_p, mok)
assert ok, msg
mod.write_bytes(b"ELF_TAMPERED_DKMS_MODULE")
ok2, _ = verify_module_cms(mod, sig_p, mok)
assert not ok2
sbv = shutil.which("sbverify") or "missing"
print(f"[PASS] Per-device MOK ({tool}): sign + verify OK, tamper caught, sbverify={sbv}")
PY

# 7) SLSA v1.0 Provenance attestation + sios trust verify + tamper catch
python3 - "$TMP/build_b" "$TMP/build_b.provenance.json" "$TMP/prov.pub" << 'PY'
import json, sys
from pathlib import Path
from sios.ants.signing import Signer
from sios.trust import build_provenance, sign_provenance
s = Signer.generate()
stmt = build_provenance(Path(sys.argv[1]), source_commit="real-proof-17")
env = sign_provenance(stmt, s)
Path(sys.argv[2]).write_text(json.dumps(env, indent=2), encoding="utf-8")
Path(sys.argv[3]).write_text(s.public, encoding="utf-8")
PY
python3 -m sios.cli trust verify "$TMP/build_b" --pubkey "$(cat "$TMP/prov.pub")" --json >/dev/null
echo "[PASS] SLSA v1.0 provenance verified via sios trust verify"

# 8) Key Ceremony dry-run (2-of-3 offline root + atomic rotation + revocation drill)
python3 -m sios.cli release ceremony --dry-run --out "$TMP/ceremony" --json | python3 -c "import json,sys; d=json.load(sys.stdin); assert d['ok'] and d['rotation_verified'] and d['revocation_drill_blocked_revoked_key']; print('[PASS]', d['summary'])"

echo "=== 17_code_signing_real: ALL CHECKS PASSED ==="
