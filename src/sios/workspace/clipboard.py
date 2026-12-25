"""Secret-safe 100% local clipboard history store (ADR 0072).

Invariants:
- 100% local atomic 0600 JSON store under $SIOS_HOME/workspace/clipboard.json.
- Sealed at rest via KeySealManager when enabled (authenticated stream encryption).
- Automatically excludes password managers, private browsing windows, Luhn-valid
  credit cards, PEM private keys, JWTs, API tokens, and password assignments.
- Never stores skipped secret text — only increments integer secrets_skipped_count.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from sios.core.atomic import read_json_with_recovery, write_atomic_json
from sios.paths import sios_home
from sios.security.key_sealing import KeySealManager

EXCLUDED_SOURCE_HINTS = (
    "keepass",
    "bitwarden",
    "1password",
    "lastpass",
    "dashlane",
    "enpass",
    "pass",
    "gnupg",
    "gpg",
    "incognito",
    "inprivate",
    "private browsing",
    "navigation privée",
    "приватный просмотр",
)

_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_API_TOKEN_RE = re.compile(
    r"(?:\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"
    r"|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
    r"|\b(?:sk|xai)-[A-Za-z0-9_-]{16,}\b"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bAIza[0-9A-Za-z_-]{30,}\b"
    r"|\bxox[baprs]-[A-Za-z0-9-]{12,}\b"
    r"|\bBearer\s+[A-Za-z0-9._-]{20,}\b)"
)
_PASSWORD_ASSIGN_RE = re.compile(
    r"(?i)(?:^|[\s;,&])(?:password|passwd|pwd|secret_key|api_secret|private_token)\s*[:=]\s*\S{4,}"
)
_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")


def _luhn_valid(digits: str) -> bool:
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    total = 0
    alt = False
    for ch in reversed(digits):
        n = ord(ch) - 48
        if alt:
            n *= 2
            if n > 9:
                n -= 9
        total += n
        alt = not alt
    return total % 10 == 0


def is_secret_text(text: str, *, source_app: str = "", window_title: str = "") -> tuple[bool, str]:
    """Return (True, reason) if the clipboard entry looks like a secret or came from a private/vault window."""
    src_meta = f"{source_app} {window_title}".lower()
    for hint in EXCLUDED_SOURCE_HINTS:
        if hint in src_meta:
            return True, f"excluded_source:{hint}"

    if not text or not text.strip():
        return False, ""

    if _PRIVATE_KEY_RE.search(text):
        return True, "private_key"
    if _JWT_RE.search(text):
        return True, "jwt_token"
    if _API_TOKEN_RE.search(text):
        return True, "api_token"
    if _PASSWORD_ASSIGN_RE.search(text):
        return True, "password_assignment"

    for m in _CARD_CANDIDATE_RE.finditer(text):
        digits = re.sub(r"[ -]", "", m.group(0))
        if _luhn_valid(digits):
            return True, "credit_card_luhn"

    return False, ""


def _xor_keystream(key: bytes, nonce: bytes, data: bytes) -> bytes:
    """Deterministic SHA-256 CTR keystream (paired with HMAC-SHA256 for authenticated encryption)."""
    out = bytearray(len(data))
    offset = 0
    counter = 0
    while offset < len(data):
        block = hashlib.sha256(key + nonce + counter.to_bytes(8, "big")).digest()
        take = min(len(block), len(data) - offset)
        for i in range(take):
            out[offset + i] = data[offset + i] ^ block[i]
        offset += take
        counter += 1
    return bytes(out)


def _encrypt_blob(key: bytes, plaintext: bytes) -> dict[str, str]:
    nonce = os.urandom(16)
    ct = _xor_keystream(key, nonce, plaintext)
    tag = hmac.new(key, nonce + ct, hashlib.sha256).digest()
    return {
        "alg": "sha256-ctr-hmac",
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ct": base64.b64encode(ct).decode("ascii"),
        "tag": base64.b64encode(tag).decode("ascii"),
    }


def _decrypt_blob(key: bytes, env: dict[str, str]) -> bytes | None:
    try:
        nonce = base64.b64decode(env["nonce"])
        ct = base64.b64decode(env["ct"])
        tag = base64.b64decode(env["tag"])
        expected = hmac.new(key, nonce + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            return None
        return _xor_keystream(key, nonce, ct)
    except Exception:
        return None


class ClipboardStore:
    """100% local, secret-safe, TTL-bounded, KeySealManager-backed clipboard history."""

    def __init__(
        self,
        *,
        base_dir: Path | None = None,
        ttl_hours: float = 24.0,
        max_items: int = 200,
        seal_at_rest: bool = True,
    ) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else sios_home()
        self.store_path = self.base_dir / "workspace" / "clipboard.json"
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self.ttl_hours = float(ttl_hours)
        self.max_items = max(1, int(max_items))
        self.seal_at_rest = bool(seal_at_rest)
        self._key_cache: bytes | None = None

    def _get_seal_key(self) -> bytes | None:
        if not self.seal_at_rest:
            return None
        if self._key_cache is not None:
            return self._key_cache
        try:
            mgr = KeySealManager(base_dir=self.base_dir)
            try:
                key = mgr.unseal_key("clipboard_store", purpose="clipboard")
            except Exception:
                key = os.urandom(32)
                mgr.seal_key("clipboard_store", key, purpose="clipboard")
            self._key_cache = key
            return key
        except Exception:
            return None

    def _load(self, *, now: float | None = None) -> dict[str, Any]:
        default = {"version": 1, "secrets_skipped_count": 0, "sealed": False, "items": []}
        raw, _ = read_json_with_recovery(self.store_path, default=default)
        if not isinstance(raw, dict):
            return dict(default)
        items: list[dict[str, Any]] = []
        if raw.get("sealed") and isinstance(raw.get("sealed_items"), dict):
            key = self._get_seal_key()
            if key is not None:
                pt = _decrypt_blob(key, raw["sealed_items"])
                if pt is not None:
                    try:
                        parsed = json.loads(pt.decode("utf-8"))
                        if isinstance(parsed, list):
                            items = parsed
                    except Exception:
                        items = []
        elif isinstance(raw.get("items"), list):
            items = list(raw["items"])

        ts_now = time.time() if now is None else float(now)
        ttl_s = max(0.0, self.ttl_hours * 3600.0)
        kept = [
            it
            for it in items
            if it.get("pinned") or (ts_now - float(it.get("created_at", 0.0))) <= ttl_s
        ]
        return {
            "version": 1,
            "secrets_skipped_count": int(raw.get("secrets_skipped_count", 0)),
            "sealed": bool(raw.get("sealed", False)),
            "items": kept[-self.max_items :],
        }

    def _save(self, state: dict[str, Any]) -> None:
        key = self._get_seal_key()
        payload: dict[str, Any] = {
            "version": 1,
            "secrets_skipped_count": int(state.get("secrets_skipped_count", 0)),
            "sealed": key is not None,
        }
        items = list(state.get("items", []))[-self.max_items :]
        if key is not None:
            payload["sealed_items"] = _encrypt_blob(key, json.dumps(items, ensure_ascii=False).encode("utf-8"))
            payload["item_count"] = len(items)
        else:
            payload["items"] = items
            payload["item_count"] = len(items)
        write_atomic_json(self.store_path, payload, mode=0o600, keep_backup=True)

    def record(
        self,
        text: str,
        *,
        source_app: str = "",
        window_title: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Record a clipboard entry if and only if it passes all secret-exclusion checks."""
        ts_now = time.time() if now is None else float(now)
        state = self._load(now=ts_now)
        is_sec, reason = is_secret_text(text, source_app=source_app, window_title=window_title)
        if is_sec:
            state["secrets_skipped_count"] = int(state.get("secrets_skipped_count", 0)) + 1
            self._save(state)
            return {
                "ok": True,
                "stored": False,
                "skipped_secret": True,
                "reason": reason,
                "secrets_skipped_count": state["secrets_skipped_count"],
            }

        clean = text.strip()
        if not clean:
            return {"ok": True, "stored": False, "skipped_secret": False, "reason": "empty"}

        # Deduplicate consecutive identical copy
        items: list[dict[str, Any]] = state["items"]
        if items and items[-1].get("text") == clean:
            items[-1]["created_at"] = ts_now
            self._save(state)
            return {"ok": True, "stored": True, "skipped_secret": False, "item": items[-1]}

        kind = "link" if re.search(r"https?://\S+", clean) else "text"
        entry = {
            "id": uuid.uuid4().hex[:10],
            "text": clean[:16_384],
            "kind": kind,
            "source_app": source_app[:80],
            "pinned": False,
            "created_at": ts_now,
        }
        items.append(entry)
        state["items"] = items[-self.max_items :]
        self._save(state)
        return {"ok": True, "stored": True, "skipped_secret": False, "item": entry}

    def list_items(self, *, limit: int = 20, now: float | None = None) -> list[dict[str, Any]]:
        state = self._load(now=now)
        return list(reversed(state["items"]))[: max(1, int(limit))]

    def search(self, query: str, *, limit: int = 10, now: float | None = None) -> list[dict[str, Any]]:
        """Natural-language EN/FR/RU clipboard search (supports link/lien/ссылка queries)."""
        state = self._load(now=now)
        q = (query or "").lower()
        want_link = any(w in q for w in ("link", "url", "lien", "ссылк", "http"))
        stop = {
            "what", "was", "that", "the", "i", "copied", "clipboard", "find", "my", "link", "url",
            "quel", "était", "ce", "lien", "copié", "presse-papiers", "trouve", "mon",
            "какая", "была", "ссылка", "скопировал", "буфер", "найди",
        }
        tokens = [t for t in re.findall(r"[\w./:-]+", q) if len(t) >= 2 and t not in stop]

        hits: list[dict[str, Any]] = []
        for it in reversed(state["items"]):
            low = str(it.get("text", "")).lower()
            if want_link and it.get("kind") == "link" and not tokens:
                hits.append(it)
            elif tokens and all(t in low for t in tokens):
                hits.append(it)
            elif want_link and it.get("kind") == "link" and any(t in low for t in tokens):
                hits.append(it)
            if len(hits) >= max(1, int(limit)):
                break
        return hits

    def pin_last(self, *, now: float | None = None) -> dict[str, Any]:
        state = self._load(now=now)
        if not state["items"]:
            return {"ok": False, "reason": "clipboard_empty"}
        state["items"][-1]["pinned"] = True
        self._save(state)
        return {"ok": True, "item": state["items"][-1]}

    def clear(self, *, include_pinned: bool = False, now: float | None = None) -> dict[str, Any]:
        state = self._load(now=now)
        before = len(state["items"])
        state["items"] = [] if include_pinned else [it for it in state["items"] if it.get("pinned")]
        self._save(state)
        return {"ok": True, "cleared": before - len(state["items"]), "remaining": len(state["items"])}

    def stats(self, *, now: float | None = None) -> dict[str, Any]:
        state = self._load(now=now)
        return {
            "item_count": len(state["items"]),
            "pinned_count": sum(1 for it in state["items"] if it.get("pinned")),
            "secrets_skipped_count": int(state.get("secrets_skipped_count", 0)),
            "sealed": bool(state.get("sealed", False)),
            "clipboard_local_only": True,
            "cloud_egress_bytes": 0,
        }
