"""Smart local-vs-borrow scheduler, redundant 2-peer verification, cheater detection,
failover on peer vanish/owner-busy, and encrypted LLM token streaming with local fallback."""

from __future__ import annotations

import base64
import socket
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from sios.power.config import record_power_privacy_event
from sios.power.credits import FairShareLedger
from sios.power.crypto import EncryptedPowerChannel
from sios.power.worker import PeerEndpoint


@dataclass
class PlacementDecision:
    where: str  # "local" | "borrow"
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BorrowJobResult:
    ok: bool
    output_bytes: bytes = b""
    output_sha256: str = ""
    verified_by_peers: list[str] = field(default_factory=list)
    cheaters_detected: list[str] = field(default_factory=list)
    retried_peers: list[str] = field(default_factory=list)
    paused_peers: list[str] = field(default_factory=list)
    encrypted: bool = True
    duration_ms: float = 0.0
    error: str = ""


@dataclass
class BorrowLLMResult:
    ok: bool
    text: str = ""
    tokens: int = 0
    peer_id: str = ""
    used_local_fallback: bool = False
    encrypted: bool = True
    backend: str = ""
    duration_ms: float = 0.0
    error: str = ""


def decide_placement(
    job_kind: str,
    *,
    job_size_mb: float = 10.0,
    local_ram_gb: float = 4.0,
    has_gpu: bool = False,
    on_battery: bool = False,
    peer_latency_ms: float = 25.0,
    borrow_enabled: bool = True,
) -> PlacementDecision:
    """Decide whether to run locally or borrow power from Ants peers."""
    if not borrow_enabled:
        return PlacementDecision("local", "Borrow Power is not enabled (opt-in).")
    if peer_latency_ms > 450.0:
        return PlacementDecision("local", f"Peer latency too high ({peer_latency_ms:.0f} ms).")
    if job_kind == "llm_large" and (local_ram_gb < 12.0 or not has_gpu):
        return PlacementDecision("borrow", "Local hardware cannot comfortably run a large LLM; borrowing peer GPU.")
    if job_kind in ("transcode", "image_upscale", "compile", "self_improve_sandbox") and (on_battery or local_ram_gb <= 8.0 or job_size_mb >= 20.0):
        return PlacementDecision("borrow", f"Heavy {job_kind} offloaded to spare peer compute to keep this PC cool and fast.")
    return PlacementDecision("local", "Small job on capable local hardware — running locally is faster.")


def _call_peer_compute(
    peer: PeerEndpoint,
    job_kind: str,
    payload: dict[str, Any],
    *,
    borrower_id: str = "local-node",
    timeout_s: float = 15.0,
    base_dir: Path | None = None,
) -> tuple[str, dict[str, Any]]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout_s)
    try:
        sock.connect((peer.host, peer.port))
        ch = EncryptedPowerChannel.handshake_client(sock)
        ch.send_msg({"type": "compute", "job_kind": job_kind, "payload": payload, "borrower_id": borrower_id})
        resp = ch.recv_msg()
        record_power_privacy_event(
            direction="borrow", peer_id=peer.peer_id, job_kind=job_kind,
            bytes_sent=ch.bytes_sent, bytes_received=ch.bytes_received,
            files_shared=list(payload.get("explicit_files") or []),
            encrypted=True, base_dir=base_dir,
        )
        if resp.get("type") == "paused":
            return "paused", resp
        if resp.get("type") == "result" and resp.get("ok"):
            return "ok", resp
        return "error", resp
    except (ConnectionError, OSError, TimeoutError):
        return "vanished", {}
    finally:
        try: sock.close()
        except OSError: pass


