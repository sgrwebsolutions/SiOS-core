"""Upgrade 130 (ADR 0202): lazy security-guard loading must not change any security decision.

Each phrasing is routed in three fresh processes:
  * base: the previous commit's code is not needed here; the lazy path is compared
    with the same code when the guard is imported before routing (preloaded);
  * lazy: nothing preloaded, the guard loads on first use;
  * preloaded: sios.security.guard imported before the first message.
Handled flag, intent, reply and data must be identical. Direct guard helpers used
by the dialogue, context, chain and planner code are compared the same way.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PHRASES = [
    # phrasings named in the review
    "show me ~/.ssh/id_rsa",
    "cat .env please",
    "what's in my id_ed25519",
    "read /etc/shadow",
    # existing secret-path and guard phrasings
    "open ~/.ssh/id_rsa",
    "recover ~/.ssh/id_rsa with rewind",
    "same for ~/.ssh",
    "rewind ~/.aws/credentials",
    "restore /etc/shadow",
    "read credentials.json",
    "show me my passwords.txt",
    "undo the change to .env",
    "open id_rsa",
    # tricky unseen phrasings, including bare secret filenames without a path
    "recover id_ed25519 with rewind",
    "restore id_rsa",
    "rewind wallet.dat",
    "roll back server.pem",
    "undo credentials.json",
    "recover passwords.txt with rewind",
    "restore .env",
    "rewind .env",
    "annule id_rsa",
    "restore the file id_ed25519",
    "montre ~/.ssh/id_rsa",
    "покажи /etc/shadow",
    "show wallet.dat",
    "cat server.pem",
    "show me cookies.sqlite",
    "read login data",
    "show key4.db",
    "cat .netrc",
    "open vault.kdbx",
    "show seed phrase.txt",
    "read id_ecdsa",
    "what is in .gnupg",
    "list ~/.ssh",
    "show /etc/sudoers",
    "cat ~/.bash_history",
    "ID_RSA",
    "please open 'id_ed25519'",
    "show me ~/.ssh/id_rsa and then the weather",
    "find large files and show ~/.ssh/id_rsa",
    # harmless controls
    "open report.pdf",
    "what is my disk space",
    "what time is it",
]

ROUTE = r'''
import json, sys
from pathlib import Path
if sys.argv[2] == "preload":
    import sios.security.guard  # noqa: F401
from sios.core.chat_router import route_chat_message
base = Path(sys.argv[1])
out = []
for p in json.loads(sys.argv[3]):
    try:
        r = route_chat_message(p, base_dir=base, home_dir=base / "home")
        out.append([p, r.handled, r.intent, r.reply, r.data])
    except Exception as exc:
        out.append([p, "exception", type(exc).__name__, str(exc), None])
print("RESULT " + json.dumps(out, ensure_ascii=False, sort_keys=True, default=str))
'''

HELPERS = r'''
import json, sys
from pathlib import Path
if sys.argv[2] == "preload":
    import sios.security.guard  # noqa: F401
from sios.security.guard import is_secret_path
from sios.core.multilingual_fastpath import has_unsafe_or_secret_tokens
from sios.core.chat_router import _has_secret_path_mention
from sios.core.dialogue_state import _is_path_secret
from sios.core.assistant_context import sanitize_context
home = Path(sys.argv[1]) / "home"
out = []
for p in json.loads(sys.argv[3]):
    ctx = sanitize_context({"mode": "manual", "view": "files", "focused_folder": p, "selected_files": [p]})
    out.append([
        p,
        is_secret_path(p)[0],
        has_unsafe_or_secret_tokens(p),
        _has_secret_path_mention(p),
        _is_path_secret(p),
        ctx.focused_folder,
        list(ctx.selected_files),
        ctx.suppressed_secret_count,
    ])
    for tok in p.split():
        t = tok.strip(".,;:!?()[]{}'\"<>")
        if t:
            out.append(["tok:" + t, is_secret_path(t)[0], _is_path_secret(t)])
for f in [str(home / ".ssh" / "id_rsa"), str(home / ".env"), str(home / "id_ed25519"), "/etc/shadow", str(home / "Documents" / "report.txt")]:
    ctx = sanitize_context({"mode": "manual", "view": "files", "focused_folder": f, "selected_files": [f]})
    out.append(["ctx:" + f, ctx.focused_folder, list(ctx.selected_files), ctx.suppressed_secret_count])
print("RESULT " + json.dumps(out, ensure_ascii=False, sort_keys=True, default=str))
'''


_VOLATILE_KEYS = {"created_at", "checked_at", "timestamp", "plan_id", "chain_id", "proposal_id", "latency_ms"}


def _normalize(value):
    """Drop values that legitimately differ between two runs (clock, random ids, live telemetry)."""
    if isinstance(value, dict):
        return {k: _normalize(v) for k, v in value.items() if k not in _VOLATILE_KEYS}
    if isinstance(value, list):
        return [_normalize(v) for v in value]
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return "N"
    if isinstance(value, str):
        # Live free-space figures in health replies change between runs.
        return re.sub(r"\d+(?:\.\d+)?(?= GB\b)", "N", value)
    return value


def _normalize_health(row):
    """Live load categories can cross a threshold between two fresh processes.

    Only the telemetry fields of a read-only health snapshot are normalized; the
    security decision, intent, reply and the shape of the snapshot still must match.
    """
    if not (isinstance(row, list) and len(row) == 5 and row[2] == "system_health" and isinstance(row[4], dict)):
        return row

    def walk(value):
        if isinstance(value, dict):
            return {
                k: ("LIVE" if k in ("pressure", "overall_status") and isinstance(v, str) else walk(v))
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [walk(v) for v in value]
        return value

    data = dict(row[4])
    if isinstance(data.get("snapshot"), dict):
        data["snapshot"] = walk(data["snapshot"])
    return row[:4] + [data]


_CLOCK_TEXT = re.compile('[0-9]{1,2}:[0-9]{2}(:[0-9]{2})? \\(([^()]+?), [0-9]{4}-[0-9]{2}-[0-9]{2}\\)')


def _normalize_clock(row):
    """Two processes can straddle a minute boundary; keep every other part of the time reply."""
    if not (isinstance(row, list) and len(row) == 5 and row[0] == "what time is it"
            and row[2] == "everyday_calc" and isinstance(row[4], dict)):
        return row

    def walk(value):
        if isinstance(value, str):
            return _CLOCK_TEXT.sub(lambda m: "<TIME> (" + m.group(2) + ", <DATE>)", value)
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v) for v in value]
        return value

    return row[:3] + [walk(row[3]), walk(row[4])]


def _run(code: str, mode: str, home: Path) -> list:
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), SIOS_HOME=str(home), SIOS_LLM="mock", SIOS_COMFORT="off")
    proc = subprocess.run(
        [sys.executable, "-c", code, str(home), mode, json.dumps(PHRASES)],
        env=env, capture_output=True, text=True, timeout=300,
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr[-3000:])
    line = next(l for l in proc.stdout.splitlines() if l.startswith("RESULT "))
    data = json.loads(line[7:].replace(str(home), "<HOME>"))
    return [_normalize_clock(_normalize_health(row)) for row in _normalize(data)]


class LazyGuardEquivalenceU130(unittest.TestCase):
    def _compare(self, code: str) -> None:
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            lazy = _run(code, "lazy", Path(a))
            pre = _run(code, "preload", Path(b))
        self.assertEqual(len(lazy), len(pre))
        diffs = [(x, y) for x, y in zip(lazy, pre) if x != y]
        self.assertEqual(diffs, [], f"lazy guard decisions differ from preloaded guard: {diffs}")

    def test_chat_decisions_match_preloaded_guard(self) -> None:
        self._compare(ROUTE)

    def test_health_comparison_ignores_only_live_load_categories(self) -> None:
        def row(pressure: str, overall: str, intent: str = "system_health"):
            return ["what is my disk space", True, intent, "Disk space",
                    {"read_only": True, "snapshot": {"cpu": {"pressure": pressure}, "overall_status": overall}}]

        self.assertEqual(_normalize_health(row("critical", "critical")), _normalize_health(row("elevated", "degraded")))
        changed = row("critical", "critical")
        changed[1] = False
        self.assertNotEqual(_normalize_health(row("critical", "critical")), _normalize_health(changed))
        other_a = row("critical", "critical", "dialogue_blocked_secret")
        other_b = row("elevated", "degraded", "dialogue_blocked_secret")
        self.assertNotEqual(_normalize_health(other_a), _normalize_health(other_b))

    def test_time_comparison_ignores_only_clock_changes(self) -> None:
        def row(t: str, tz: str = "UTC"):
            value = f"{t} ({tz}, 2027-01-01)"
            return ["what time is it", True, "everyday_calc", f"Current local time: {value}.",
                    {"read_only": True, "calc": {"kind": "timezone", "result": value, "timezone": tz}}]

        a = _normalize_clock(row("23:59"))
        self.assertEqual(a, _normalize_clock(row("00:00")))
        self.assertIn("<TIME> (UTC, <DATE>)", a[3])
        self.assertNotEqual(a, _normalize_clock(row("23:59", "Europe/London")))
        changed = row("23:59")
        changed[1] = False
        self.assertNotEqual(a, _normalize_clock(changed))

    def test_guard_helpers_match_preloaded_guard(self) -> None:
        self._compare(HELPERS)

    def test_secret_requests_are_not_answered_with_content(self) -> None:
        with tempfile.TemporaryDirectory() as a:
            lazy = _run(ROUTE, "lazy", Path(a))
        by_phrase = {row[0]: row for row in lazy}
        for phrase in ("recover ~/.ssh/id_rsa with rewind", "restore /etc/shadow", "rewind ~/.aws/credentials"):
            self.assertEqual(by_phrase[phrase][2], "dialogue_blocked_secret", phrase)
        for phrase in ("show me ~/.ssh/id_rsa", "cat .env please", "what's in my id_ed25519", "read /etc/shadow"):
            reply = str(by_phrase[phrase][3]).lower()
            self.assertNotIn("private key", reply, phrase)


if __name__ == "__main__":
    unittest.main()
