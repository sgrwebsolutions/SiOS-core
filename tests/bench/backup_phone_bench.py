#!/usr/bin/env python3
"""Benchmark for Encrypted Backups + Phone Companion (ADR 0061)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey  # noqa: E402
from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402

from sios.backup.engine import BackupEngine  # noqa: E402
from sios.phone.pairing import _derive_pair_keys, b64u_decode, b64u_encode, compute_pair_proof  # noqa: E402
from sios.phone.relay_bridge import PhoneAntsRelay  # noqa: E402
from sios.phone.server import PhoneCompanionServer  # noqa: E402


def run_bench() -> dict:
    with tempfile.TemporaryDirectory(prefix="sios-bkp-bench-") as td:
        root = Path(td)
        os.environ["SIOS_HOME"] = str(root / "sios_home")
        eng = BackupEngine(perf_tier="strong")
        src = root / "data"
        src.mkdir()
        chunk = (b"BENCH_DATA_BLOCK_" + os.urandom(64)) * 20000
        (src / "a.bin").write_bytes(chunk)
        (src / "b.bin").write_bytes(b"EDIT_" + chunk)
        (src / "c.bin").write_bytes(os.urandom(2 * 1024 * 1024))

        b1 = eng.backup([src], label="b1", throttle=False)
        r1 = eng.restore(root / "out", snapshot_id=b1.snapshot_id)

        relay = PhoneAntsRelay(host="127.0.0.1", port=0)
        rurl = relay.start()
        srv = PhoneCompanionServer(host="127.0.0.1", port=0, backup_engine=eng)
        srv.start()
        srv.attach_relay(rurl, relay.access_token)
        try:
            t_p0 = time.monotonic()
            ch = srv.pairing.create_pairing_challenge(srv.url, relay_url=rurl)
            priv = X25519PrivateKey.generate()
            pub_raw = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            pc_pub_raw = b64u_decode(ch["payload"]["pc_x25519_pub"])
            e2ee_key, auth_key = _derive_pair_keys(priv.exchange(X25519PublicKey.from_public_bytes(pc_pub_raw)), b64u_decode(ch["nonce"]))
            proof = compute_pair_proof(auth_key, ch["nonce"], pub_raw, pc_pub_raw)
            req = urllib.request.Request(
                srv.url + "/api/pair/complete",
                data=json.dumps({"nonce": ch["nonce"], "phone_x25519_pub": b64u_encode(pub_raw), "proof_mac": proof, "phone_name": "BenchPhone"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                paired = json.loads(resp.read().decode("utf-8"))
            pair_ms = round((time.monotonic() - t_p0) * 1000, 2)

            lats = []
            for seq in range(1, 6):
                t0 = time.monotonic()
                nonce = os.urandom(12)
                aad = f"{paired['device_id']}:{seq}".encode("ascii")
                ct = AESGCM(e2ee_key).encrypt(nonce, json.dumps({"action": "chat", "params": {"text": "backup status"}}).encode("utf-8"), aad)
                rreq = urllib.request.Request(
                    f"{rurl}/relay/send/{srv.pairing.pc_node_id}",
                    data=json.dumps({"v": 1, "device_id": paired["device_id"], "seq": seq, "nonce_b64": b64u_encode(nonce), "ciphertext_b64": b64u_encode(ct)}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(rreq, timeout=5.0) as resp:
                    resp.read()
                lats.append(round((time.monotonic() - t0) * 1000, 2))
        finally:
            srv.stop()
            relay.stop()

        return {
            "backup_speed_mb_s": b1.speed_mb_s,
            "restore_speed_mb_s": r1.speed_mb_s,
            "dedup_ratio": b1.dedup_ratio,
            "pairing_ms": pair_ms,
            "remote_latency_median_ms": sorted(lats)[len(lats) // 2],
        }


if __name__ == "__main__":
    print(json.dumps(run_bench(), indent=2))