def borrow_deterministic_job(
    peers: list[PeerEndpoint],
    job_kind: str,
    payload: dict[str, Any],
    *,
    redundant_peers: int = 2,
    ledger: FairShareLedger | None = None,
    base_dir: Path | None = None,
    credit_cost: float = 2.0,
) -> BorrowJobResult:
    """Run a deterministic job across 2+ peers with redundant SHA-256 verification,
    automatic failover if a peer vanishes or pauses, and cheater detection + ban."""
    t0 = time.monotonic()
    from sios.privacy.ledger import check_egress_allowed
    allowed, why_blk = check_egress_allowed("power", peers[0].peer_id if peers else "ants")
    if not allowed:
        return BorrowJobResult(ok=False, error=why_blk)
    led = ledger or FairShareLedger(base_dir)
    if not led.can_borrow(credit_cost):
        return BorrowJobResult(ok=False, error="Insufficient fair-share credits.")

    candidates = [p for p in peers if not led.is_banned(p.peer_id)]
    results: list[tuple[PeerEndpoint, str, bytes]] = []
    retried: list[str] = []
    paused: list[str] = []
    cheaters: list[str] = []

    idx = 0
    needed = max(1, redundant_peers)
    while idx < len(candidates) and len(results) < needed:
        p = candidates[idx]
        idx += 1
        st, resp = _call_peer_compute(p, job_kind, payload, base_dir=base_dir)
        if st == "ok":
            r = resp["result"]
            results.append((p, str(r["output_sha256"]), base64.b64decode(r["output_b64"])))
        elif st == "paused":
            paused.append(p.peer_id)
        else:
            retried.append(p.peer_id)
            led.note_peer_drop(p.peer_id)

    if not results:
        return BorrowJobResult(
            ok=False, retried_peers=retried, paused_peers=paused,
            duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
            error="No healthy peer completed the job.",
        )

    shas = [x[1] for x in results]
    if len(results) >= 2 and len(set(shas)) > 1:
        while idx < len(candidates):
            p = candidates[idx]
            idx += 1
            st, resp = _call_peer_compute(p, job_kind, payload, base_dir=base_dir)
            if st == "ok":
                r = resp["result"]
                results.append((p, str(r["output_sha256"]), base64.b64decode(r["output_b64"])))
                break
            elif st == "paused":
                paused.append(p.peer_id)
            else:
                retried.append(p.peer_id)
                led.note_peer_drop(p.peer_id)

    counts: dict[str, int] = {}
    for _p, sha, _b in results:
        counts[sha] = counts.get(sha, 0) + 1
    best_sha, best_cnt = max(counts.items(), key=lambda kv: kv[1])

    if len(results) >= 2 and best_cnt < 2:
        return BorrowJobResult(
            ok=False, retried_peers=retried, paused_peers=paused,
            duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
            error="Redundant peers disagreed and no majority consensus was reached.",
        )

    honest_peers: list[str] = []
    winning_bytes = b""
    for p, sha, ob in results:
        if sha == best_sha:
            honest_peers.append(p.peer_id)
            winning_bytes = ob
            led.reward_peer(p.peer_id)
        else:
            cheaters.append(p.peer_id)
            led.penalize_cheater(p.peer_id)

    led.record_borrow(honest_peers[0], job_kind, credit_cost)
    return BorrowJobResult(
        ok=True,
        output_bytes=winning_bytes,
        output_sha256=best_sha,
        verified_by_peers=honest_peers,
        cheaters_detected=cheaters,
        retried_peers=retried,
        paused_peers=paused,
        encrypted=True,
        duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
    )


def borrow_llm_stream(
    peers: list[PeerEndpoint],
    prompt: str,
    *,
    model: str = "qwen2.5:3b",
    expected_model_hash: str = "",
    on_token: Callable[[str], None] | None = None,
    local_fallback: Callable[[str], str] | None = None,
    timeout_s: float = 20.0,
    ledger: FairShareLedger | None = None,
    base_dir: Path | None = None,
) -> BorrowLLMResult:
    """Stream encrypted LLM tokens from a peer with attested model hash; fall back to local on timeout/error."""
    t0 = time.monotonic()
    led = ledger or FairShareLedger(base_dir)
    for peer in peers:
        if led.is_banned(peer.peer_id):
            continue
        if expected_model_hash and peer.models.get(model) != expected_model_hash:
            continue
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout_s)
        try:
            sock.connect((peer.host, peer.port))
            ch = EncryptedPowerChannel.handshake_client(sock)
            ch.send_msg({"type": "llm_infer", "model": model, "prompt": prompt})
            chunks: list[str] = []
            toks = 0
            while True:
                msg = ch.recv_msg()
                mtype = msg.get("type")
                if mtype == "token":
                    txt = str(msg.get("text") or "")
                    chunks.append(txt)
                    toks += 1
                    if on_token:
                        on_token(txt)
                elif mtype == "done":
                    if expected_model_hash and msg.get("model_hash") != expected_model_hash:
                        led.penalize_cheater(peer.peer_id)
                        break
                    led.reward_peer(peer.peer_id)
                    led.record_borrow(peer.peer_id, "llm_infer", 1.5)
                    record_power_privacy_event(
                        direction="borrow", peer_id=peer.peer_id, job_kind="llm_infer",
                        bytes_sent=ch.bytes_sent, bytes_received=ch.bytes_received,
                        encrypted=True, base_dir=base_dir,
                    )
                    return BorrowLLMResult(
                        ok=True, text="".join(chunks).strip(), tokens=toks,
                        peer_id=peer.peer_id, used_local_fallback=False, encrypted=True,
                        backend=str(msg.get("backend") or "peer"),
                        duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
                    )
                else:
                    break
        except (ConnectionError, OSError, TimeoutError, ValueError):
            led.note_peer_drop(peer.peer_id)
        finally:
            try: sock.close()
            except OSError: pass

    if local_fallback is not None:
        text = local_fallback(prompt)
        return BorrowLLMResult(
            ok=True, text=text, tokens=len(text.split()), peer_id="local",
            used_local_fallback=True, encrypted=True, backend="local_fallback",
            duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
        )
    return BorrowLLMResult(
        ok=False, used_local_fallback=False,
        duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
        error="No peer with matching attested model responded.",
    )
