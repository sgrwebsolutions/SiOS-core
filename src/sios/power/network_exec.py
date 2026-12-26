"""Real multi-node sandboxed Borrow-Power offloading over encrypted TCP (ADR 0078).

Uses the same mutually authenticated X25519 + Ed25519 + HKDF-SHA256 +
ChaCha20-Poly1305 channel as Ants P2P sync, runs jobs strictly inside fail-closed
Bubblewrap (bwrap --unshare-net), returns real SHA-256 weight/artifact
attestation + Ed25519-signed receipts, verifies results with optional
deterministic spot-checks, credits honest workers in FairShareLedger, and
immediately rejects & quarantines cheating workers.
"""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import threading
import time
import uuid
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from sios.ants import settings as ants_settings
from sios.ants.signing import Signer, load_or_create, verify_signature
from sios.ants.sync import AuthenticatedPeerChannel, ChannelSecurityError
from sios.core.atomic import read_json_with_recovery, write_atomic_json
from sios.power.config import (
    load_power_settings,
    power_root,
    record_power_privacy_event,
)
from sios.power.credits import FairShareLedger
from sios.power.worker import _run_ephemeral_compute


class PowerPolicyError(PermissionError):
    """Raised when Borrow-Power network execution is refused by policy or mode."""


def assert_power_network_allowed(
    *,
    role: str,
    enabled: bool | None = None,
    mode: str | None = None,
    allow_local_lan_override: bool = False,
    base_dir: Path | None = None,
) -> None:
    """Fail-closed policy gate for Borrow-Power dispatch and acceptance."""
    effective_mode = (ants_settings.mode() if mode is None else str(mode)).strip().lower()
    if enabled is None:
        st = load_power_settings(base_dir)
        effective_enabled = st.borrow_enabled if role == "borrow" else st.lend_enabled
    else:
        effective_enabled = bool(enabled)

    if not effective_enabled:
        raise PowerPolicyError(f"Borrow Power ({role}) refused: feature is disabled")
    if effective_mode == "local" and not allow_local_lan_override:
        raise PowerPolicyError(
            f"Borrow Power ({role}) refused: SiOS is in local mode without explicit local-LAN override"
        )


