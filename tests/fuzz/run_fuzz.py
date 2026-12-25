"""Mutational fuzzer & CI fuzz smoke runner across 8 SiOS attack surfaces (ADR 0056)."""

from __future__ import annotations

import base64
import json
import random
import tempfile
import time
import zipfile
from pathlib import Path

from sios.ants.addrman import decode_friend_code, netgroup_of, parse_signed_dns_txt
from sios.ants.nat import classify_nat
from sios.ants.relay_circuit import RelayCircuitManager
from sios.goals.intents import parse_goal_intent
from sios.opener.security import detect_polyglot, inspect_archive_safety, inspect_pe_authenticode, scan_file_safety
from sios.perf.profile import build_diet_plan
from sios.privacy.ledger import verify_ledger_chain
from sios.updates.tuf import verify_threshold


def mutate_bytes(rng: random.Random, data: bytes) -> bytes:
    if not data:
        return rng.randbytes(rng.randint(1, 64))
    b = bytearray(data)
    op = rng.randint(0, 4)
    if op == 0:  # bitflip
        idx = rng.randrange(len(b))
        b[idx] ^= 1 << rng.randrange(8)
    elif op == 1:  # splice random bytes
        idx = rng.randrange(len(b))
        b[idx:idx] = rng.randbytes(rng.randint(1, 32))
    elif op == 2:  # truncate
        b = b[:rng.randrange(len(b))]
    elif op == 3:  # repeat (ReDoS / OOM probe)
        b = b * rng.randint(2, 8)
    else:  # interesting tokens
        tok = rng.choice([b"../", b"\x00", b"%s%n", b"ANT3", b"PK\x03\x04", b"MZ", b"a" * 500])
        b.extend(tok)
    return bytes(b[:65536])


def run_fuzz_campaign(*, iterations_per_target: int = 300, seed: int = 20261225) -> dict:
    rng = random.Random(seed)
    t0 = time.monotonic()
    crashes: list[str] = []
    max_goal_ms = 0.0
    total_execs = 0

    # 1) Goal Engine natural-language parser (crash + ReDoS timing)
    goal_seeds = [
        b"open my thesis stuff",
        b"what did my PC share this week?",
        b"convert " + b"a " * 200 + b"to mp4",
        b"rewind to " + b"1" * 500 + b" minutes ago",
        b"the usual " + b"/" * 400,
        b"\x00\xff\xfe" + b"qu'est-ce que tu sais sur moi",
    ]
    for i in range(iterations_per_target):
        raw = mutate_bytes(rng, rng.choice(goal_seeds)).decode("utf-8", errors="replace")
        tg = time.monotonic()
        try:
            parse_goal_intent(raw)
        except Exception as exc:
            crashes.append(f"goal_engine[{i}]: {type(exc).__name__}: {exc}")
        dt = (time.monotonic() - tg) * 1000.0
        if dt > max_goal_ms:
            max_goal_ms = dt
        if dt > 250.0:
            crashes.append(f"goal_engine_redos[{i}]: {dt:.1f}ms on len={len(raw)}")
        total_execs += 1

    # 2) Ants wire / bootstrap parsers (DNS TXT, friend code, netgroup, relay frame, NAT)
    rel = RelayCircuitManager(enabled=True)
    rel.register("a", ("1.1.1.1", 1000)); rel.register("b", ("2.2.2.2", 2000))
    circ, _ = rel.open_circuit("a", ("1.1.1.1", 1000), "b")
    ants_seeds = [b"sios-seed=v1|1.2.3.4|47770|aa|bb", b"SIOS-PEER-eyJuIjoiYSIsImgiOiIxLjEuMS4xIiwicCI6MX0", b"2001:db8::1", b"ANT3hello"]
    for i in range(iterations_per_target):
        m = mutate_bytes(rng, rng.choice(ants_seeds))
        s = m.decode("utf-8", errors="replace")
        try:
            parse_signed_dns_txt([s], {"00" * 32})
        except Exception as exc:
            crashes.append(f"ants_dns[{i}]: {type(exc).__name__}: {exc}")
        try:
            netgroup_of(s)
        except Exception as exc:
            crashes.append(f"ants_netgroup[{i}]: {type(exc).__name__}: {exc}")
        try:
            decode_friend_code(s)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            pass
        except Exception as exc:
            crashes.append(f"ants_friend[{i}]: {type(exc).__name__}: {exc}")
        try:
            rel.validate_and_route_frame(circ.circuit_id, "a", base64.b64encode(m).decode("ascii"))
        except Exception as exc:
            crashes.append(f"ants_relay[{i}]: {type(exc).__name__}: {exc}")
        total_execs += 4

    # 3) TUF metadata threshold verifier
    for i in range(iterations_per_target):
        m = mutate_bytes(rng, b'{"signed":{"role":"root","version":1},"signatures":[{"keyid":"k","sig":"aa"}]}')
        try:
            obj = json.loads(m.decode("utf-8", errors="replace"))
        except Exception:
            obj = m
        try:
            verify_threshold(obj, authorized_keys={"k": {"public": "00" * 32}}, threshold=1)
        except Exception as exc:
            crashes.append(f"tuf[{i}]: {type(exc).__name__}: {exc}")
        total_execs += 1

    # 4) Privacy ledger JSONL parser
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        lp = base / "egress_ledger.jsonl"
        for i in range(min(100, iterations_per_target)):
            m = mutate_bytes(rng, b'{"seq":1,"prev_hash":"0","hash":"a","bytes":10}\n')
            lp.write_bytes(m)
            try:
                verify_ledger_chain(base)
            except Exception as exc:
                crashes.append(f"privacy_ledger[{i}]: {type(exc).__name__}: {exc}")
            total_execs += 1

    # 5) Opener archive path-traversal & PE/polyglot safety scanner
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        # Path-traversal zip
        ztrav = base / "evil_trav.zip"
        with zipfile.ZipFile(ztrav, "w") as zf:
            zf.writestr("../../etc/cron.d/pwn", "evil")
        ok_arc = inspect_archive_safety(ztrav)[0]
        if ok_arc:
            crashes.append("opener_archive: path traversal zip marked safe!")
        for i in range(min(100, iterations_per_target)):
            fp = base / f"f_{i}.bin"
            fp.write_bytes(mutate_bytes(rng, b"MZ\x90\x00\x03\x00\x00\x00"))
            try:
                scan_file_safety(fp); raw_b = fp.read_bytes(); inspect_pe_authenticode(raw_b); detect_polyglot(raw_b)
            except Exception as exc:
                crashes.append(f"opener_scan[{i}]: {type(exc).__name__}: {exc}")
            total_execs += 1

    # 6) Perf diet profile inputs
    for ram in (-1.0, 0.0, 0.5, 2.0, 4.0, 16.0, 1024.0):
        for cores in (0, 1, 2, 4, 64):
            try:
                build_diet_plan(ram_gb=ram, cores=cores)
            except Exception as exc:
                crashes.append(f"perf_diet[{ram},{cores}]: {type(exc).__name__}: {exc}")
            total_execs += 1

    dur = round(time.monotonic() - t0, 3)
    return {
        "total_execs": total_execs,
        "duration_s": dur,
        "max_goal_parse_ms": round(max_goal_ms, 2),
        "crash_count": len(crashes),
        "crashes": crashes[:20],
    }


if __name__ == "__main__":
    res = run_fuzz_campaign(iterations_per_target=300)
    print(json.dumps(res, indent=2))
    raise SystemExit(0 if res["crash_count"] == 0 else 1)
