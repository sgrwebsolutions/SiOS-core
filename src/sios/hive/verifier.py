"""Backwards-compatibility alias for sios.ants.verifier."""

from __future__ import annotations

import importlib
import sys

sys.modules[__name__] = importlib.import_module("sios.ants.verifier")
