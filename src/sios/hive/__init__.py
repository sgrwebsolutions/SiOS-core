"""The Hive: opt-in sharing of tested improvements between SiOS installs ("bees").

Every module here is local-first and pull-only. Nothing in the Hive listens
for inbound connections, and nothing received is ever executed before it has
been signature-checked, scope-checked, scanned and re-tested in a sandbox
against the local scoreboard. See docs/HIVE.md.
"""

TIERS = ("weak", "mid", "strong")
TIER_FOR_PROFILE = {"nano": "weak", "lite": "weak", "standard": "mid", "performance": "strong"}
