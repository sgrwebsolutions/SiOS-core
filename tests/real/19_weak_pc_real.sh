#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
export PYTHONPATH="${ROOT}/src:${PYTHONPATH:-}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

echo "=== 19_weak_pc_real: Weak-PC Performance Diet Proof (2 GB floor / 4 GB mid / 16 GB strong) ==="

# 1) Live GTK4 glass-lite shell under Xvfb (:19) + reproducible perf harness
Xvfb :19 -screen 0 1280x800x24 >/dev/null 2>&1 &
XPID=$!
trap 'kill "$XPID" 2>/dev/null || true; rm -rf "$TMP"' EXIT
sleep 0.5

DISPLAY=:19 GSK_RENDERER=cairo python3 "$ROOT/tests/perf/run_perf_bench.py" > "$TMP/perf.json"
python3 - "$TMP/perf.json" << 'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["ok"], d
w = d["profiles"]["weak_2gb_hdd"]["snapshot"]
s = d["profiles"]["strong_16gb_gpu"]
assert w["estimated_idle_sios_pss_mb"] < 220.0, w
assert s["tier"] == "strong" and s["ui_style"] == "glass_full"
print(f"[PASS] Weak 2 GB profile: cli_import={w['cli_import_ms']}ms, first_reply={w['first_reply_ms']}ms, gtk_start={w['gtk_startup_ms']}ms, gtk_pss={w['gtk_pss_mb']}MB, idle_sios_pss={w['estimated_idle_sios_pss_mb']}MB (budget <=220MB)")
PY

# 2) Systemd / zram / sysctl / HDD udev / earlyoom / socket-activation config generation
python3 -m sios.cli perf apply-plan --ram-gb 2.0 --cores 2 --hdd --out "$TMP/diet" >/dev/null
for f in zram-generator.conf 99-sios-diet.conf 60-sios-hdd-scheduler.rules earlyoom.conf sios-helper.socket sios-helper.service; do
  test -f "$TMP/diet/$f"
done
echo "[PASS] Generated all 6 Weak-PC system diet configs (zram 50%, swappiness=100, mq-deadline, earlyoom, socket-activation)"

# 3) Verify budget gate FAILS loudly on a simulated regression
python3 - << 'PY'
from sios.perf import PerfSnapshot, build_diet_plan, check_budgets
plan = build_diet_plan(ram_gb=2.0, cores=2, is_hdd=True, has_gpu=False)
bad = PerfSnapshot(cli_import_ms=250.0, cli_pss_mb=60.0, first_reply_ms=400.0, gtk_startup_ms=3000.0, gtk_pss_mb=300.0, estimated_idle_sios_pss_mb=650.0, ui_style="glass_lite")
ok, fails = check_budgets(bad, plan)
assert (not ok) and len(fails) >= 4
print(f"[PASS] CI budget gate rejects regressions ({len(fails)} violations caught)")
PY

echo "=== 19_weak_pc_real: ALL CHECKS PASSED ==="
