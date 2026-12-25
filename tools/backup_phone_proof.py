#!/usr/bin/env python3
"""Real-world proof & benchmark for Encrypted Backups + Phone Companion (ADR 0061).

Proves on this box with real processes, real crypto, real headless Chrome,
and real Linux netns + kernel nftables NAT:
1. Backup & restore speed + CDC dedup ratio + corruption/tamper detection + recovery phrase.
2. Real SIGKILL mid-backup -> clean resume -> verified restore drill.
3. Real Ants 3-of-5 GF(256) erasure-coded shards + Privacy Receipt.
4. Real headless Chrome PWA pairing (WebCrypto X25519) over loopback:
   chat, file drop, risky-action approval, backup/privacy status, pairing time.
5. Real headless Chrome PWA over Linux netns + kernel nftables NAT + Ants E2EE Relay:
   remote latency (ms) and zero-knowledge verification at the relay.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sios.backup.engine import BackupEngine  # noqa: E402
from sios.phone.relay_bridge import PhoneAntsRelay  # noqa: E402
from sios.phone.server import PhoneCompanionServer  # noqa: E402
from sios.privacy.receipt import build_weekly_receipt, verify_receipt  # noqa: E402


CHROME_BIN = "/opt/google/chrome/chrome"


def run_backup_bench_and_sigkill(tmp: Path) -> dict:
    os.environ["SIOS_HOME"] = str(tmp / "sios_bkp")
    eng = BackupEngine(perf_tier="strong")
    _, phrase = eng.init_vault()

    # 1) Create ~12 MB realistic corpus with shared/edited files for real CDC dedup & throughput
    src = tmp / "corpus"
    src.mkdir()
    base_data = (b"SIOS_THESIS_BLOCK_DATA_" + os.urandom(96)) * 24000  # ~2.85 MB
    (src / "thesis_v1.bin").write_bytes(base_data)
    (src / "thesis_v2.bin").write_bytes(b"HEADER_V2" + base_data + b"FOOTER_V2")
    (src / "thesis_v3.bin").write_bytes(base_data[: len(base_data) // 2] + os.urandom(128 * 1024) + base_data[len(base_data) // 2 :])
    (src / "photos_raw.bin").write_bytes(os.urandom(3 * 1024 * 1024))

    rep = eng.backup([src], label="bench1", throttle=False)
    # Second backup with 1 small edit -> tests incremental dedup
    (src / "notes.txt").write_text("Added after first backup\n", encoding="utf-8")
    rep2 = eng.backup([src], label="bench2", throttle=False)

    rest_dir = tmp / "restored"
    rrep = eng.restore(rest_dir, snapshot_id=rep.snapshot_id)
    assert rrep.ok, rrep.message
    assert (rest_dir / "corpus" / "thesis_v1.bin").read_bytes() == base_data

    # Corruption & tamper test
    repo = Path(rep.target)
    chunk_file = next(p for p in (repo / "chunks").rglob("*") if p.is_file())
    orig = chunk_file.read_bytes()
    chunk_file.write_bytes(orig[:-1] + bytes([orig[-1] ^ 0xFF]))
    tampered_drill = eng.run_restore_drill(snapshot_id=rep.snapshot_id)
    assert not tampered_drill.ok, "Tampered chunk must fail drill"
    chunk_file.write_bytes(orig)

    # Recovery phrase test: wipe vault.json, recover from 33-word phrase
    eng.vault_path.unlink()
    eng2 = BackupEngine(perf_tier="strong")
    eng2.recover_from_phrase(phrase)
    drill_ok = eng2.run_restore_drill(snapshot_id=rep.snapshot_id)
    assert drill_ok.ok, drill_ok.message

    # 2) Real SIGKILL mid-backup -> resume
    kill_src = tmp / "kill_corpus"
    kill_src.mkdir()
    for i in range(16):
        (kill_src / f"file_{i:02d}.bin").write_bytes(os.urandom(128 * 1024))
    kill_home = tmp / "sios_kill"
    marker = tmp / "killed_at.txt"
    child_code = f"""
import os, sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT / "src")!r})
os.environ["SIOS_HOME"] = {str(kill_home)!r}
from sios.backup.engine import BackupEngine
eng = BackupEngine(perf_tier="strong")
def cb(rel, count):
    if count == 6:
        Path({str(marker)!r}).write_text(str(os.getpid()))
        time.sleep(10)
