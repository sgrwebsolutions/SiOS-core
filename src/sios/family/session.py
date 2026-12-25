"""Per-user seat sessions for real profile switching (ADR 0062).

systemd is not PID 1 on this machine (systemctl reports offline), so a
systemd --user instance or a display-manager seat switch is not available.
Each profile instead gets a dedicated seat process started with sudo -u, so
the session, its shell, files, apps and personal model run under that UID.
The previous seat is locked with SIGSTOP.
"""

from __future__ import annotations

import json
import os
import pwd
import signal
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

from sios.family.profiles import FamilyStore, family_root


WORKER = r'''
import json, os, socket, sys
from pathlib import Path

sock_path = sys.argv[1]
home = Path(sys.argv[2])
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
        user = pwd_name = str(uid)
        try:
            import pwd
            user = pwd.getpwuid(uid).pw_name
        except Exception:
            pass
        if op == "status":
            reply = {"ok": True, "uid": uid, "user": user, "pid": os.getpid(), "home": str(home)}
        elif op == "shell":
            import subprocess
            proc = subprocess.run(["/bin/sh", "-c", "id -u; id -un"], capture_output=True, text=True)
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
            import subprocess
            proc = subprocess.run(["/usr/bin/python3", "-c", "import os; print(os.getuid())"], capture_output=True, text=True)
            reply = {"ok": proc.returncode == 0, "app_uid": int(proc.stdout.strip() or -1), "uid": uid, "user": user}
        else:
            reply = {"ok": False, "error": "unknown op"}
        conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))
'''


