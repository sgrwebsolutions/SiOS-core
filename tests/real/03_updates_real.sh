#!/usr/bin/env bash
set -euo pipefail
# Real-world proof 3: Signed Updates over real local HTTP server + real MITM tampering proxy + freeze attack + watchdog rollback.

export PYTHONPATH="${PYTHONPATH:-src}"
python3 - <<'PY'
import http.server, json, shutil, socket, socketserver, subprocess, sys, tempfile, threading, time, urllib.request
from datetime import timedelta
from pathlib import Path

from sios.updates.engine import UpdateEngine, UpdatePreferences
from sios.updates.tlog import SignedTreeHead, TransparencyLog
from sios.updates.tuf import (
    TUFVerifier, UpdateUnit, generate_maintainer_key, load_keypair,
    make_root_metadata, make_snapshot_metadata, make_targets_metadata,
    make_timestamp_metadata, save_keypair, sign_metadata, utc_now,
)

work = Path(tempfile.mkdtemp(prefix="sios-real-updates-"))
repo_dir = work / "repo"
keys_dir = work / "keys"
apply_dir = work / "sios_install"
state_dir = work / "sios_state"
for d in (repo_dir, keys_dir, apply_dir, state_dir):
    d.mkdir(parents=True, exist_ok=True)

# Seed existing installed file so we can prove rollback restores exact prior bytes
(apply_dir / "recipes").mkdir(parents=True, exist_ok=True)
(apply_dir / "recipes" / "disk_helper.txt").write_text("v1.0-known-good\n")

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

http_port = free_port()
mitm_port = free_port()
http_proc = None
mitm_srv = None

