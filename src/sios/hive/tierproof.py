"""Backwards-compatibility alias for sios.ants.tierproof."""

from __future__ import annotations

import importlib
import sys

sys.modules[__name__] = importlib.import_module("sios.ants.tierproof")
