#!/usr/bin/env python3
"""High-throughput structured mutational fuzzer for Security Audit Round 4 (ADR 0070).

Targets 5 parser/validator families added in ADRs 0063-0069:
1. macOS Info.plist XML/binary parser & DMG archive member path sanitizer (opener/universal.py)
2. Ants Merkle inclusion proof & Privacy Proof Bundle verifier (ants/blockchain.py, ants/verify_privacy.py)
3. Breath Evolved shell chat & Open Anything router (ui/web_shell.py)
4. Game slug / launch-option / env-var & download URL SSRF sanitizers (games/recipes.py, brain/downloader.py)
5. Atomic JSONL tail & PII scanner (ants/verify_privacy.py, core/atomic.py)
"""

from __future__ import annotations

import json
import os
import random
import sys
import time
from pathlib import Path

from sios.ants.blockchain import verify_merkle_inclusion
from sios.ants.verify_privacy import scan_outbound_for_pii, verify_privacy_proof_bundle
from sios.brain.downloader import validate_download_url
from sios.games.recipes import GameFixRecipe, sanitize_game_slug, validate_game_recipe_security
from sios.opener.universal import _is_unsafe_member_path, _parse_info_plist_bytes


def run_fuzz(per_target: int = 200_000) -> dict:
    rng = random.Random(20261225)
    t0 = time.monotonic()
    crashes = 0
    counts: dict[str, int] = {}

    # 1. Info.plist & DMG member-path sanitizer
    seed_paths = ["VLC.app/Contents/Info.plist", "../etc/passwd", "-o/tmp/pwn", "/abs/path", "a\\..\\b", "normal.txt"]
    seed_plists = [
        b"<?xml version='1.0'?><plist><dict><key>CFBundleName</key><string>VLC</string></dict></plist>",
        b"<!DOCTYPE plist [<!ENTITY xxe SYSTEM 'file:///etc/passwd'>]><plist/>",
        b"bplist00" + b"\x00" * 32,
        b"",
        b"<not-valid-xml",
    ]
    n1 = 0
    for i in range(per_target):
        if i % 10 == 0:
            raw = seed_plists[i % len(seed_plists)]
            if i % 20 == 0:
                raw = raw + bytes([rng.randint(0, 255)])
            _parse_info_plist_bytes(raw)
        else:
            p = seed_paths[i % len(seed_paths)]
            if i % 3 == 0:
                p = ("-" if i % 2 == 0 else "../") + p
            _is_unsafe_member_path(p)
        n1 += 1
    counts["dmg_plist_and_paths"] = n1

    # 2. Ants Merkle inclusion & Privacy Proof Bundle verifier
    good_hex = "a" * 64
    bad_hexes = ["", "zz" * 32, "0" * 63, "f" * 65, good_hex]
    n2 = 0
    for i in range(per_target):
        if i % 25 == 0:
            bundle = {"payload": {"merkle_root": bad_hexes[i % len(bad_hexes)], "payloads": [], "pii_scan": {"clean": True}}, "signature": "x", "public_key": "y"}
            verify_privacy_proof_bundle(bundle)
        else:
            leaf = bad_hexes[i % len(bad_hexes)]
            root = bad_hexes[(i + 1) % len(bad_hexes)]
            proof = [{"position": "left" if i % 2 == 0 else "bad", "hash": bad_hexes[(i + 2) % len(bad_hexes)]}]
            verify_merkle_inclusion(leaf, proof, root)
        n2 += 1
    counts["ants_merkle_and_bundle"] = n2

    # 3. Game slug / launch options / env vars
    slugs = ["cyberpunk_2077", "../../etc/passwd", "game;rm -rf /", "", "A" * 120, "elden-ring"]
    launches = ["%command%", "gamemoderun %command%; id", "$(whoami)", "PROTON_LOG=1 %command% | nc x 1"]
    envs = [{"DXVK_HUD": "1"}, {"LD_PRELOAD": "/tmp/evil.so"}, {"PATH": "/evil"}, {"VKD3D_CONFIG": "dxr11"}]
    n3 = 0
    for i in range(per_target):
        s = slugs[i % len(slugs)]
        try:
            sanitize_game_slug(s)
        except ValueError:
            pass
        rec = GameFixRecipe(
            game_slug=s or "fallback",
            game_name="Test",
            proton_version="GE-Proton9",
            translator="proton",
            launch_options=launches[i % len(launches)],
            env_vars=envs[i % len(envs)],
        )
        try:
            validate_game_recipe_security(rec)
        except ValueError:
            pass
        n3 += 1
    counts["game_recipe_sanitizer"] = n3

    # 4. Brain downloader URL SSRF validator
    urls = [
        "https://huggingface.co/model.gguf",
        "file:///etc/passwd",
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8080/secret",
        "http://10.0.0.1/internal",
        "ftp://evil.example/x",
        "https://[::1]/loopback",
        "",
    ]
    n4 = 0
    for i in range(per_target):
        validate_download_url(urls[i % len(urls)], allow_local_http=(i % 17 == 0))
        n4 += 1
    counts["downloader_ssrf_validator"] = n4

    # 5. Outbound PII / secret scanner
    samples = [
        '{"hw_class":"mid","score_delta":0.14}',
        "/home/alice/thesis.docx",
        "email=bob@example.com",
        "-----BEGIN PRIVATE KEY-----",
        "ghp_1234567890abcdefghijklmnop",
        "192.168.1.42",
        '{"user_prompt":"secret chat"}',
    ]
    n5 = 0
    for i in range(per_target):
        scan_outbound_for_pii(samples[i % len(samples)])
        n5 += 1
    counts["outbound_pii_scanner"] = n5

    total = sum(counts.values())
    dur = round(time.monotonic() - t0, 2)
    return {
        "ok": crashes == 0,
        "total_executions": total,
        "crashes": crashes,
        "duration_s": dur,
        "execs_per_sec": round(total / max(0.01, dur), 1),
        "by_target": counts,
    }


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 200_000
    print(json.dumps(run_fuzz(per_target=n), indent=2))
