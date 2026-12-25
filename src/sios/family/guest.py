"""Guest mode: fresh Unix account, wiped on exit (ADR 0062)."""

from __future__ import annotations

import json
import os
import pwd
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from sios.family.profiles import family_root


class GuestSession:
    def __init__(self, base_dir: Path | None = None, *, create_unix_users: bool = True) -> None:
        self.root = family_root(base_dir)
        self.state = self.root / "guest.json"
        self.create_unix_users = create_unix_users

    def start(self) -> dict[str, Any]:
        if self.state.is_file():
            self.end()
        unix_user = "sios-guest"
        if self.create_unix_users:
            subprocess.run(["sudo", "-n", "userdel", "-r", unix_user], capture_output=True, check=False)
            proc = subprocess.run(
                ["sudo", "-n", "useradd", "-m", "-s", "/usr/sbin/nologin", unix_user],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or "could not create guest user").strip())
            home = pwd.getpwnam(unix_user).pw_dir
            subprocess.run(["sudo", "-n", "chmod", "700", home], check=False, capture_output=True)
        else:
            home_path = self.root / "guest-home"
            if home_path.exists():
                shutil.rmtree(home_path)
            home_path.mkdir(parents=True)
            home = str(home_path)
            unix_user = "guest-local"
        info = {"unix_user": unix_user, "home": home, "started_at": time.time(), "fresh": True}
        self.state.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
        return info

    def end(self) -> dict[str, Any]:
        if not self.state.is_file():
            return {"ok": True, "wiped": True, "message": "No guest session was open."}
        info = json.loads(self.state.read_text(encoding="utf-8"))
        home = Path(info["home"])
        unix_user = str(info["unix_user"])
        if self.create_unix_users and unix_user == "sios-guest":
            subprocess.run(["sudo", "-n", "pkill", "-u", unix_user], capture_output=True, check=False)
            for folder in ("/tmp", "/var/tmp", "/dev/shm"):
                subprocess.run(
                    ["sudo", "-n", "find", folder, "-xdev", "-user", unix_user, "-delete"],
                    capture_output=True,
                    check=False,
                )
            subprocess.run(["sudo", "-n", "userdel", "-r", unix_user], capture_output=True, check=False)
            if home.exists():
                subprocess.run(["sudo", "-n", "rm", "-rf", str(home)], check=False, capture_output=True)
        elif home.exists():
            shutil.rmtree(home)
        self.state.unlink(missing_ok=True)
        survives = home.exists()
        leftovers = []
        if self.create_unix_users and unix_user == "sios-guest":
            for folder in ("/tmp", "/var/tmp", "/dev/shm"):
                found = subprocess.run(
                    ["sudo", "-n", "find", folder, "-xdev", "-user", unix_user],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                leftovers.extend([line for line in found.stdout.splitlines() if line.strip()])
        user_left = False
        try:
            pwd.getpwnam(unix_user)
            user_left = unix_user == "sios-guest"
        except KeyError:
            user_left = False
        wiped = not survives and not user_left and not leftovers
        return {
            "ok": wiped,
            "wiped": wiped,
            "home_exists": survives,
            "user_exists": user_left,
            "leftovers": leftovers,
            "message": "Guest session wiped. Nothing from it remains." if wiped else "Guest cleanup did not finish.",
        }
