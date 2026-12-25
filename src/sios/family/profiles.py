"""Family profiles on one PC (ADR 0062).

Isolation uses separate Unix users, not systemd-homed. homectl is not installed
on this system, and Unix users already give kernel-enforced home permissions
without a new daemon. Each profile owns a Unix account, a home, a personal
model directory, and a privacy receipt directory.

Switching requires a PIN or password. A speaker hint is stored only as a
convenience label and never authorizes a switch.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import pwd
import re
import secrets
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


def family_root(base_dir: Path | None = None) -> Path:
    if base_dir is not None:
        root = Path(base_dir)
    else:
        root = Path(os.environ.get("SIOS_HOME") or (Path.home() / ".sios"))
    path = root / "family"
    path.mkdir(parents=True, exist_ok=True)
    return path


SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
MAX_PIN_FAILURES = 5
LOCKOUT_SECONDS = 300


def _hash_secret(secret: str, salt: bytes) -> str:
    digest = hashlib.scrypt(
        secret.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=32,
    )
    return "scrypt$" + digest.hex()


def generate_pin() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def _slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]", "", name.lower())
    if not slug:
        raise ValueError("Profile name needs letters or digits")
    return slug[:20]


@dataclass
class Profile:
    name: str
    unix_user: str
    role: str  # owner | member | kid | guest
    home: str
    pin_salt: str
    pin_hash: str
    age: int | None = None
    speaker_hint: str = ""
    screen_time_minutes: int | None = None
    created_at: float = field(default_factory=time.time)
    failed_attempts: int = 0
    locked_until: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class FamilyStore:
    def __init__(self, base_dir: Path | None = None, *, create_unix_users: bool = True) -> None:
        self.root = family_root(base_dir)
        self.path = self.root / "profiles.json"
        self.create_unix_users = create_unix_users
        self.active_path = self.root / "active.json"

    def _load(self) -> dict[str, Any]:
        from sios.core.atomic import read_json_with_recovery

        data, _ = read_json_with_recovery(self.path, default={"profiles": {}, "pending_switch": None})
        return data if isinstance(data, dict) else {"profiles": {}, "pending_switch": None}

    def _save(self, data: dict[str, Any]) -> None:
        from sios.core.atomic import write_atomic_json

        write_atomic_json(self.path, data, keep_backup=True, mode=0o600)

    def list_profiles(self) -> list[Profile]:
        return [Profile(**v) for v in self._load().get("profiles", {}).values()]

    def get(self, name: str) -> Profile | None:
        raw = self._load().get("profiles", {}).get(name.lower())
        return Profile(**raw) if raw else None

    def _ensure_unix_user(self, unix_user: str) -> str:
        try:
            return pwd.getpwnam(unix_user).pw_dir
        except KeyError:
            pass
        if not self.create_unix_users:
            home = self.root / "homes" / unix_user
            home.mkdir(parents=True, exist_ok=True)
            return str(home)
        proc = subprocess.run(
            ["sudo", "-n", "useradd", "-m", "-s", "/usr/sbin/nologin", unix_user],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 and "already exists" not in (proc.stderr or ""):
            raise RuntimeError((proc.stderr or proc.stdout or "useradd failed").strip())
        return pwd.getpwnam(unix_user).pw_dir

    def add_profile(
        self,
        name: str,
        pin: str,
        *,
        role: str = "member",
        age: int | None = None,
        speaker_hint: str = "",
    ) -> Profile:
        if not pin or len(pin) < 4:
            raise ValueError("PIN or password must be at least 4 characters")
        if role not in {"owner", "member", "kid", "guest"}:
            raise ValueError("Unknown role")
        key = name.strip().lower()
        data = self._load()
        if key in data.get("profiles", {}):
            raise ValueError(f"{name} already has a profile")
        unix_user = "sios-" + _slug(name)
        home = self._ensure_unix_user(unix_user)
        salt = secrets.token_bytes(16)
        profile = Profile(
            name=name.strip(),
            unix_user=unix_user,
            role=role,
            home=home,
            pin_salt=salt.hex(),
            pin_hash=_hash_secret(pin, salt),
            age=age,
            speaker_hint=speaker_hint,
            screen_time_minutes=60 if role == "kid" else None,
        )
        data.setdefault("profiles", {})[key] = profile.to_dict()
        self._save(data)
        self._prepare_private_dirs(profile)
        return profile

    def _prepare_private_dirs(self, profile: Profile) -> None:
        home = Path(profile.home)
        for sub in ("Documents", ".sios/personal", ".sios/privacy"):
            target = home / sub
            if self.create_unix_users and profile.unix_user.startswith("sios-"):
                subprocess.run(["sudo", "-n", "mkdir", "-p", str(target)], check=False, capture_output=True)
                subprocess.run(["sudo", "-n", "chown", "-R", f"{profile.unix_user}:{profile.unix_user}", str(home)], check=False, capture_output=True)
                subprocess.run(["sudo", "-n", "chmod", "700", str(home)], check=False, capture_output=True)
            else:
                target.mkdir(parents=True, exist_ok=True)
                os.chmod(home, 0o700)

    def verify_pin(self, name: str, pin: str) -> bool:
        profile = self.get(name)
        if profile is None:
            return False
        salt = bytes.fromhex(profile.pin_salt)
        stored = profile.pin_hash
        if stored.startswith("scrypt$"):
            return hmac.compare_digest(stored, _hash_secret(pin, salt))
        legacy = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, 120_000).hex()
        return hmac.compare_digest(stored, legacy)

    def set_pin(self, name: str, pin: str) -> dict[str, Any]:
        if not pin or len(pin) < 4:
            return {"ok": False, "message": "PIN or password must be at least 4 characters"}
        data = self._load()
        key = name.strip().lower()
        prof = data.get("profiles", {}).get(key)
        if prof is None:
            return {"ok": False, "message": f"No profile named {name}."}
        salt = secrets.token_bytes(16)
        prof["pin_salt"] = salt.hex()
        prof["pin_hash"] = _hash_secret(pin, salt)
        prof["failed_attempts"] = 0
        prof["locked_until"] = 0.0
        self._save(data)
        return {"ok": True, "message": f"PIN updated for {prof['name']}."}

    def request_switch(self, name: str, *, speaker_hint: str = "") -> dict[str, Any]:
        profile = self.get(name)
        if profile is None:
            return {"ok": False, "needs_pin": False, "message": f"I don't have a profile for {name}."}
        data = self._load()
        data["pending_switch"] = {"name": profile.name, "speaker_hint": speaker_hint, "at": time.time()}
        self._save(data)
        hint = ""
        if speaker_hint:
            hint = " A voice hint is only a convenience and does not unlock the profile."
        return {
            "ok": True,
            "needs_pin": True,
            "message": f"To switch to {profile.name}, enter the PIN or password.{hint}",
        }

    def confirm_switch(self, pin: str) -> dict[str, Any]:
        data = self._load()
        pending = data.get("pending_switch")
        if not pending:
            return {"ok": False, "message": "No profile switch is waiting for a PIN."}
        name = str(pending["name"])
        key = name.lower()
        prof = data.get("profiles", {}).get(key) or {}
        now = time.time()
        if float(prof.get("locked_until") or 0) > now:
            wait = int(float(prof["locked_until"]) - now)
            return {"ok": False, "locked": True, "message": f"Too many wrong PINs. Try again in {wait} seconds."}
        if not self.verify_pin(name, pin):
            failures = int(prof.get("failed_attempts") or 0) + 1
            prof["failed_attempts"] = failures
            locked = False
            if failures >= MAX_PIN_FAILURES:
                prof["locked_until"] = now + LOCKOUT_SECONDS
                prof["failed_attempts"] = 0
                locked = True
            data["profiles"][key] = prof
            self._save(data)
            if locked:
                return {"ok": False, "locked": True, "message": "Too many wrong PINs. This profile is locked for 5 minutes."}
            return {"ok": False, "message": "That PIN was not accepted. The profile did not change."}
        profile = self.get(name)
        assert profile is not None
        prof["failed_attempts"] = 0
        prof["locked_until"] = 0.0
        data["profiles"][key] = prof
        from sios.core.atomic import write_atomic_json as _waj
        _waj(self.active_path, {"name": profile.name, "unix_user": profile.unix_user, "role": profile.role}, keep_backup=True)
        data["pending_switch"] = None
        self._save(data)
        result = {"ok": True, "message": f"Switched to {profile.name}.", "profile": profile.name, "unix_user": profile.unix_user}
        if self.create_unix_users or os.environ.get("SIOS_FAMILY_SESSION") == "1":
            try:
                from sios.family.session import SessionManager

                session = SessionManager(self.root.parent).activate(profile.name, self)
                result["session"] = session
                if session.get("session_uid") == session.get("expected_uid"):
                    result["message"] = f"Switched to {profile.name}. Their session is running as {profile.unix_user}."
            except Exception as exc:
                result["session_error"] = str(exc)
        return result

    def active(self) -> dict[str, Any] | None:
        if not self.active_path.is_file():
            return None
        return json.loads(self.active_path.read_text(encoding="utf-8"))

    def profile_paths(self, name: str) -> dict[str, str]:
        profile = self.get(name)
        if profile is None:
            raise KeyError(name)
        home = Path(profile.home)
        return {
            "home": str(home),
            "files": str(home / "Documents"),
            "personal_model": str(home / ".sios" / "personal"),
            "privacy_receipt": str(home / ".sios" / "privacy"),
            "usual": str(home / ".sios" / "personal" / "profile.json"),
        }
