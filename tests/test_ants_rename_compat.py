"""Backwards-compatibility tests for the internal hive -> ants package rename."""

from __future__ import annotations

import importlib
import unittest

import sios.ants as ants_pkg
import sios.hive as hive_pkg


SUBMODULES = (
    "bulletin",
    "cli",
    "consent",
    "impact",
    "log",
    "node",
    "packet",
    "privacy",
    "quorum",
    "relay",
    "scrub",
    "settings",
    "signing",
    "simulate",
    "tierproof",
    "transport",
    "verifier",
)


class TestAntsHiveRenameCompat(unittest.TestCase):
    def test_canonical_ants_and_hive_shim_identity(self) -> None:
        self.assertEqual(ants_pkg.ANTS_PROTOCOL_VERSION, 3)
        self.assertEqual(ants_pkg.TIERS, hive_pkg.TIERS)
        for name in SUBMODULES:
            m_ants = importlib.import_module(f"sios.ants.{name}")
            m_hive = importlib.import_module(f"sios.hive.{name}")
            self.assertIs(m_ants, m_hive, f"sios.hive.{name} must alias sios.ants.{name}")

    def test_canonical_symbol_aliases(self) -> None:
        from sios.ants.log import AntsLog, HiveLog
        from sios.ants.settings import ants_dir, hive_dir

        self.assertIs(AntsLog, HiveLog)
        self.assertIs(ants_dir, hive_dir)


if __name__ == "__main__":
    unittest.main()
