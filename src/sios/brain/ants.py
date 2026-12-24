"""Ants (Hive) anonymous model fit score sharing & peer score pulling.

Privacy invariants:
- Shares ONLY anonymous hardware-class fit records: model_id, quant, hw_class,
  hw_bucket, tokens_per_sec, eval_score, fits.
- NEVER shares prompts, user history, file paths, or personal identifiers.
- Passes through hive/scrub.py (scrub_value + privacy_findings + injection_findings)
  and Ed25519 signing, respecting hive/node.py publish_gate() and pull_gate().
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from sios.hive import node, settings
from sios.hive.log import HiveLog
from sios.hive.packet import check_signature, make_packet, packet_id
from sios.hive.scrub import injection_findings, privacy_findings, scrub_value

ALLOWED_FIT_KEYS = {
    "model_id",
    "quant",
    "hw_class",
    "hw_bucket",
    "tokens_per_sec",
    "eval_score",
    "fits",
}


@dataclass
class ModelFitReport:
    model_id: str
    quant: str
    hw_class: str  # "weak" | "mid" | "strong"
    hw_bucket: str
    tokens_per_sec: float
    eval_score: float
    fits: bool = True

    def to_body(self) -> dict[str, Any]:
        return {
            "model_id": str(self.model_id),
            "quant": str(self.quant).upper(),
            "hw_class": str(self.hw_class),
            "hw_bucket": str(self.hw_bucket),
            "tokens_per_sec": round(float(self.tokens_per_sec), 2),
            "eval_score": round(float(self.eval_score), 2),
            "fits": bool(self.fits),
        }

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def validate_model_fit_body(body: Any) -> tuple[bool, str]:
    if not isinstance(body, dict):
        return False, "model_fit body must be an object"
    extra = set(body.keys()) - ALLOWED_FIT_KEYS
    if extra:
        return False, f"disallowed fields in model_fit packet: {sorted(extra)}"
    for req in ("model_id", "quant", "hw_class", "hw_bucket", "tokens_per_sec", "eval_score", "fits"):
        if req not in body:
            return False, f"missing field {req}"
    if body["hw_class"] not in ("weak", "mid", "strong"):
        return False, "invalid hw_class"
    if not isinstance(body["fits"], bool):
        return False, "fits must be boolean"
    if not isinstance(body["tokens_per_sec"], (int, float)) or body["tokens_per_sec"] < 0:
        return False, "invalid tokens_per_sec"
    if not isinstance(body["eval_score"], (int, float)) or not (0.0 <= float(body["eval_score"]) <= 100.0):
        return False, "eval_score must be 0..100"
    if privacy_findings(body):
        return False, "model_fit packet contains personal data"
    if injection_findings(body):
        return False, "model_fit packet contains instruction-like text"
    return True, ""


def check_model_fit_packet(packet: dict[str, Any]) -> tuple[bool, str]:
    ok, why = check_signature(packet)
    if not ok:
        return False, why
    if packet.get("type") != "model_fit":
        return False, "not a model_fit packet"
    return validate_model_fit_body(packet.get("body"))


def share_model_fit_score(
    report: ModelFitReport,
    *,
    log_dir: Path | None = None,
    bypass_gate: bool = False,
) -> dict[str, Any]:
    """Share an anonymous model fit score to Ants if the user allowed sharing."""
    if not bypass_gate:
        blocked = node.publish_gate()
        if blocked:
            return {"status": "blocked", "reason": blocked}

    body, _ = scrub_value(report.to_body())
    ok, why = validate_model_fit_body(body)
    if not ok:
        return {"status": "rejected", "reason": why}

    signer = settings.identity()
    tier = report.hw_class if report.hw_class in ("weak", "mid", "strong") else settings.hardware_class()
    pkt = make_packet(signer, "model_fit", tier, body)

    log = HiveLog(log_dir) if log_dir else node.open_log()
    log.ensure()
    entry = log.append(pkt)
    pid = packet_id(pkt)
    try:
        settings.sharing_log("model_fit", f"Shared {report.model_id} ({report.quant}) on {report.hw_bucket}", packet_id=pid)
    except Exception:
        pass
    return {"status": "shared", "packet_id": pid, "entry": entry, "packet": pkt}


def pull_peer_fit_scores(
    hw_bucket: str,
    *,
    hw_class: str | None = None,
    log_dir: Path | None = None,
    bypass_gate: bool = False,
) -> dict[str, dict[str, Any]]:
    """Aggregate verified peer fit scores for this hardware bucket/class from the Ants log."""
    if not bypass_gate and node.pull_gate() is not None:
        return {}

    log = HiveLog(log_dir) if log_dir else node.open_log()
    if not log.root.is_dir():
        return {}

    buckets: dict[str, list[dict[str, Any]]] = {}
    for entry in log.entries():
        pkt = entry.get("packet")
        if not isinstance(pkt, dict) or pkt.get("type") != "model_fit":
            continue
        ok, _ = check_model_fit_packet(pkt)
        if not ok:
            continue
        body = pkt["body"]
        if body.get("hw_bucket") != hw_bucket and (hw_class is None or body.get("hw_class") != hw_class):
            continue
        key = str(body["model_id"])
        buckets.setdefault(key, []).append(body)

    summary: dict[str, dict[str, Any]] = {}
    for model_id, rows in buckets.items():
        n = len(rows)
        avg_eval = round(sum(float(r["eval_score"]) for r in rows) / n, 2)
        avg_tps = round(sum(float(r["tokens_per_sec"]) for r in rows) / n, 2)
        fit_rate = round(sum(1 for r in rows if r.get("fits")) / n, 3)
        summary[model_id] = {
            "model_id": model_id,
            "samples": n,
            "avg_eval_score": avg_eval,
            "avg_tokens_per_sec": avg_tps,
            "fit_rate": fit_rate,
            "hw_bucket": hw_bucket,
        }
    return summary