class SessionManager:
    def __init__(self, base_dir: Path | None = None) -> None:
        self.root = family_root(base_dir)
        self.state_path = self.root / "sessions.json"
        self.sock_dir = Path("/tmp/sios-sessions")
        self.sock_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.sock_dir, 0o1777)

    def _load(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {"sessions": {}, "active": None}
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def _save(self, data: dict[str, Any]) -> None:
        self.state_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def _sock(self, unix_user: str) -> Path:
        return self.sock_dir / f"{unix_user}.sock"

    def _alive(self, pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def _proc_state(self, pid: int) -> str:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except OSError:
            return ""
        # state is the field after the command in parentheses
        return stat.rsplit(")", 1)[1].split()[0]

    def _proc_uid(self, pid: int) -> int | None:
        try:
            for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
                if line.startswith("Uid:"):
                    return int(line.split()[1])
        except OSError:
            return None
        return None

    def ensure_session(self, unix_user: str, home: str) -> dict[str, Any]:
        data = self._load()
        existing = data.get("sessions", {}).get(unix_user)
        if existing and self._alive(int(existing["pid"])):
            return existing
        sock = self._sock(unix_user)
        if sock.exists():
            sock.unlink()
        proc = subprocess.Popen(
            ["sudo", "-n", "-u", unix_user, "python3", "-c", WORKER, str(sock), home],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        deadline = time.time() + 5
        while time.time() < deadline and not sock.exists():
            if proc.poll() is not None:
                err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                raise RuntimeError(f"session for {unix_user} failed: {err}")
            time.sleep(0.05)
        if not sock.exists():
            raise RuntimeError(f"session socket for {unix_user} did not appear")
        # The python child is under sudo; find the real worker pid by socket owner via pgrep
        pid = proc.pid
        found = subprocess.run(["pgrep", "-u", unix_user, "-f", str(sock)], capture_output=True, text=True, check=False)
        pids = [int(x) for x in found.stdout.split() if x.strip().isdigit()]
        if pids:
            pid = pids[0]
        info = {"unix_user": unix_user, "home": home, "pid": pid, "launcher_pid": proc.pid, "socket": str(sock), "locked": False}
        data.setdefault("sessions", {})[unix_user] = info
        self._save(data)
        return info

    def call(self, unix_user: str, payload: dict[str, Any]) -> dict[str, Any]:
        sock = self._sock(unix_user)
        helper = r'''
import json, socket, sys
sock_path = sys.argv[1]
payload = sys.stdin.read()
client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
client.settimeout(5)
client.connect(sock_path)
client.sendall((payload.strip() + "\n").encode())
data = b""
while not data.endswith(b"\n"):
    chunk = client.recv(65536)
    if not chunk:
        break
    data += chunk
client.close()
sys.stdout.write(data.decode())
'''
        proc = subprocess.run(
            ["sudo", "-n", "python3", "-c", helper, str(sock)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or "session call failed").strip())
        return json.loads(proc.stdout)

    def lock(self, unix_user: str) -> dict[str, Any]:
        data = self._load()
        info = data.get("sessions", {}).get(unix_user)
        if not info:
            return {"ok": False, "locked": False}
        pid = int(info["pid"])
        subprocess.run(["sudo", "-n", "kill", "-STOP", str(pid)], check=False, capture_output=True)
        time.sleep(0.05)
        state = self._proc_state(pid)
        info["locked"] = state in {"T", "t"}
        info["proc_state"] = state
        data["sessions"][unix_user] = info
        self._save(data)
        return {"ok": info["locked"], "locked": info["locked"], "pid": pid, "proc_state": state, "uid": self._proc_uid(pid)}

    def unlock(self, unix_user: str) -> None:
        data = self._load()
        info = data.get("sessions", {}).get(unix_user)
        if not info:
            return
        subprocess.run(["sudo", "-n", "kill", "-CONT", str(info["pid"])], check=False, capture_output=True)
        info["locked"] = False
        data["sessions"][unix_user] = info
        self._save(data)

    def activate(self, name: str, store: FamilyStore | None = None) -> dict[str, Any]:
        store = store or FamilyStore(create_unix_users=True)
        profile = store.get(name)
        if profile is None:
            return {"ok": False, "message": f"No profile named {name}."}
        try:
            pwd.getpwnam(profile.unix_user)
        except KeyError:
            subprocess.run(
                ["sudo", "-n", "useradd", "-m", "-s", "/usr/sbin/nologin", profile.unix_user],
                capture_output=True,
                check=False,
            )
            home = pwd.getpwnam(profile.unix_user).pw_dir
            subprocess.run(["sudo", "-n", "chmod", "700", home], check=False, capture_output=True)
            data_profiles = store._load()
            raw = data_profiles.get("profiles", {}).get(profile.name.lower())
            if raw is not None:
                raw["home"] = home
                store._save(data_profiles)
            profile = store.get(name)
            assert profile is not None
        data = self._load()
        previous = data.get("active")
        session = self.ensure_session(profile.unix_user, profile.home)
        self.unlock(profile.unix_user)
        locked_previous = None
        if previous and previous != profile.unix_user:
            locked_previous = self.lock(previous)
        data = self._load()
        data["active"] = profile.unix_user
        self._save(data)
        status = self.call(profile.unix_user, {"op": "status"})
        dns = None
        if profile.role == "kid":
            try:
                from sios.family.kidnet import apply_kid_filter, ensure_filter_process

                kid_uids = []
                for item in store.list_profiles():
                    if item.role == "kid":
                        try:
                            kid_uids.append(pwd.getpwnam(item.unix_user).pw_uid)
                        except KeyError:
                            pass
                ensure_filter_process()
                dns = apply_kid_filter(kid_uids)
            except Exception as exc:
                dns = {"ok": False, "error": str(exc)}
        return {
            "ok": True,
            "profile": profile.name,
            "unix_user": profile.unix_user,
            "session_uid": status.get("uid"),
            "session_user": status.get("user"),
            "expected_uid": pwd.getpwnam(profile.unix_user).pw_uid,
            "previous": previous,
            "previous_locked": locked_previous,
            "session": session,
            "kid_dns": dns,
        }

    def stop_all(self) -> None:
        data = self._load()
        for info in data.get("sessions", {}).values():
            for pid in {int(info.get("pid") or 0), int(info.get("launcher_pid") or 0)}:
                if pid:
                    subprocess.run(["sudo", "-n", "kill", "-CONT", str(pid)], check=False, capture_output=True)
                    subprocess.run(["sudo", "-n", "kill", "-TERM", str(pid)], check=False, capture_output=True)
        data["sessions"] = {}
        data["active"] = None
        self._save(data)