try:
    # 1. Generate real 2-of-3 Ed25519 release keys on disk and reload them
    k1, d1 = generate_maintainer_key("maint-1")
    k2, d2 = generate_maintainer_key("maint-2")
    k3, d3 = generate_maintainer_key("maint-3")
    save_keypair(k1, keys_dir / "m1.json", label="maint-1")
    save_keypair(k2, keys_dir / "m2.json", label="maint-2")
    save_keypair(k3, keys_dir / "m3.json", label="maint-3")
    s1, s2 = load_keypair(keys_dir / "m1.json"), load_keypair(keys_dir / "m2.json")

    keys_map = {k1.node_id: d1, k2.node_id: d2, k3.node_id: d3}
    key_ids = list(keys_map.keys())
    roles = {
        "root": {"keyids": key_ids, "threshold": 2},
        "targets": {"keyids": key_ids, "threshold": 2},
        "snapshot": {"keyids": key_ids, "threshold": 2},
        "timestamp": {"keyids": key_ids, "threshold": 2},
    }
    root_signed = sign_metadata(make_root_metadata(version=1, keys=keys_map, roles=roles), [s1, s2])
    (repo_dir / "root.json").write_text(json.dumps(root_signed))

    tlog = TransparencyLog()

    def publish_release(version_num: int, unit: UpdateUnit, *, expired_hours: int | None = None):
        targets = sign_metadata(make_targets_metadata(version=version_num, units=[unit]), [s1, s2])
        snapshot = sign_metadata(make_snapshot_metadata(version=version_num, targets_meta=targets), [s1, s2])
        ts_now = (utc_now() - timedelta(hours=abs(expired_hours))) if expired_hours is not None else utc_now()
        timestamp = sign_metadata(make_timestamp_metadata(version=version_num, snapshot_meta=snapshot, expires_hours=1 if expired_hours else 24, now=ts_now), [s1, s2])
        idx, entry = tlog.append(unit.unit_id, kind=unit.kind, version=unit.version, source="mother")
        sth = tlog.sign_head([s1, s2])
        proof = tlog.prove_inclusion(idx)
        bundle = {
            "root": root_signed, "targets": targets, "snapshot": snapshot, "timestamp": timestamp,
            "unit": {
                "name": unit.name, "kind": unit.kind, "version": unit.version,
                "files": unit.files, "hw_classes": unit.hw_classes, "summary": unit.summary,
                "touches_core": unit.touches_core, "unit_id": unit.unit_id,
            },
            "tlog_entry": entry, "tlog_proof": proof,
            "tlog_sth": {"tree_size": sth.tree_size, "root_hash": sth.root_hash, "timestamp": sth.timestamp, "signatures": sth.signatures},
        }
        (repo_dir / "bundle.json").write_text(json.dumps(bundle))

    # Start real python3 -m http.server subprocess
    http_proc = subprocess.Popen(
        [sys.executable, "-m", "http.server", str(http_port), "--bind", "127.0.0.1", "--directory", str(repo_dir)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(40):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{http_port}/root.json", timeout=1) as r:
                if r.status == 200:
                    break
        except Exception:
            time.sleep(0.05)

    def fetch_bundle(port: int):
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/bundle.json", timeout=3) as r:
            raw = json.loads(r.read().decode())
        u = UpdateUnit(**raw["unit"])
        sth = SignedTreeHead(**raw["tlog_sth"])
        return u, {"timestamp": raw["timestamp"], "snapshot": raw["snapshot"], "targets": raw["targets"]}, raw["tlog_entry"], raw["tlog_proof"], sth

    verifier = TUFVerifier(root_signed)
    engine = UpdateEngine(
        apply_root=apply_dir,
        state_dir=state_dir,
        tuf_verifier=verifier,
        prefs=UpdatePreferences(mode="connected", ask_first=False),
    )

    # 2. Good update pulled over real HTTP -> verified -> sandboxed -> applied
    good_unit = UpdateUnit(
        name="disk-helper-recipe", kind="recipe", version="1.1.0",
        files={"recipes/disk_helper.txt": "v1.1-real-signed-update\n"},
        hw_classes=["mid"], summary="Real HTTP signed update",
    )
    publish_release(1, good_unit)
    t0 = time.time()
    u1, b1, e1, p1, sth1 = fetch_bundle(http_port)
    sandbox_ran = []
    res_good = engine.apply_unit(
        u1, tuf_bundle=b1, tlog_entry=e1, tlog_proof=p1, tlog_sth=sth1,
        sandbox_fn=lambda unit: (sandbox_ran.append(unit.unit_id) or True, 0.05, "sandbox_ok"),
        health_check_fn=lambda root, unit: (True, "healthy"),
    )
    t_good = time.time() - t0
    assert res_good.ok and res_good.status == "applied", f"Good update failed: {res_good}"
    assert (apply_dir / "recipes" / "disk_helper.txt").read_text() == "v1.1-real-signed-update\n"
    assert len(sandbox_ran) == 1
    print("PASS good_update_http", json.dumps({"status": res_good.status, "elapsed_ms": round(t_good * 1000, 1), "unit_id": u1.unit_id[:16]}))

    # 3. Bad update pulled over real HTTP -> verified -> applied -> watchdog fails -> automatic rollback
    bad_unit = UpdateUnit(
        name="disk-helper-recipe", kind="recipe", version="1.2.0-broken",
        files={"recipes/disk_helper.txt": "v1.2-BROKEN-CRASH\n"},
        hw_classes=["mid"], summary="Bad update triggering watchdog rollback",
    )
    publish_release(2, bad_unit)
    u2, b2, e2, p2, sth2 = fetch_bundle(http_port)
    res_bad = engine.apply_unit(
        u2, tuf_bundle=b2, tlog_entry=e2, tlog_proof=p2, tlog_sth=sth2,
        sandbox_fn=lambda unit: (True, 0.05, "sandbox_ok"),
        health_check_fn=lambda root, unit: (False, "watchdog: post-apply health check failed"),
    )
    restored = (apply_dir / "recipes" / "disk_helper.txt").read_text()
    assert (not res_bad.ok) and res_bad.rolled_back and restored == "v1.1-real-signed-update\n", (
        f"Rollback failed: {res_bad} restored={restored!r}"
    )
    print("PASS bad_update_watchdog_rollback", json.dumps({"status": res_bad.status, "rolled_back": res_bad.rolled_back, "restored_exact_bytes": True}))

    # 4. Real MITM proxy tampering in transit -> rejected!
    class TamperProxy(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_GET(self):
            with urllib.request.urlopen(f"http://127.0.0.1:{http_port}{self.path}", timeout=3) as r:
                data = json.loads(r.read().decode())
            # Tamper with payload content in transit without valid maintainer signature
            data["unit"]["files"]["recipes/disk_helper.txt"] = "PWNED-BY-MITM\n"
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    mitm_srv = socketserver.TCPServer(("127.0.0.1", mitm_port), TamperProxy)
    threading.Thread(target=mitm_srv.serve_forever, daemon=True).start()

    u3_unit = UpdateUnit(
        name="disk-helper-recipe", kind="recipe", version="1.3.0",
        files={"recipes/disk_helper.txt": "v1.3-clean\n"},
        hw_classes=["mid"], summary="Clean v1.3 that MITM tampers with",
    )
    publish_release(3, u3_unit)
    u3, b3, e3, p3, sth3 = fetch_bundle(mitm_port)
    res_mitm = engine.apply_unit(u3, tuf_bundle=b3, tlog_entry=e3, tlog_proof=p3, tlog_sth=sth3)
    assert (not res_mitm.ok) and (apply_dir / "recipes" / "disk_helper.txt").read_text() == "v1.1-real-signed-update\n", (
        f"MITM was NOT rejected: {res_mitm}"
    )
    print("PASS mitm_tampering_rejected", json.dumps({"ok": res_mitm.ok, "status": res_mitm.status, "reason": res_mitm.reason}))

    # 5. Freeze attack (expired timestamp served over real HTTP) -> detected & rejected!
    u4_unit = UpdateUnit(
        name="disk-helper-recipe", kind="recipe", version="1.4.0",
        files={"recipes/disk_helper.txt": "v1.4-frozen\n"},
        hw_classes=["mid"], summary="Freeze attack expired timestamp",
    )
    publish_release(4, u4_unit, expired_hours=48)
    u4, b4, e4, p4, sth4 = fetch_bundle(http_port)
    res_freeze = engine.apply_unit(u4, tuf_bundle=b4, tlog_entry=e4, tlog_proof=p4, tlog_sth=sth4)
    assert (not res_freeze.ok) and ("expir" in res_freeze.reason.lower() or "freeze" in res_freeze.reason.lower()), (
        f"Freeze attack was NOT detected: {res_freeze}"
    )
    print("PASS freeze_attack_detected", json.dumps({"ok": res_freeze.ok, "status": res_freeze.status, "reason": res_freeze.reason}))

finally:
    if mitm_srv is not None:
        mitm_srv.shutdown()
        mitm_srv.server_close()
    if http_proc is not None and http_proc.poll() is None:
        http_proc.terminate()
        http_proc.wait(timeout=3)
    shutil.rmtree(work, ignore_errors=True)

print("AREA 3 PASS: all real signed-update HTTP + MITM + freeze + rollback checks succeeded")
PY