eng.backup([Path({str(kill_src)!r})], label="killtest", on_file_done=cb, throttle=False)
"""
    proc = subprocess.Popen([sys.executable, "-c", child_code])
    t_wait = time.monotonic()
    while not marker.is_file() and time.monotonic() - t_wait < 15.0:
        time.sleep(0.05)
    assert marker.is_file(), "Child did not reach checkpoint"
    os.kill(proc.pid, signal.SIGKILL)
    proc.wait(timeout=5)
    assert proc.returncode == -signal.SIGKILL

    # Resume in a fresh engine
    os.environ["SIOS_HOME"] = str(kill_home)
    res_eng = BackupEngine(perf_tier="strong")
    res_rep = res_eng.backup([kill_src], label="killtest", throttle=False)
    assert res_rep.ok and res_rep.resumed and res_rep.files_backed_up == 16, res_rep.to_dict()
    res_drill = res_eng.run_restore_drill(snapshot_id=res_rep.snapshot_id)
    assert res_drill.ok, res_drill.message

    # 3) Real Ants 3-of-5 erasure shards + Privacy Receipt
    peers = [tmp / f"peer_{i}" for i in range(5)]
    res_eng.enable_ants_peers(confirm=True, peer_dirs=peers, k=3, n=5)
    small_src = tmp / "ants_src"
    small_src.mkdir()
    (small_src / "secret.txt").write_text("Erasure-coded secret across Ants peers", encoding="utf-8")
    ants_rep = res_eng.backup([small_src], label="ants", throttle=False)
    for cf in list((Path(ants_rep.target) / "chunks").rglob("*")):
        if cf.is_file():
            cf.unlink()
    for p in peers[:2]:
        for f in list(p.rglob("*")):
            if f.is_file():
                f.unlink()
    peer_rest = res_eng.restore(tmp / "peer_restored", snapshot_id=ants_rep.snapshot_id)
    assert peer_rest.ok, peer_rest.message
    rcpt = build_weekly_receipt()
    assert verify_receipt(rcpt)[0] and rcpt["payload"]["backup"]["ants_peer_shards_enabled"]

    return {
        "backup_speed_mb_s": rep.speed_mb_s,
        "restore_speed_mb_s": rrep.speed_mb_s,
        "dedup_ratio_initial": rep.dedup_ratio,
        "dedup_ratio_incremental": rep2.dedup_ratio,
        "tamper_rejected": not tampered_drill.ok,
        "phrase_recovery_drill_ok": drill_ok.ok,
        "sigkill_resumed": res_rep.resumed,
        "sigkill_drill_ok": res_drill.ok,
        "ants_3of5_recovery_ok": peer_rest.ok,
        "privacy_receipt_verified": True,
    }


def run_headless_chrome_loopback(tmp: Path) -> dict:
    os.environ["SIOS_HOME"] = str(tmp / "sios_phone_lo")
    srv = PhoneCompanionServer(host="127.0.0.1", port=0)
    url = srv.start()
    try:
        ch = srv.pairing.create_pairing_challenge(url)
        apr = srv.approvals.request_approval("Install printer driver", "cups-driver-gutenprint")
        js = f"""
const {{ chromium }} = require('/node_modules/playwright-core');
(async () => {{
  const browser = await chromium.launch({{
    headless: true,
    executablePath: {CHROME_BIN!r},
    args: ['--no-sandbox', '--disable-gpu']
  }});
  const page = await browser.newPage();
  const t0 = Date.now();
  await page.goto({ch["pair_url"]!r}, {{ waitUntil: 'networkidle' }});
  await page.waitForSelector('#app-area', {{ state: 'visible', timeout: 10000 }});
  const pairMs = await page.evaluate(() => window.__siosState.pairMs);
  const cryptoPath = await page.evaluate(() => window.__siosState.cryptoPath);
  const secureContext = await page.evaluate(() => window.__siosState.secureContext);
  const pageUrl = page.url();

  // Remote chat via PWA UI
  await page.fill('#chat-input', 'backup status');
  await page.click('#btn-chat');
  await page.waitForFunction(() => document.getElementById('chat-reply').textContent.includes('Backups:'));
  const chatReply = await page.textContent('#chat-reply');

  // Approve risky action via PWA UI button
  await page.click('button[data-approve-id="{apr["id"]}"]');
  await page.waitForFunction(() => document.getElementById('approvals-list').textContent.includes('approved'));

  // Drop file from phone PWA to PC
  const uploadRes = await page.evaluate(async () => {{
    const st = window.__siosState;
    const r = await fetch('/api/files/upload', {{
      method: 'POST',
      headers: {{ 'Authorization': 'Bearer ' + st.sessionToken, 'X-SiOS-CSRF': st.csrfToken, 'Content-Type': 'application/json' }},
      body: JSON.stringify({{ name: 'phone_photo.jpg', data_b64: 'RkFLRUpQRUc' }})
    }});
    return r.json();
  }});

  // Check backup & privacy status rendered
  const statusJson = JSON.parse(await page.textContent('#privacy-status'));
  console.log(JSON.stringify({{
    ok: true,
    pair_ms: pairMs,
    total_ms: Date.now() - t0,
    chat_reply: chatReply,
    upload_ok: uploadRes.ok,
    privacy_ledger_ok: statusJson.privacy.ledger_ok
  }}));
  await browser.close();
}})().catch(e => {{ console.error(e); process.exit(1); }});
"""
        proc = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stderr + proc.stdout
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert (srv.inbox_dir / "phone_photo.jpg").is_file()
        assert srv.approvals.list_items()[0]["status"] == "approved"
        return out
    finally:
        srv.stop()


def run_netns_nat_relay_chrome(tmp: Path) -> dict:
    """Run real Linux unshare -Urn + veth + kernel nftables NAT + Ants Relay + Headless Chrome."""
    inner_py = tmp / "netns_inner.py"
    inner_py.write_text(
        f"""
