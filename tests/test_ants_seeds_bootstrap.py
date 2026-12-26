"""Tests for Ants v3 volunteer seed/relay CLI, DNS TXT bootstrap, and k-of-n signing ceremony."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from sios.ants.daemon import AntsNode
from sios.ants.seeds import (
    DEFAULT_DNS_SEEDS,
    DEFAULT_SEED_LIST,
    SeedPeer,
    format_dns_txt_seed,
    parse_dns_txt_seed,
    resolve_dns_seeds,
)
from sios.hive.signing import Signer


def _run_cli(*args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "sios.cli", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )


class TestAntsSeedsBootstrap(unittest.TestCase):
    def test_defaults_kept_empty_until_rollout(self) -> None:
        self.assertEqual(DEFAULT_SEED_LIST["seeds"], [])
        self.assertEqual(DEFAULT_DNS_SEEDS, [])

    def test_dns_txt_parse_format_and_validation(self) -> None:
        sp = SeedPeer(host="203.0.113.10", port=47770, label="eu-1", node_id="a" * 40, relay=True)
        txt = format_dns_txt_seed(sp)
        self.assertIn("v=ants1;", txt)
        self.assertIn("relay=1", txt)

        parsed = parse_dns_txt_seed(txt)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.host, "203.0.113.10")
        self.assertEqual(parsed.port, 47770)
        self.assertEqual(parsed.node_id, "a" * 40)
        self.assertTrue(parsed.relay)

        # Malformed / unsafe records rejected
        self.assertIsNone(parse_dns_txt_seed("v=spf1 include:example.com ~all"))
        self.assertIsNone(parse_dns_txt_seed("v=ants1;ip=not-an-ip;port=47770"))
        self.assertIsNone(parse_dns_txt_seed("v=ants1;ip=127.0.0.1;port=99999"))
        self.assertIsNone(parse_dns_txt_seed("v=ants1;ip=127.0.0.1;port=47770;id=short"))

    def test_bootstrap_via_dns_txt_records_over_noise_xx(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td)
                seed = AntsNode(port=0, level="full", data_dir=p / "seed", enable_relay=True)
                joiner = AntsNode(port=0, level="full", data_dir=p / "joiner")
                await seed.start()
                await joiner.start()
                try:
                    txt = format_dns_txt_seed(
                        SeedPeer(
                            host=seed.host,
                            port=seed.port,
                            label="test-dns-seed",
                            node_id=seed.node_id,
                            relay=True,
                        )
                    )
                    fake_dns = lambda dom: [txt, "v=spf1 ignore-me"] if dom == "_ants.test.local" else []
                    res = await joiner.bootstrap(
                        dns_seeds=["_ants.test.local"],
                        dns_resolver=fake_dns,
                        use_cache=False,
                    )
                    self.assertTrue(res["bootstrapped"])
                    self.assertEqual(res["dns_hits"], 1)
                    self.assertIn(seed.node_id, joiner.known_relays)
                    self.assertTrue(joiner.verify_privacy_ledger()["ok"])
                finally:
                    await joiner.stop()
                    await seed.stop()

        asyncio.run(_run())

    def test_cli_volunteer_seed_relay_and_k_of_n_signing_ceremony(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            env = {"SIOS_HOME": str(p / "home")}

            # 1. Print volunteer seed+relay entry & DNS TXT record
            cp1 = _run_cli(
                "ants", "seed", "--host", "127.0.0.1", "--port", "47770",
                "--relay", "--label", "test-vol", "--print-entry",
                env_extra=env,
            )
            self.assertEqual(cp1.returncode, 0, cp1.stderr)
            info = json.loads(cp1.stdout)
            self.assertTrue(info["seed"]["relay"])
            self.assertIn("v=ants1;", info["dns_txt"])
            self.assertIsNotNone(parse_dns_txt_seed(info["dns_txt"]))

            # 2. Run volunteer seed+relay for 0.15s cleanly
            cp2 = _run_cli(
                "ants", "seed", "--host", "127.0.0.1", "--port", "0",
                "--relay", "--duration", "0.15",
                env_extra=env,
            )
            self.assertEqual(cp2.returncode, 0, cp2.stderr)
            self.assertIn("zero-knowledge circuit relay", cp2.stdout)

            # 3. Multi-maintainer 2-of-3 signing ceremony via CLI
            m1, m2, m3 = Signer.generate(), Signer.generate(), Signer.generate()
            k1 = p / "m1.json"
            k2 = p / "m2.json"
            k1.write_text(json.dumps(m1.to_dict()), encoding="utf-8")
            k2.write_text(json.dumps(m2.to_dict()), encoding="utf-8")

            sl_path = p / "community-seeds.json"
            sl_path.write_text(
                json.dumps(
                    {
                        "v": 2,
                        "network": "sios-ants-mainnet",
                        "updated": "2026-12-24",
                        "seeds": [info["seed"]],
                        "signatures": [],
                    }
                ),
                encoding="utf-8",
            )

            # Sign with m1 -> 1 sig fails threshold=2
            self.assertEqual(_run_cli("ants", "seed-sign", str(sl_path), "--key", str(k1), env_extra=env).returncode, 0)
            v1 = _run_cli(
                "ants", "seed-sign", str(sl_path), "--verify", "--threshold", "2",
                "--trusted", m1.public, "--trusted", m2.public, "--trusted", m3.public,
                env_extra=env,
            )
            self.assertNotEqual(v1.returncode, 0)

            # Sign with m2 -> 2-of-3 passes!
            self.assertEqual(_run_cli("ants", "seed-sign", str(sl_path), "--key", str(k2), env_extra=env).returncode, 0)
            v2 = _run_cli(
                "ants", "seed-sign", str(sl_path), "--verify", "--threshold", "2",
                "--trusted", m1.public, "--trusted", m2.public, "--trusted", m3.public,
                env_extra=env,
            )
            self.assertEqual(v2.returncode, 0, v2.stdout + v2.stderr)
            self.assertIn("PASS", v2.stdout)


if __name__ == "__main__":
    unittest.main()
