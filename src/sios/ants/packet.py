"""Hive packet format: small, signed, content-addressed improvement messages.

A packet is canonical JSON::

    {
      "v": 1,
      "type": "improvement" | "verification" | "bulletin" | "delete",
      "author": "<public key hex>",
      "author_id": "<16 hex chars>",
      "alg": "ed25519",
      "tier": "weak" | "mid" | "strong",
      "time": "<ISO day, coarse on purpose>",
      "body": {...},
      "sig": "<hex signature over everything above>"
    }

The packet id is the SHA-256 of the whole signed packet, so any change
changes the id (content addressing).
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import PurePosixPath
from typing import Any

from sios.ants import TIERS
from sios.ants.signing import Signer, verify_signature

FORMAT_VERSION = 1
PACKET_TYPES = ("improvement", "verification", "bulletin", "delete", "recipe", "applied", "model_fit", "goal_recipe", "cosign")
IMPROVEMENT_KINDS = ("skill", "prompt", "recipe", "lab")
MAX_PACKET_BYTES = 256 * 1024
MAX_FILES = 10

# Hive packets may only touch skills/prompts/recipes: the improvement
# allowlist (lab/ and skills/). Everything else is refused before any test.
HIVE_ALLOWED_PREFIXES = ("src/sios/lab/", "src/sios/skills/")
HIVE_ALLOWED_SUFFIXES = (".py", ".md", ".txt", ".json")

_HEX = re.compile(r"^[0-9a-f]+$")


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def packet_id(packet: dict[str, Any]) -> str:
    return sha256_hex(canonical(packet))


def _unsigned(packet: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in packet.items() if k != "sig"}


def make_packet(
    signer: Signer,
    ptype: str,
    tier: str,
    body: dict[str, Any],
    day: str | None = None,
    tier_proof: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if ptype not in PACKET_TYPES:
        raise ValueError(f"unknown packet type {ptype}")
    if tier not in TIERS:
        raise ValueError(f"unknown hardware class {tier}")
    packet = {
        "v": FORMAT_VERSION,
        "type": ptype,
        "author": signer.public,
        "author_id": signer.node_id,
        "alg": signer.alg,
        "tier": tier,
        # Day precision only: exact timestamps are a fingerprint.
        "time": day or date.today().isoformat(),
        "body": body,
    }
    if tier_proof is not None:
        packet["tier_proof"] = tier_proof
    packet["sig"] = signer.sign(canonical(packet))
    return packet


def check_signature(packet: dict[str, Any]) -> tuple[bool, str]:
    if not isinstance(packet, dict):
        return False, "packet is not an object"
    for key in ("v", "type", "author", "author_id", "alg", "tier", "time", "body", "sig"):
        if key not in packet:
            return False, f"packet is missing '{key}'"
    if packet["v"] != FORMAT_VERSION:
        return False, "unsupported packet version"
    if packet["type"] not in PACKET_TYPES:
        return False, "unknown packet type"
    if packet["tier"] not in TIERS:
        return False, "unknown hardware class"
    if not isinstance(packet["body"], dict):
        return False, "packet body is not an object"
    author = str(packet["author"])
    if hashlib.sha256(author.encode()).hexdigest()[:16] != packet["author_id"]:
        return False, "author id does not match the public key"
    if len(canonical(packet)) > MAX_PACKET_BYTES:
        return False, "packet is too large"
    if not verify_signature(author, canonical(_unsigned(packet)), str(packet["sig"]), str(packet["alg"])):
        return False, "bad signature"
    if "tier_proof" in packet:
        from sios.ants.tierproof import check_plausible

        ok_tp, why_tp = check_plausible(str(packet["tier"]), packet["tier_proof"])
        if not ok_tp:
            return False, why_tp
    return True, ""


def path_problem(relative: Any) -> str | None:
    """Why a packet file path is not allowed, or None if it is fine."""
    if not isinstance(relative, str) or not relative:
        return "file path is empty or not text"
    if "\\" in relative or relative.startswith("/") or ":" in relative:
        return f"{relative!r} is not a plain relative path"
    parts = PurePosixPath(relative).parts
    if ".." in parts or "." in parts or any(p.startswith(".") for p in parts):
        return f"{relative!r} is not a safe relative path"
    if not relative.startswith(HIVE_ALLOWED_PREFIXES):
        return f"{relative} is outside the Hive scope (skills/prompts/recipes only)"
    if not relative.endswith(HIVE_ALLOWED_SUFFIXES):
        return f"{relative} has a file type the Hive does not share"
    return None


def check_improvement_body(body: dict[str, Any]) -> tuple[bool, str]:
    if body.get("kind") not in IMPROVEMENT_KINDS:
        return False, "improvement kind must be skill, prompt, recipe or lab"
    files = body.get("files")
    if not isinstance(files, dict) or not files:
        return False, "improvement has no files"
    if len(files) > MAX_FILES:
        return False, "improvement touches too many files"
    for relative, content in files.items():
        problem = path_problem(relative)
        if problem:
            return False, problem
        if not isinstance(content, str):
            return False, f"{relative}: content is not text"
    if not isinstance(body.get("title", ""), str):
        return False, "title is not text"
    return True, ""


def check_core_release(release: dict[str, Any], maintainers: list[str], threshold: int) -> tuple[bool, str]:
    """Stub for k-of-n multi-maintainer signed core releases.

    Hive packets can never change the core. A core change would need at
    least `threshold` distinct maintainer signatures over the release hash.
    v0 ships with no maintainer keys, so every core release is refused.
    """
    if not maintainers or threshold <= 0:
        return False, "core releases need a multi-maintainer signed release (not enabled in Hive v0)"
    message = canonical({k: v for k, v in release.items() if k != "signatures"})
    good = set()
    for sig in release.get("signatures") or []:
        pub = str(sig.get("author", ""))
        if pub in maintainers and verify_signature(pub, message, str(sig.get("sig", "")), str(sig.get("alg", "ed25519"))):
            good.add(pub)
    if len(good) < threshold:
        return False, f"core release has {len(good)} valid maintainer signatures, needs {threshold}"
    return True, ""