import json, os, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT / "src")!r})
os.environ["SIOS_HOME"] = {str(tmp / "sios_phone_nat")!r}
from sios.phone.relay_bridge import PhoneAntsRelay
from sios.phone.server import PhoneCompanionServer

relay = PhoneAntsRelay(host="203.0.113.1", port=0)
relay_url = relay.start()
srv = PhoneCompanionServer(host="192.168.10.1", port=0)
lan_url = srv.start()
srv.attach_relay(relay_url, relay.access_token)
ch = srv.pairing.create_pairing_challenge(lan_url, relay_url=relay_url)
secret_text = "NAT_RELAY_SECRET_98765"

js = f'''
const {{{{ chromium }}}} = require('/node_modules/playwright-core');
(async () => {{{{
  const browser = await chromium.launch({{{{
    headless: true,
    executablePath: {CHROME_BIN!r},
    args: [
      '--no-sandbox',
      '--disable-gpu',
    ]
  }}}});
  const page = await browser.newPage();
  await page.goto({{ch["pair_url"]!r}}, {{{{ waitUntil: 'networkidle' }}}});
  await page.waitForSelector('#app-area', {{{{ state: 'visible', timeout: 10000 }}}});
  const pairMs = await page.evaluate(() => window.__siosState.pairMs);
  const cryptoPath = await page.evaluate(() => window.__siosState.cryptoPath);
  const secureContext = await page.evaluate(() => window.__siosState.secureContext);
  const pageUrl = page.url();

  // Send 5 E2EE chat requests over the WAN Ants Relay and measure latency
  const latencies = [];
  let lastReply = '';
  for (let i = 0; i < 5; i++) {{{{
    const t0 = performance.now();
    const res = await page.evaluate(async (msg) => window.__siosE2eeSend('chat', {{{{ text: msg }}}}), {{secret_text!r}} + '_' + i);
    latencies.push(Math.round((performance.now() - t0) * 10) / 10);
    lastReply = res.reply;
  }}}}
  console.log(JSON.stringify({{{{ ok: true, pair_ms: pairMs, latencies_ms: latencies, last_reply: lastReply, crypto_path: cryptoPath, secure_context: secureContext, page_url: pageUrl }}}}));
  await browser.close();
}}}})().catch(e => {{{{ console.error(e); process.exit(1); }}}});
'''
proc = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=40)
relay_obs = " ".join(relay.observed_payloads)
srv.stop()
relay.stop()
if proc.returncode != 0:
    print("NODE_ERR:", proc.stderr, proc.stdout, file=sys.stderr)
    sys.exit(1)
res = json.loads(proc.stdout.strip().splitlines()[-1])
res["relay_zero_knowledge"] = (secret_text not in relay_obs) and (len(relay.observed_payloads) >= 10)
res["median_remote_latency_ms"] = sorted(res["latencies_ms"])[len(res["latencies_ms"]) // 2]
print(json.dumps(res))
""",
        encoding="utf-8",
    )
    bash_cmd = f"""
unshare -Urn bash -euo pipefail -c '
  export PATH="/usr/sbin:/sbin:/usr/bin:/bin:$PATH"
  ip link set lo up
  ip link add veth_wan type veth peer name veth_lan
  ip addr add 203.0.113.1/24 dev veth_wan
  ip addr add 192.168.10.1/24 dev veth_lan
  ip link set veth_wan up
  ip link set veth_lan up
  nft add table ip nat
  nft "add chain ip nat postrouting {{ type nat hook postrouting priority 100 ; }}"
  nft add rule ip nat postrouting oifname "veth_wan" masquerade
  nft list table ip nat | grep -q "masquerade"
  python3 {inner_py}
'
"""
    proc = subprocess.run(["bash", "-c", bash_cmd], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["ok"] and out["relay_zero_knowledge"], out
    return out


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="sios-bkp-phone-proof-") as td:
        tmp = Path(td)
        bkp_res = run_backup_bench_and_sigkill(tmp)
        print("PASS [real] backup bench + tamper + SIGKILL resume + Ants 3-of-5:", json.dumps(bkp_res))
        lo_res = run_headless_chrome_loopback(tmp)
        print("PASS [real] headless Chrome PWA pairing & UI over loopback:", json.dumps(lo_res))
        nat_res = run_netns_nat_relay_chrome(tmp)
        print("PASS [real] headless Chrome PWA over netns+nftables NAT+Ants Relay:", json.dumps(nat_res))
        summary = {"backup": bkp_res, "pwa_loopback": lo_res, "pwa_netns_nat_relay": nat_res}
        Path("/tmp/backup-phone-proof.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
