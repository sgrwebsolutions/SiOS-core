"""Approved app-install refreshes missing apt lists only when Connected and online."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "scripts" / "build_iso.sh"


def _helper_source() -> str:
    text = BUILD.read_text(encoding="utf-8")
    start = text.index("cat > /usr/local/libexec/sios-priv-helper <<'HELPER_EOF'")
    start = text.index("\n", start) + 1
    end = text.index("\nHELPER_EOF", start)
    return text[start:end] + "\n"


class AppInstallAptListsTests(unittest.TestCase):
    def test_helper_refreshes_missing_lists_only_when_connected_and_online(self) -> None:
        src = _helper_source()
        app = src.split("app-install)", 1)[1].split("apt-remove)", 1)[0]
        self.assertIn("apt-get update", app)
        self.assertIn("timeout 90", app)
        self.assertIn("connected", app)
        self.assertIn("Local mode", app)
        self.assertIn("offline", app)
        self.assertIn("Nothing was installed", app)
        self.assertLess(app.index("apt-get update"), app.index("apt-get install"))

    def test_build_still_drops_packaged_apt_lists(self) -> None:
        text = BUILD.read_text(encoding="utf-8")
        self.assertIn("rm -rf /var/lib/apt/lists/*", text)


if __name__ == "__main__":
    unittest.main()
