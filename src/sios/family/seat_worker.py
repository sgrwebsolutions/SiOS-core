"""Per-user seat worker process for family profile switching (ADR 0062)."""

from __future__ import annotations

import json
import os
import pwd
import socket
import subprocess
import sys
from pathlib import Path


def run_worker(sock_path: str, home_dir: str) -> None:
    home = Path(home_dir)
    if os.path.exists(sock_path):
        os.unlink(sock_path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    os.chmod(sock_path, 0o600)
    srv.listen(8)
    while True:
        conn, _ = srv.accept()
        with conn:
            data = b""
            while not data.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
            try:
                req = json.loads(data.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                req = {}
            op = req.get("op")
            uid = os.getuid()
            user = str(uid)
            try:
                user = pwd.getpwuid(uid).pw_name
            except KeyError:
                pass
            if op == "status":
                reply = {"ok": True, "uid": uid, "user": user, "pid": os.getpid(), "home": str(home)}
            elif op == "shell":
                proc = subprocess.run(["/bin/sh", "-c", "id -u; id -un"], capture_output=True, text=True, check=False)
                reply = {"ok": proc.returncode == 0, "uid": uid, "user": user, "stdout": proc.stdout}
            elif op == "write_file":
                target = home / "Documents" / str(req.get("name") or "note.txt")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(req.get("text") or ""), encoding="utf-8")
                st = target.stat()
                reply = {"ok": True, "path": str(target), "owner_uid": st.st_uid, "uid": uid}
            elif op == "personal_model":
                target = home / ".sios" / "personal" / "profile.json"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps({"usual": req.get("text") or "", "uid": uid}) + "\n", encoding="utf-8")
                reply = {"ok": True, "path": str(target), "owner_uid": target.stat().st_uid, "uid": uid}
            elif op == "app":
                proc = subprocess.run(["/usr/bin/python3", "-c", "import os; print(os.getuid())"], capture_output=True, text=True, check=False)
                reply = {"ok": proc.returncode == 0, "app_uid": int(proc.stdout.strip() or -1), "uid": uid, "user": user}
            else:
                reply = {"ok": False, "error": "unknown op"}
            conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))


if __name__ == "__main__":
    run_worker(sys.argv[1], sys.argv[2])
