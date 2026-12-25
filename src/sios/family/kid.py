"""Kid profile defaults, parent approval, and screen time (ADR 0062)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from sios.family.profiles import FamilyStore, family_root
from sios.phone.pairing import ApprovalQueue

KID_DEFAULTS = {
    "safe_browsing_dns": True,
    "install_requires_parent": True,
    "purchase_requires_parent": True,
    "screen_time_minutes": 60,
    "secret_monitoring": False,
    "transparent_to_child": True,
}


def kid_defaults(age: int | None) -> dict[str, Any]:
    defaults = dict(KID_DEFAULTS)
    if age is not None and age >= 13:
        defaults["screen_time_minutes"] = 120
    return defaults


class KidControls:
    def __init__(self, base_dir: Path | None = None) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else None
        self.root = family_root(base_dir)
        self.usage_path = self.root / "screen_time.json"
        self.family = FamilyStore(base_dir, create_unix_users=False)
        self.approvals = ApprovalQueue(base_dir)

    def request_parent_approval(self, child: str, kind: str, detail: str) -> dict[str, Any]:
        if kind not in {"install", "purchase"}:
            raise ValueError("kind must be install or purchase")
        item = self.approvals.request_approval(
            f"{child} asks to {kind}",
            detail,
            risk="high",
        )
        parent = "your dad"
        return {
            "ok": True,
            "approval_id": item["id"],
            "status": item["status"],
            "child_message": f"I asked {parent}. I'll tell you when they answer.",
            "transparent": True,
            "secret_monitoring": False,
        }

    def set_screen_time(self, child: str, minutes: int) -> dict[str, Any]:
        minutes = max(0, int(minutes))
        data = self.family._load()
        key = child.lower()
        prof = data.get("profiles", {}).get(key)
        if prof is None:
            return {"ok": False, "message": f"No profile named {child}."}
        prof["screen_time_minutes"] = minutes
        self.family._save(data)
        return {"ok": True, "message": f"{prof['name']} can use this PC for {minutes} minutes.", "minutes": minutes}

    def record_usage(self, child: str, minutes: int) -> None:
        usage = {}
        if self.usage_path.is_file():
            usage = json.loads(self.usage_path.read_text(encoding="utf-8"))
        usage[child.lower()] = int(usage.get(child.lower(), 0)) + int(minutes)
        self.usage_path.write_text(json.dumps(usage, indent=2) + "\n", encoding="utf-8")

    def screen_time_status(self, child: str) -> dict[str, Any]:
        profile = self.family.get(child)
        if profile is None:
            return {"ok": False, "message": f"No profile named {child}."}
        usage = {}
        if self.usage_path.is_file():
            usage = json.loads(self.usage_path.read_text(encoding="utf-8"))
        used = int(usage.get(child.lower(), 0))
        limit = profile.screen_time_minutes
        remaining = None if limit is None else max(0, int(limit) - used)
        blocked = limit is not None and used >= int(limit)
        return {
            "ok": True,
            "used": used,
            "limit": limit,
            "remaining": remaining,
            "blocked": blocked,
            "message": (
                f"{profile.name} has used {used} minutes."
                + (f" {remaining} minutes left." if remaining is not None else "")
                + (" Screen time is finished for today." if blocked else "")
            ),
        }
