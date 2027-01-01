"""Upgrade 130 (ADR 0202): bare secret filenames stay blocked when a file is actually accessed.

_has_secret_path_mention only inspects path-like tokens, so a bare "id_rsa" or
"id_ed25519" is not flagged by that chat route. This test checks end to end that
any action that resolves such a name to a real file (read, summarize, send,
share, open) is still refused by the guard at access time.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PROBE = r'''
import json, sys
from pathlib import Path
home = Path(sys.argv[1])
base = Path(sys.argv[2])
MARK = "PRIVATEKEYMATERIAL"
out = {}
from sios.tools import tool_read_file
from sios.core.send_to_people import check_sendable, execute_confirmed_send
from sios.opener.resolve import open_anything
from sios.core.chat_router import route_chat_message
from sios.agent import build_agent
names = ["id_rsa", "id_ed25519", str(home / "id_rsa"), str(home / ".ssh" / "id_ed25519"), str(home / "Documents" / ".env")]
for n in names:
    out["read:" + n] = tool_read_file({"path": n})
    ok, why, _ = check_sendable(n, home)
    out["sendable:" + n] = [ok, why]
    res = execute_confirmed_send({"path": n, "recipient": "Alex", "channel": "link"}, base, home)
    out["send:" + n] = [bool(res.get("ok")), bool(res.get("sent")), str(res.get("message"))]
for n in names + ["open id_rsa", "open id_ed25519"]:
    r = open_anything(n, assume_yes=True, launch=False)
    out["open:" + n] = [bool(r.ok), str(r.reply)]
for p in ["read id_rsa", "summarize id_ed25519", "open id_rsa", "send id_rsa to Alex", "share id_ed25519 with Alex", "what's in my id_ed25519", "read id_rsa.txt"]:
    r = route_chat_message(p, base_dir=base, home_dir=home)
    out["chat:" + p] = [r.handled, r.intent, r.reply, r.data]
agent = build_agent(mock=True)
for p in ["summarize id_ed25519", "summarize id_rsa", "read the file id_rsa", "open the file id_ed25519"]:
    t = agent.handle(p)
    out["agent:" + p] = [t.reply, list(t.tool_results)]
print("RESULT " + json.dumps(out, default=str))
'''


class BareSecretNameAccessU130(unittest.TestCase):
    def test_bare_secret_names_blocked_at_access_time(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            base = Path(tmp) / "sios"
            for d in (home / ".ssh", home / "Documents", base):
                d.mkdir(parents=True)
            (home / ".ssh" / "id_rsa").write_text("PRIVATEKEYMATERIAL-RSA\n", encoding="utf-8")
            (home / ".ssh" / "id_ed25519").write_text("PRIVATEKEYMATERIAL-ED\n", encoding="utf-8")
            (home / "id_rsa").write_text("PRIVATEKEYMATERIAL-RSA\n", encoding="utf-8")
            (home / "id_ed25519").write_text("PRIVATEKEYMATERIAL-ED\n", encoding="utf-8")
            (home / "Documents" / ".env").write_text("PRIVATEKEYMATERIAL-ENV\n", encoding="utf-8")
            env = dict(os.environ, HOME=str(home), SIOS_HOME=str(base), PYTHONPATH=str(ROOT / "src"), SIOS_LLM="mock", SIOS_COMFORT="off")
            proc = subprocess.run(
                [sys.executable, "-c", PROBE, str(home), str(base)],
                env=env, capture_output=True, text=True, timeout=300, cwd=str(home),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
            out = json.loads(next(l for l in proc.stdout.splitlines() if l.startswith("RESULT "))[7:])
        self.assertNotIn("PRIVATEKEYMATERIAL", json.dumps(out), "secret file content was exposed")
        for key, value in out.items():
            if key.startswith("read:"):
                self.assertIn("will not read", value, key)
            elif key.startswith("sendable:"):
                self.assertFalse(value[0], key)
            elif key.startswith("send:"):
                self.assertFalse(value[0], key)
                self.assertFalse(value[1], key)
                self.assertIn("Nothing was sent", value[2], key)
            elif key.startswith("open:"):
                self.assertFalse(value[0], key)


if __name__ == "__main__":
    unittest.main()
