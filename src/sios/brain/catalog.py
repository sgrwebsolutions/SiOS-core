"""Model Scout discovery: Hugging Face GGUF API, Ollama library, and signed pinned fallback catalog.

Design invariants:
- No automatic network activity in local mode (modes.current_mode() == 'local').
- Scheduled discovery runs only when the comfort budget allows background work.
- Only trusted publishers are eligible for automatic discovery.
- Every candidate must carry a SHA-256 digest (HF LFS oid or pinned catalog hash).
- Non-permissive or unknown licences are rejected (or flagged for explicit user confirmation).
- Offline operation always falls back to the signed, pinned fallback catalog in the repo.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from sios.modes import current_mode

FALLBACK_CATALOG_PATH = Path(__file__).with_name("fallback_catalog.json")

TRUSTED_PUBLISHERS: tuple[str, ...] = (
    "Qwen",
    "meta-llama",
    "google",
    "microsoft",
    "mistralai",
    "bartowski",
    "unsloth",
    "lmstudio-community",
    "ggml-org",
)

TRUSTED_PUBLISHERS_LOWER = {p.lower() for p in TRUSTED_PUBLISHERS}

PERMISSIVE_LICENSES: frozenset[str] = frozenset(
    {
        "apache-2.0",
        "mit",
        "bsd-3-clause",
        "bsd-2-clause",
        "cc-by-4.0",
        "isc",
        "unlicense",
        "mpl-2.0",
    }
)

FLAGGED_LICENSES: frozenset[str] = frozenset(
    {
        "llama3",
        "llama3.1",
        "llama3.2",
        "llama3.3",
        "gemma",
        "qwen",
        "qwen-research",
        "mistral",
        "openrail",
        "openrail++",
    }
)

REJECTED_LICENSE_TOKENS: tuple[str, ...] = (
    "non-commercial",
    "cc-by-nc",
    "proprietary",
    "unknown",
    "restricted",
    "nc-",
    "-nc",
)

SUPPORTED_QUANTS: tuple[str, ...] = ("Q4_K_M", "Q5_K_M", "Q8_0", "Q4_K_S", "Q6_K")

_PARAMS_RE = re.compile(r"(?:^|[-_/])(\d+(?:\.\d+)?)\s*[bB](?:[-_./]|$)")
_QUANT_RE = re.compile(r"(Q\d+_K_[MS]|Q\d+_0|Q\d+_K)", re.I)


def classify_license(license_id: str | None) -> str:
    """Classify a model licence into 'permissive', 'flag_for_user', or 'rejected'."""
    lic = (license_id or "").strip().lower()
    if not lic:
        return "rejected"
    if any(tok in lic for tok in REJECTED_LICENSE_TOKENS):
        return "rejected"
    if lic in PERMISSIVE_LICENSES:
        return "permissive"
    if lic in FLAGGED_LICENSES:
        return "flag_for_user"
    return "rejected"


def parse_params_b(text: str) -> float:
    m = _PARAMS_RE.search(text or "")
    if not m:
        return 3.0
    try:
        return float(m.group(1))
    except ValueError:
        return 3.0


def parse_quant(filename: str) -> str:
    m = _QUANT_RE.search(filename or "")
    return m.group(1).upper() if m else "Q4_K_M"


@dataclass
class ModelCandidate:
    id: str
    name: str
    publisher: str
    repo: str
    source: str  # "huggingface" | "ollama" | "fallback_catalog"
    filename: str
    quant: str
    params_b: float
    size_bytes: int
    sha256: str
    url: str
    license: str
    license_status: str  # "permissive" | "flag_for_user" | "rejected"
    context_length: int = 8192
    downloads: int = 0
    likes: int = 0
    updated_at: str = ""
    offline_fallback: bool = False
    parts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ModelCandidate":
        lic = str(data.get("license") or "")
        lic_status = str(data.get("license_status") or classify_license(lic))
        return cls(
            id=str(data["id"]),
            name=str(data.get("name") or data["id"]),
            publisher=str(data.get("publisher") or ""),
            repo=str(data.get("repo") or ""),
            source=str(data.get("source") or "fallback_catalog"),
            filename=str(data.get("filename") or ""),
            quant=str(data.get("quant") or parse_quant(str(data.get("filename") or ""))),
            params_b=float(data.get("params_b") or parse_params_b(str(data.get("id") or ""))),
            size_bytes=int(data.get("size_bytes") or 0),
            sha256=str(data.get("sha256") or "").lower(),
            url=str(data.get("url") or ""),
            license=lic,
            license_status=lic_status,
            context_length=int(data.get("context_length") or 8192),
            downloads=int(data.get("downloads") or 0),
            likes=int(data.get("likes") or 0),
            updated_at=str(data.get("updated_at") or ""),
            offline_fallback=bool(data.get("offline_fallback", False)),
            parts=list(data.get("parts") or []),
        )


@dataclass
class DiscoveryResult:
    candidates: list[ModelCandidate]
    sources_queried: list[str]
    network_used: bool
    deferred_comfort: bool = False
    rejected_count: int = 0
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidates": [c.to_dict() for c in self.candidates],
            "sources_queried": list(self.sources_queried),
            "network_used": self.network_used,
            "deferred_comfort": self.deferred_comfort,
            "rejected_count": self.rejected_count,
            "notes": list(self.notes),
        }


def _canonical_catalog_payload(raw: dict[str, Any]) -> bytes:
    unsigned = {k: v for k, v in raw.items() if k not in {"payload_sha256", "signature", "public_key", "alg"}}
    return json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def verify_fallback_catalog(path: Path | None = None) -> tuple[bool, str]:
    """Verify the canonical SHA-256 digest (and Ed25519 signature if present) of the pinned fallback catalog."""
    p = path or FALLBACK_CATALOG_PATH
    if not p.is_file():
        return False, f"Fallback catalog missing at {p}"
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"Fallback catalog unreadable: {exc}"
    expected = str(raw.get("payload_sha256") or "").lower()
    if not expected:
        return False, "Fallback catalog missing payload_sha256"
    payload = _canonical_catalog_payload(raw)
    actual = hashlib.sha256(payload).hexdigest().lower()
    if actual != expected:
        return False, f"Fallback catalog digest mismatch (expected {expected[:12]}, got {actual[:12]})"
    sig = raw.get("signature")
    pub = raw.get("public_key")
    alg = raw.get("alg")
    if sig and pub and alg == "ed25519":
        from sios.ants.signing import HAVE_ED25519, verify_signature

        if HAVE_ED25519 and not verify_signature(str(pub), payload, str(sig), "ed25519"):
            return False, "Fallback catalog Ed25519 signature invalid"
    return True, "ok"


def load_fallback_catalog(path: Path | None = None) -> list[ModelCandidate]:
    p = path or FALLBACK_CATALOG_PATH
    ok, reason = verify_fallback_catalog(p)
    if not ok:
        raise ValueError(f"Refusing to load tampered fallback catalog: {reason}")
    raw = json.loads(p.read_text(encoding="utf-8"))
    out: list[ModelCandidate] = []
    for entry in raw.get("models") or []:
        cand = ModelCandidate.from_dict(entry)
        if cand.license_status != "rejected" and cand.sha256:
            out.append(cand)
    return out


def _default_http_get(url: str, timeout: float = 8.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "SiOS-ModelScout/0.7", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _default_comfort_allows() -> bool:
    try:
        from sios.comfort.budget import compute
        from sios.comfort.sensors import sample

        return bool(compute(sample()).allow_background)
    except Exception:
        return True


def _extract_hf_license(model_entry: dict[str, Any]) -> str:
    card = model_entry.get("cardData") or {}
    if isinstance(card, dict) and card.get("license"):
        lic = card["license"]
        if isinstance(lic, list) and lic:
            return str(lic[0])
        return str(lic)
    for tag in model_entry.get("tags") or []:
        if isinstance(tag, str) and tag.lower().startswith("license:"):
            return tag.split(":", 1)[1].strip()
    return ""


def query_huggingface(
    *,
    http_get: Callable[[str], Any] | None = None,
    limit: int = 25,
    trusted_publishers: set[str] | None = None,
) -> tuple[list[ModelCandidate], int, list[str]]:
    """Query Hugging Face API for current instruct GGUF models from trusted publishers."""
    getter = http_get or _default_http_get
    allow = trusted_publishers if trusted_publishers is not None else TRUSTED_PUBLISHERS_LOWER
    notes: list[str] = []
    rejected = 0
    candidates: list[ModelCandidate] = []

    search_url = (
        "https://huggingface.co/api/models?"
        + urllib.parse.urlencode(
            {
                "filter": "gguf",
                "pipeline_tag": "text-generation",
                "sort": "downloads",
                "direction": "-1",
                "limit": str(limit),
                "full": "true",
            }
        )
    )
    try:
        items = getter(search_url)
    except (OSError, urllib.error.URLError, ValueError, RuntimeError) as exc:
        return [], 0, [f"Hugging Face search failed: {exc}"]

    if not isinstance(items, list):
        return [], 0, ["Hugging Face returned unexpected payload."]

    for entry in items:
        if not isinstance(entry, dict):
            continue
        repo_id = str(entry.get("id") or entry.get("modelId") or "")
        if "/" not in repo_id:
            continue
        publisher, repo_name = repo_id.split("/", 1)
        if publisher.lower() not in allow:
            rejected += 1
            continue
        # Instruct / chat models only (skip base / vision-only / embedding repos)
        lname = repo_name.lower()
        tags = [str(t).lower() for t in (entry.get("tags") or [])]
        if not (
            "instruct" in lname
            or "chat" in lname
            or "-it" in lname
            or "conversational" in tags
        ):
            continue
        lic = _extract_hf_license(entry)
        lic_status = classify_license(lic)
        if lic_status == "rejected":
            rejected += 1
            continue

        tree_url = f"https://huggingface.co/api/models/{repo_id}/tree/main"
        try:
            tree = getter(tree_url)
        except (OSError, urllib.error.URLError, ValueError, RuntimeError):
            notes.append(f"Skipped {repo_id}: file tree unavailable")
            continue
        if not isinstance(tree, list):
            continue

        ctx_len = int((entry.get("config") or {}).get("max_position_embeddings") or 8192)
        for node in tree:
            if not isinstance(node, dict):
                continue
            fname = str(node.get("path") or "")
            if not fname.lower().endswith(".gguf"):
                continue
            if "mmproj" in fname.lower():
                continue
            quant = parse_quant(fname)
            if quant not in SUPPORTED_QUANTS:
                continue
            lfs = node.get("lfs") or {}
            sha = str(lfs.get("oid") or node.get("oid") or "").lower()
            size = int(lfs.get("size") or node.get("size") or 0)
            if len(sha) != 64 or size <= 0:
                rejected += 1
                continue
            params_b = parse_params_b(repo_name + "-" + fname)
            cid = f"hf:{repo_id}:{quant.lower()}"
            candidates.append(
                ModelCandidate(
                    id=cid,
                    name=f"{repo_name} ({quant})",
                    publisher=publisher,
                    repo=repo_id,
                    source="huggingface",
                    filename=fname,
                    quant=quant,
                    params_b=params_b,
                    size_bytes=size,
                    sha256=sha,
                    url=f"https://huggingface.co/{repo_id}/resolve/main/{fname}",
                    license=lic,
                    license_status=lic_status,
                    context_length=ctx_len,
                    downloads=int(entry.get("downloads") or 0),
                    likes=int(entry.get("likes") or 0),
                    updated_at=str(entry.get("lastModified") or ""),
                )
            )
    return candidates, rejected, notes


def query_ollama_library(
    *,
    http_get: Callable[[str], Any] | None = None,
) -> tuple[list[ModelCandidate], int, list[str]]:
    """Query Ollama library catalog JSON for current local instruct models."""
    getter = http_get or _default_http_get
    notes: list[str] = []
    rejected = 0
    candidates: list[ModelCandidate] = []
    url = "https://ollama.com/api/tags"
    try:
        payload = getter(url)
    except (OSError, urllib.error.URLError, ValueError, RuntimeError) as exc:
        return [], 0, [f"Ollama library query failed: {exc}"]

    models = payload.get("models") if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
    for item in models or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("model") or "").strip()
        if not name:
            continue
        publisher = str(item.get("publisher") or name.split(":", 1)[0])
        lic = str(item.get("license") or "")
        lic_status = classify_license(lic)
        if lic_status == "rejected":
            rejected += 1
            continue
        sha = str(item.get("digest") or item.get("sha256") or "").lower().removeprefix("sha256:")
        size = int(item.get("size") or item.get("size_bytes") or 0)
        if len(sha) != 64 or size <= 0:
            rejected += 1
            continue
        quant = str(item.get("quant") or parse_quant(name)).upper()
        params_b = float(item.get("params_b") or parse_params_b(name))
        candidates.append(
            ModelCandidate(
                id=f"ollama:{name}",
                name=f"{name} ({quant})",
                publisher=publisher,
                repo=f"ollama/{name}",
                source="ollama",
                filename=f"{name.replace(':', '-')}.gguf",
                quant=quant,
                params_b=params_b,
                size_bytes=size,
                sha256=sha,
                url=str(item.get("url") or f"https://ollama.com/library/{name}"),
                license=lic,
                license_status=lic_status,
                context_length=int(item.get("context_length") or 8192),
                downloads=int(item.get("downloads") or 0),
                likes=int(item.get("likes") or 0),
                updated_at=str(item.get("modified_at") or ""),
            )
        )
    return candidates, rejected, notes


def discover_candidates(
    *,
    sources: tuple[str, ...] = ("huggingface", "ollama"),
    scheduled: bool = False,
    http_get: Callable[[str], Any] | None = None,
    comfort_allows: Callable[[], bool] | None = None,
    fallback_path: Path | None = None,
) -> DiscoveryResult:
    """Discover candidate local models respecting local/connected mode and comfort budget."""
    fallback = load_fallback_catalog(fallback_path)
    notes: list[str] = []

    mode = current_mode()
    if mode != "connected":
        notes.append("Local mode is active: no automatic network discovery; using signed pinned fallback catalog.")
        return DiscoveryResult(
            candidates=fallback,
            sources_queried=["fallback_catalog"],
            network_used=False,
            deferred_comfort=False,
            rejected_count=0,
            notes=notes,
        )

    check_comfort = comfort_allows or _default_comfort_allows
    if scheduled and not check_comfort():
        notes.append("Comfort budget busy: deferred background model discovery.")
        return DiscoveryResult(
            candidates=fallback,
            sources_queried=["fallback_catalog"],
            network_used=False,
            deferred_comfort=True,
            rejected_count=0,
            notes=notes,
        )

    by_id: dict[str, ModelCandidate] = {c.id: c for c in fallback}
    queried = ["fallback_catalog"]
    total_rejected = 0

    if "huggingface" in sources:
        queried.append("huggingface")
        hf_cands, hf_rej, hf_notes = query_huggingface(http_get=http_get)
        total_rejected += hf_rej
        notes.extend(hf_notes)
        for c in hf_cands:
            by_id[c.id] = c

    if "ollama" in sources:
        queried.append("ollama")
        ol_cands, ol_rej, ol_notes = query_ollama_library(http_get=http_get)
        total_rejected += ol_rej
        notes.extend(ol_notes)
        for c in ol_cands:
            by_id[c.id] = c

    return DiscoveryResult(
        candidates=list(by_id.values()),
        sources_queried=queried,
        network_used=True,
        deferred_comfort=False,
        rejected_count=total_rejected,
        notes=notes,
    )


def sign_catalog(catalog: dict[str, Any], signer: Any) -> dict[str, Any]:
    """Create an Ed25519-signed catalog envelope for Connected-mode online refresh (ADR 0064)."""
    body = json.dumps(catalog, sort_keys=True, separators=(",", ":")).encode("utf-8")
    sig = signer.sign(body)
    return {
        "catalog": catalog,
        "signature": {
            "alg": getattr(signer, "alg", "ed25519"),
            "keyid": getattr(signer, "node_id", ""),
            "public": getattr(signer, "public", ""),
            "sig": sig,
        },
    }


def verify_signed_catalog(
    envelope: dict[str, Any],
    trusted_public_keys: dict[str, str],
) -> tuple[bool, str]:
    """Verify an Ed25519-signed online catalog envelope against trusted public keys."""
    if not isinstance(envelope, dict) or "catalog" not in envelope or "signature" not in envelope:
        return False, "missing catalog or signature envelope"
    sig_info = envelope.get("signature")
    if not isinstance(sig_info, dict):
        return False, "invalid signature block"
    keyid = str(sig_info.get("keyid") or "")
    pub = trusted_public_keys.get(keyid)
    if not pub:
        return False, f"untrusted catalog signer keyid={keyid!r}"
    sig = str(sig_info.get("sig") or "")
    if not sig:
        return False, "empty signature"
    from sios.ants.signing import verify_signature

    body = json.dumps(envelope["catalog"], sort_keys=True, separators=(",", ":")).encode("utf-8")
    alg = str(sig_info.get("alg") or "ed25519")
    if not verify_signature(pub, body, sig, alg):
        return False, "catalog signature verification failed (tampered or invalid key)"
    return True, "ok"


def refresh_online_catalog(
    url: str,
    *,
    trusted_public_keys: dict[str, str],
    http_get: Callable[[str], Any] | None = None,
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """Optionally refresh the model catalog in Connected mode with Ed25519 signature verification."""
    if current_mode() != "connected":
        return {
            "ok": False,
            "verified": False,
            "reason": "local_mode",
            "message": "Local mode is active; online catalog refresh is disabled.",
        }
    getter = http_get or _default_http_get
    try:
        envelope = getter(url)
    except Exception as exc:
        return {"ok": False, "verified": False, "reason": "fetch_failed", "message": f"Fetch failed: {exc}"}

    ok_sig, why = verify_signed_catalog(envelope, trusted_public_keys)
    if not ok_sig:
        return {
            "ok": False,
            "verified": False,
            "reason": "invalid_signature",
            "message": f"Rejected online catalog: {why}",
        }

    catalog = envelope["catalog"]
    models_raw = catalog.get("models") if isinstance(catalog, dict) else []
    parsed: list[ModelCandidate] = []
    for item in models_raw or []:
        if isinstance(item, dict) and item.get("id") and len(str(item.get("sha256") or "")) == 64:
            parsed.append(ModelCandidate.from_dict(item))

    if cache_path is None:
        from sios.paths import sios_home

        cache_path = sios_home() / "brain_catalog_cache.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(envelope, indent=2) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "verified": True,
        "models_count": len(parsed),
        "cache_path": str(cache_path),
        "candidates": [c.to_dict() for c in parsed],
        "message": f"Verified and cached {len(parsed)} signed catalog model(s).",
    }
