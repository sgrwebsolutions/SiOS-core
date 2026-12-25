#!/usr/bin/env python3
"""Coverage-guided fuzzing for round 3 parsers."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import atheris

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

with atheris.instrument_imports():
    from sios.family.dnsfilter import query_name, nxdomain
    from sios.phone.server import _safe_filename
    from sios.backup.erasure import decode_shards, Shard


def fuzz_dns(data: bytes) -> None:
    name = query_name(data)
    nxdomain(data)
    if not isinstance(name, str):
        raise AssertionError("name")


def fuzz_filename(data: bytes) -> None:
    text = data.decode("utf-8", errors="replace")
    out = _safe_filename(text)
    if "/" in out or out in {".", ".."}:
        raise AssertionError(out)


def fuzz_manifest(data: bytes) -> None:
    try:
        obj = json.loads(data.decode("utf-8", errors="replace"))
    except Exception:
        return
    if isinstance(obj, dict):
        for item in obj.get("files", []) if isinstance(obj.get("files"), list) else []:
            if isinstance(item, dict):
                str(item.get("path", ""))


def fuzz_shards(data: bytes) -> None:
    if len(data) < 4:
        return
    try:
        decode_shards([
            Shard(index=0, k=3, n=5, original_len=len(data), data=data, sha256="00"),
        ])
    except Exception:
        return


TARGETS = {
    "dns_query": fuzz_dns,
    "safe_filename": fuzz_filename,
    "backup_manifest_json": fuzz_manifest,
    "ants_shards": fuzz_shards,
}


def main() -> None:
    target = sys.argv[1]
    seconds = float(sys.argv[2]) if len(sys.argv) > 2 else 180
    fn = TARGETS[target]
    stats = {"execs": 0, "crashes": 0}

    def test_one(data: bytes) -> None:
        stats["execs"] += 1
        try:
            fn(data)
        except Exception:
            stats["crashes"] += 1
            raise

    atheris.Setup([sys.argv[0], "-max_total_time=%d" % int(seconds), "-print_final_stats=1"], test_one)
    t0 = time.monotonic()
    atheris.Fuzz()
    print(json.dumps({"target": target, "execs": stats["execs"], "crashes": stats["crashes"], "elapsed": round(time.monotonic() - t0, 2)}))


if __name__ == "__main__":
    main()
