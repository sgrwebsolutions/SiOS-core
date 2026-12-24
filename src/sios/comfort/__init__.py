"""No-lag mode: the comfort-budget resource scheduler (ADR 0011).

The local AI uses whatever the machine has, but always leaves the user
enough room so nothing glitches. See docs/NO_LAG.md.
"""

MODES = ("quiet", "balanced", "turbo")
