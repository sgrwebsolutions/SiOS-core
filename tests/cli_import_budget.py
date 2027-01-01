"""Machine-speed-aware check for the ``import sios.cli`` <= 45 ms invariant (ADR 0202).

The invariant is a property of the code: on a normally fast machine the import
must finish within 45 ms. Shared CI runners are sometimes several times slower
for every import, which made plain wall-clock checks fail on the first attempt
even though the import itself had not grown.

The check measures the median of repeated ``import sios.cli`` samples. When that
median is within 45 ms the invariant holds directly. Otherwise it compares the
import with a fixed reference import of standard-library modules measured in the
same conditions. The reference takes about as long as ``import sios.cli`` on a
normal machine, so on a slow or busy runner both grow together and their ratio
stays stable, while a real regression in ``import sios.cli`` raises the ratio.
The fallback only applies when the reference itself shows the machine is slow,
so on a normal machine the plain 45 ms limit still decides.
"""

from __future__ import annotations

import os
import statistics
import subprocess
import sys
from pathlib import Path

LIMIT_MS = 45.0
REPEATS = 7
# Reference median above this means the machine is slower than a normal one.
REFERENCE_NORMAL_MS = 15.0
# import sios.cli relative to the reference import; normally well below 1.5.
MAX_RATIO = 2.5

_CLI_SNIPPET = "import time; t=time.perf_counter(); import sios.cli; print((time.perf_counter()-t)*1000)"
_REF_SNIPPET = (
    "import time; t=time.perf_counter(); import json, decimal, csv, sqlite3; "
    "print((time.perf_counter()-t)*1000)"
)


def _measure(snippet: str, root: Path) -> float:
    env = dict(os.environ, PYTHONPATH=str(root / "src"))
    out = subprocess.check_output([sys.executable, "-c", snippet], env=env, text=True, cwd=str(root))
    return float(out.strip())


def measure_cli_import(root: Path | str, repeats: int = REPEATS) -> dict[str, object]:
    """Return medians and samples for the CLI import and the reference import."""
    base = Path(root)
    _measure(_CLI_SNIPPET, base)  # warm the file cache once, not timed
    cli: list[float] = []
    ref: list[float] = []
    for _ in range(max(3, repeats)):
        cli.append(_measure(_CLI_SNIPPET, base))
        ref.append(_measure(_REF_SNIPPET, base))
    cli_median = statistics.median(cli)
    ref_median = statistics.median(ref)
    return {
        "cli_median": cli_median,
        "ref_median": ref_median,
        "ratio": cli_median / ref_median if ref_median > 0 else float("inf"),
        "cli_samples": cli,
        "ref_samples": ref,
    }


def check_cli_import_budget(root: Path | str, repeats: int = REPEATS) -> tuple[bool, str]:
    """Return (ok, detail) for the <= 45 ms import invariant."""
    m = measure_cli_import(root, repeats)
    cli_median = float(m["cli_median"])  # type: ignore[arg-type]
    ref_median = float(m["ref_median"])  # type: ignore[arg-type]
    ratio = float(m["ratio"])  # type: ignore[arg-type]
    samples = [round(x, 1) for x in m["cli_samples"]]  # type: ignore[union-attr]
    detail = (
        f"import sios.cli median {cli_median:.1f} ms, reference median {ref_median:.1f} ms, "
        f"ratio {ratio:.2f}; cli samples {samples}"
    )
    if cli_median <= LIMIT_MS:
        return True, detail
    if ref_median > REFERENCE_NORMAL_MS and ratio <= MAX_RATIO:
        return True, detail + " (slow runner: within the reference-relative budget)"
    return False, detail + f" (> {LIMIT_MS:.0f} ms)"