def sha256_file(path: Path | str) -> str:
    """Compute real SHA-256 digest over an artifact or model weight file on disk."""
    target = Path(path)
    if not target.is_file():
        return ""
    h = hashlib.sha256()
    with target.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def compute_job_attestation(
    *,
    job_id: str,
    job_kind: str,
    input_sha256: str,
    output_sha256: str,
    weight_sha256: str,
    sandbox_backend: str,
) -> str:
    """Compute canonical SHA-256 attestation tying job, artifact weights, and sandbox output."""
    payload = json.dumps(
        {
            "v": "sios-power-attest-v1",
            "job_id": job_id,
            "job_kind": job_kind,
            "input_sha256": input_sha256,
            "output_sha256": output_sha256,
            "weight_sha256": weight_sha256,
            "sandbox_backend": sandbox_backend,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _receipt_canonical_bytes(receipt: dict[str, Any]) -> bytes:
    fields = {
        "job_id": str(receipt.get("job_id") or ""),
        "worker_id": str(receipt.get("worker_id") or ""),
        "worker_pubkey": str(receipt.get("worker_pubkey") or ""),
        "job_kind": str(receipt.get("job_kind") or ""),
        "input_sha256": str(receipt.get("input_sha256") or ""),
        "output_sha256": str(receipt.get("output_sha256") or ""),
        "weight_sha256": str(receipt.get("weight_sha256") or ""),
        "attestation_sha256": str(receipt.get("attestation_sha256") or ""),
        "sandbox_backend": str(receipt.get("sandbox_backend") or ""),
        "completed_at": float(receipt.get("completed_at") or 0.0),
    }
    return json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _deterministic_expected_output(job_kind: str, payload: dict[str, Any]) -> bytes | None:
    """Compute deterministic reference output for spot-checking supported job kinds."""
    if job_kind == "canary":
        n = int(payload.get("n", 1000))
        return hashlib.sha256(f"canary:{n}".encode("ascii")).hexdigest().encode("ascii")
    if job_kind == "transcode":
        in_b64 = str(payload.get("input_b64") or "")
        raw = base64.b64decode(in_b64) if in_b64 else b""
        return zlib.compress(raw, level=6)
    if job_kind == "hash_rounds":
        rounds = max(1, min(int(payload.get("rounds", 500)), 50000))
        in_b64 = str(payload.get("input_b64") or "")
        d = base64.b64decode(in_b64) if in_b64 else b"sios"
        for _ in range(rounds):
            d = hashlib.sha256(d).digest()
        return d.hex().encode("ascii")
    return None


def _network_status_path(base_dir: Path | None = None) -> Path:
    return power_root(base_dir) / "network_status.json"


def _load_network_status(base_dir: Path | None = None) -> dict[str, Any]:
    raw, _ = read_json_with_recovery(_network_status_path(base_dir), default=None)
    base: dict[str, Any] = {
        "completed_jobs": 0,
        "rejected_jobs": 0,
        "verified_credits": 0.0,
        "quarantined_workers": [],
        "active_worker_attestation": {
            "worker_id": "",
            "sandbox_backend": "",
            "weight_sha256": "",
            "attestation_sha256": "",
            "verified": False,
            "updated_at": 0.0,
        },
        "recent_receipts": [],
    }
    if isinstance(raw, dict):
        base.update(raw)
    return base


def _save_network_status(data: dict[str, Any], base_dir: Path | None = None) -> None:
    write_atomic_json(_network_status_path(base_dir), data)


@dataclass
class NetworkPowerJobResult:
    ok: bool
    job_id: str
    worker_id: str = ""
    output_bytes: bytes = b""
    output_sha256: str = ""
    weight_sha256: str = ""
    attestation_sha256: str = ""
    sandbox_backend: str = ""
    receipt: dict[str, Any] | None = None
    verified_credits: float = 0.0
    cheated: bool = False
    reason: str = "ok"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["output_b64"] = base64.b64encode(self.output_bytes).decode("ascii")
        del d["output_bytes"]
        return d


class NetworkPowerWorker:
    """Multi-threaded authenticated TCP Borrow-Power worker executing inside fail-closed bwrap."""

    def __init__(
        self,
        data_dir: Path,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        lend_enabled: bool | None = None,
        mode: str | None = None,
        allow_local_lan_override: bool = False,
        artifact_path: Path | str | None = None,
        signer: Signer | None = None,
        tamper_mode: str = "none",
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.host = host
        self.port = int(port)
        self.lend_enabled = lend_enabled
        self.mode = mode
        self.allow_local_lan_override = bool(allow_local_lan_override)
        self.artifact_path = Path(artifact_path) if artifact_path is not None else None
        self.signer = signer or load_or_create(self.data_dir / "power_worker_identity.json")
        self.worker_id = self.signer.node_id
        self.tamper_mode = tamper_mode

        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.jobs_served = 0

    def weight_sha256(self) -> str:
        if self.artifact_path is not None and self.artifact_path.is_file():
            return sha256_file(self.artifact_path)
        return ""

    def start(self) -> tuple[str, int]:
        assert_power_network_allowed(
            role="lend",
            enabled=self.lend_enabled,
            mode=self.mode,
            allow_local_lan_override=self.allow_local_lan_override,
            base_dir=self.data_dir,
        )
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.port))
        sock.listen(16)
        sock.settimeout(0.25)
        self._sock = sock
        self.host, self.port = sock.getsockname()
        self._stop.clear()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()
        return self.host, self.port

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _accept_loop(self) -> None:
        sock = self._sock
        if sock is None:
            return
        while not self._stop.is_set():
            try:
                conn, _addr = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        conn.settimeout(30.0)
        try:
            assert_power_network_allowed(
                role="lend",
                enabled=self.lend_enabled,
                mode=self.mode,
                allow_local_lan_override=self.allow_local_lan_override,
                base_dir=self.data_dir,
            )
            ch = AuthenticatedPeerChannel.handshake_server(conn, self.signer)
            req = ch.recv_msg()
            if req.get("type") != "exec_job":
                ch.send_msg({"type": "error", "error": "unsupported_request"})
                return

            job_id = str(req.get("job_id") or uuid.uuid4().hex[:16])
            job_kind = str(req.get("job_kind") or "hash_rounds")
            payload = req.get("payload") if isinstance(req.get("payload"), dict) else {}
            in_b64 = str(payload.get("input_b64") or "")
            in_bytes = base64.b64decode(in_b64) if in_b64 else b""
            input_sha256 = hashlib.sha256(in_bytes).hexdigest()

            ok, result, err = _run_ephemeral_compute(job_kind, payload)
            if not ok:
                ch.send_msg({"type": "job_error", "job_id": job_id, "error": err})
                return

            output_b64 = str(result.get("output_b64") or "")
            output_sha256 = str(result.get("output_sha256") or "")
            backend = str(result.get("backend") or "")
            w_sha = self.weight_sha256()

            if self.tamper_mode == "output":
                forged = b"forged-cheater-output"
                output_b64 = base64.b64encode(forged).decode("ascii")
                output_sha256 = hashlib.sha256(forged).hexdigest()

            attest_sha = compute_job_attestation(
                job_id=job_id,
                job_kind=job_kind,
                input_sha256=input_sha256,
                output_sha256=output_sha256,
                weight_sha256=w_sha,
                sandbox_backend=backend,
            )
            if self.tamper_mode == "attestation":
                attest_sha = "0" * 64

            receipt: dict[str, Any] = {
                "job_id": job_id,
                "worker_id": self.worker_id,
                "worker_pubkey": self.signer.public,
                "alg": self.signer.alg,
                "job_kind": job_kind,
                "input_sha256": input_sha256,
                "output_sha256": output_sha256,
                "weight_sha256": w_sha,
                "attestation_sha256": attest_sha,
                "sandbox_backend": backend,
                "completed_at": round(time.time(), 6),
            }
            sig = self.signer.sign(_receipt_canonical_bytes(receipt))
            if self.tamper_mode == "signature":
                sig = "00" * 64
            receipt["signature"] = sig

            ch.send_msg({
                "type": "job_result",
                "job_id": job_id,
                "output_b64": output_b64,
                "receipt": receipt,
            })
            self.jobs_served += 1
        except (OSError, EOFError, ValueError, KeyError, PowerPolicyError, ChannelSecurityError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


class NetworkPowerClient:
    """Authenticated TCP Borrow-Power client with receipt/attestation verification & anti-cheat."""

    def __init__(
        self,
        base_dir: Path,
        *,
        borrow_enabled: bool | None = None,
        mode: str | None = None,
        allow_local_lan_override: bool = False,
        signer: Signer | None = None,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.borrow_enabled = borrow_enabled
        self.mode = mode
        self.allow_local_lan_override = bool(allow_local_lan_override)
        self.signer = signer or load_or_create(power_root(self.base_dir) / "power_client_identity.json")
        self.ledger = FairShareLedger(self.base_dir)

    def _penalize_and_quarantine(self, worker_id: str, reason: str) -> None:
        pt = self.ledger.penalize_cheater(worker_id)
        if not pt.banned:
            pt.banned = True
            self.ledger._put_peer(pt)
        status = _load_network_status(self.base_dir)
        status["rejected_jobs"] = int(status.get("rejected_jobs", 0)) + 1
        quarantined = set(status.get("quarantined_workers") or [])
        quarantined.add(worker_id)
        status["quarantined_workers"] = sorted(quarantined)
        status["active_worker_attestation"] = {
            "worker_id": worker_id,
            "sandbox_backend": "",
            "weight_sha256": "",
            "attestation_sha256": "",
            "verified": False,
            "reason": reason,
            "updated_at": round(time.time(), 3),
        }
        _save_network_status(status, self.base_dir)

    def _record_verified_success(
        self,
        *,
        worker_id: str,
        job_kind: str,
        credit_cost: float,
        receipt: dict[str, Any],
    ) -> None:
        self.ledger.reward_peer(worker_id)
        self.ledger.record_borrow(worker_id, job_kind, credit_cost)
        status = _load_network_status(self.base_dir)
        status["completed_jobs"] = int(status.get("completed_jobs", 0)) + 1
        status["verified_credits"] = round(float(status.get("verified_credits", 0.0)) + float(credit_cost), 2)
        status["active_worker_attestation"] = {
            "worker_id": worker_id,
            "sandbox_backend": str(receipt.get("sandbox_backend") or ""),
            "weight_sha256": str(receipt.get("weight_sha256") or ""),
            "attestation_sha256": str(receipt.get("attestation_sha256") or ""),
            "verified": True,
            "updated_at": round(time.time(), 3),
        }
        recent = list(status.get("recent_receipts") or [])
        recent.append({
            "job_id": str(receipt.get("job_id") or ""),
            "worker_id": worker_id,
            "job_kind": job_kind,
            "attestation_sha256": str(receipt.get("attestation_sha256") or ""),
            "sandbox_backend": str(receipt.get("sandbox_backend") or ""),
            "completed_at": float(receipt.get("completed_at") or 0.0),
        })
        status["recent_receipts"] = recent[-25:]
        _save_network_status(status, self.base_dir)

    def dispatch_job(
        self,
        host: str,
        port: int,
        *,
        job_kind: str = "hash_rounds",
        payload: dict[str, Any] | None = None,
        expected_weight_sha256: str = "",
        spot_check: bool = True,
        credit_cost: float = 2.5,
        timeout: float = 25.0,
    ) -> NetworkPowerJobResult:
        """Dispatch a sandboxed job over encrypted TCP and verify attestation, signature & output."""
        assert_power_network_allowed(
            role="borrow",
            enabled=self.borrow_enabled,
            mode=self.mode,
            allow_local_lan_override=self.allow_local_lan_override,
            base_dir=self.base_dir,
        )
        job_id = uuid.uuid4().hex[:16]
        job_payload = dict(payload or {})
        in_b64 = str(job_payload.get("input_b64") or "")
        in_bytes = base64.b64decode(in_b64) if in_b64 else b""
        input_sha256 = hashlib.sha256(in_bytes).hexdigest()

        sock = socket.create_connection((host, int(port)), timeout=timeout)
        sock.settimeout(timeout)
        try:
            ch = AuthenticatedPeerChannel.handshake_client(sock, self.signer)
            worker_id = ch.peer_node_id
            if self.ledger.is_banned(worker_id):
                return NetworkPowerJobResult(
                    ok=False,
                    job_id=job_id,
                    worker_id=worker_id,
                    cheated=False,
                    reason="worker_banned",
                )

            sent_bytes = ch.send_msg({
                "type": "exec_job",
                "job_id": job_id,
                "job_kind": job_kind,
                "payload": job_payload,
            })
            resp = ch.recv_msg()
            if resp.get("type") != "job_result":
                return NetworkPowerJobResult(
                    ok=False,
                    job_id=job_id,
                    worker_id=worker_id,
                    reason=str(resp.get("error") or "worker_job_failed"),
                )

            receipt = resp.get("receipt")
            if not isinstance(receipt, dict):
                self._penalize_and_quarantine(worker_id, "missing_receipt")
                return NetworkPowerJobResult(ok=False, job_id=job_id, worker_id=worker_id, cheated=True, reason="missing_receipt")

            out_b64 = str(resp.get("output_b64") or "")
            try:
                out_bytes = base64.b64decode(out_b64)
            except ValueError:
                self._penalize_and_quarantine(worker_id, "invalid_output_base64")
                return NetworkPowerJobResult(ok=False, job_id=job_id, worker_id=worker_id, cheated=True, reason="invalid_output_base64")

            err = self._verify_receipt(
                receipt=receipt,
                worker_id=worker_id,
                worker_pubkey=ch.peer_pubkey,
                job_id=job_id,
                job_kind=job_kind,
                input_sha256=input_sha256,
                out_bytes=out_bytes,
                expected_weight_sha256=expected_weight_sha256,
                job_payload=job_payload,
                spot_check=spot_check,
            )
            if err:
                self._penalize_and_quarantine(worker_id, err)
                return NetworkPowerJobResult(
                    ok=False,
                    job_id=job_id,
                    worker_id=worker_id,
                    cheated=True,
                    reason=err,
                )

            self._record_verified_success(
                worker_id=worker_id,
                job_kind=job_kind,
                credit_cost=credit_cost,
                receipt=receipt,
            )
            record_power_privacy_event(
                direction="borrow",
                peer_id=worker_id,
                job_kind=job_kind,
                bytes_sent=sent_bytes,
                bytes_received=len(out_bytes),
                encrypted=True,
                base_dir=self.base_dir,
            )
            return NetworkPowerJobResult(
                ok=True,
                job_id=job_id,
                worker_id=worker_id,
                output_bytes=out_bytes,
                output_sha256=str(receipt["output_sha256"]),
                weight_sha256=str(receipt["weight_sha256"]),
                attestation_sha256=str(receipt["attestation_sha256"]),
                sandbox_backend=str(receipt["sandbox_backend"]),
                receipt=receipt,
                verified_credits=credit_cost,
                cheated=False,
                reason="ok",
            )
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _verify_receipt(
        self,
        *,
        receipt: dict[str, Any],
        worker_id: str,
        worker_pubkey: str,
        job_id: str,
        job_kind: str,
        input_sha256: str,
        out_bytes: bytes,
        expected_weight_sha256: str,
        job_payload: dict[str, Any],
        spot_check: bool,
    ) -> str:
        if str(receipt.get("job_id") or "") != job_id:
            return "receipt_job_id_mismatch"
        if str(receipt.get("worker_id") or "") != worker_id:
            return "receipt_worker_id_mismatch"
        if str(receipt.get("worker_pubkey") or "") != worker_pubkey:
            return "receipt_worker_pubkey_mismatch"
        backend = str(receipt.get("sandbox_backend") or "")
        if backend != "bwrap":
            return f"untrusted_sandbox_backend:{backend}"

        actual_out_sha = hashlib.sha256(out_bytes).hexdigest()
        if str(receipt.get("output_sha256") or "") != actual_out_sha:
            return "output_sha256_mismatch"

        w_sha = str(receipt.get("weight_sha256") or "")
        if expected_weight_sha256 and w_sha != expected_weight_sha256:
            return "weight_sha256_mismatch"

        expected_attest = compute_job_attestation(
            job_id=job_id,
            job_kind=job_kind,
            input_sha256=input_sha256,
            output_sha256=actual_out_sha,
            weight_sha256=w_sha,
            sandbox_backend=backend,
        )
        if str(receipt.get("attestation_sha256") or "") != expected_attest:
            return "attestation_sha256_mismatch"

        sig = str(receipt.get("signature") or "")
        alg = str(receipt.get("alg") or "ed25519")
        if not sig or not verify_signature(worker_pubkey, _receipt_canonical_bytes(receipt), sig, alg):
            return "invalid_worker_ed25519_signature"

        if spot_check:
            expected_out = _deterministic_expected_output(job_kind, job_payload)
            if expected_out is not None and out_bytes != expected_out:
                return "spot_check_output_mismatch"

        return ""


def get_power_live_status(base_dir: Path | None = None) -> dict[str, Any]:
    """Read-only honest telemetry snapshot for /api/power/live and CLI."""
    st = load_power_settings(base_dir)
    ledger = FairShareLedger(base_dir)
    net = _load_network_status(base_dir)
    effective_mode = ants_settings.mode()
    return {
        "ok": True,
        "mode": effective_mode,
        "borrow_enabled": bool(st.borrow_enabled),
        "lend_enabled": bool(st.lend_enabled),
        "completed_jobs": int(net.get("completed_jobs", 0)),
        "rejected_jobs": int(net.get("rejected_jobs", 0)),
        "verified_credits": round(float(net.get("verified_credits", 0.0)), 2),
        "credit_balance": ledger.balance,
        "quarantined_workers": list(net.get("quarantined_workers") or []),
        "quarantined_workers_count": len(net.get("quarantined_workers") or []),
        "active_worker_attestation": dict(net.get("active_worker_attestation") or {}),
        "sandbox_required": "bwrap --unshare-net",
        "transport": "x25519+ed25519+hkdf-sha256+chacha20poly1305",
    }
