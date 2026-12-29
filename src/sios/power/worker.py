"""Sandboxed ephemeral lender daemon (real encrypted TCP server) for Borrow Power."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios.power.config import LenderLimits, OwnerActivityMonitor, record_power_privacy_event
from sios.power.crypto import EncryptedPowerChannel


@dataclass
class PeerEndpoint:
    peer_id: str
    host: str
    port: int
    tier: str = "strong"  # weak | mid | strong
    models: dict[str, str] = field(default_factory=dict)  # model_name -> attested_sha256
    relay_addr: str = ""  # optional Ants circuit relay for NAT traversal
    latency_ms: float = 15.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def attest_model_hash(model_name: str, *, model_path: Path | str | None = None) -> str:
    """Compute real SHA-256 attestation digest over an actual model weight file on disk (never hashes model name)."""
    candidates: list[Path] = []
    if model_path is not None:
        candidates.append(Path(model_path))
    else:
        model_dirs: list[Path] = []
        env_models = os.environ.get("SIOS_MODELS_DIR", "").strip()
        if env_models:
            model_dirs.append(Path(env_models).expanduser())
        model_dirs.extend([
            Path("/opt/sios/models"),
            Path.home() / ".sios" / "models",
            Path("/workspace/sios-models"),
        ])
        safe_name = model_name.replace(":", "-").replace("/", "_")
        for models_dir in model_dirs:
            if model_name == "qwen2.5:3b":
                candidates.append(models_dir / "qwen2.5-3b-instruct-q4_k_m.gguf")
            candidates.append(models_dir / f"{safe_name}.gguf")
    target = next((p for p in candidates if p.is_file()), None)
    if target is None:
        return ""
    h = hashlib.sha256()
    with target.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _run_ephemeral_compute(
    job_kind: str,
    payload: dict[str, Any],
) -> tuple[bool, dict[str, Any], str]:
    """Run deterministic compute/transcode/upscale/sandbox job strictly inside an ephemeral bwrap sandbox (fail-closed)."""

    td = tempfile.mkdtemp(prefix="sios-power-eph-")
    try:
        work = Path(td)
        in_b64 = str(payload.get("input_b64") or "")
        if in_b64:
            (work / "input.bin").write_bytes(base64.b64decode(in_b64))

        if job_kind == "canary":
            n = int(payload.get("n", 1000))
            script = f"import hashlib, pathlib; pathlib.Path('output.bin').write_bytes(hashlib.sha256(b'canary:{n}').hexdigest().encode())\n"
        elif job_kind == "image_upscale":
            scale = max(1, min(int(payload.get("scale", 2)), 4))
            script = (
                "from PIL import Image\n"
                "im = Image.open('input.bin')\n"
                f"out = im.resize((im.width * {scale}, im.height * {scale}))\n"
                "out.save('output.bin', format='PNG')\n"
            )
        elif job_kind == "transcode":
            script = (
                "import pathlib, zlib\n"
                "data = pathlib.Path('input.bin').read_bytes()\n"
                "pathlib.Path('output.bin').write_bytes(zlib.compress(data, level=6))\n"
            )
        else:
            rounds = max(1, min(int(payload.get("rounds", 500)), 50000))
            script = (
                "import hashlib, pathlib\n"
                "d = pathlib.Path('input.bin').read_bytes() if pathlib.Path('input.bin').is_file() else b'sios'\n"
                f"for _ in range({rounds}): d = hashlib.sha256(d).digest()\n"
                "pathlib.Path('output.bin').write_bytes(d.hex().encode())\n"
            )
        (work / "task.py").write_text(script, encoding="utf-8")

        bwrap = shutil.which("bwrap")
        if not bwrap:
            return False, {}, "bwrap_unavailable_fail_closed"
        backend = "bwrap"
        if bwrap:
            cmd = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--cap-drop", "ALL", "--clearenv", "--setenv", "PATH", "/usr/bin:/bin", "--ro-bind", "/usr", "/usr", "--ro-bind", "/lib", "/lib"]
            if Path("/lib64").exists(): cmd.extend(["--ro-bind", "/lib64", "/lib64"])
            if Path("/bin").exists(): cmd.extend(["--ro-bind", "/bin", "/bin"])
            if Path("/etc").exists(): cmd.extend(["--ro-bind", "/etc", "/etc"])
            cmd.extend([
                "--proc", "/proc", "--dev", "/dev",
                "--tmpfs", "/tmp",
                "--bind", str(work), "/job",
                "--chdir", "/job",
                "--unshare-net",
                "--setenv", "HOME", "/tmp",
                "python3", "task.py",
            ])
            from sios.security.seccomp_bpf import open_seccomp_bpf_temp
            bpf_tf = open_seccomp_bpf_temp(wine_compat=False)
            pass_fds = ()
            if bpf_tf is not None:
                cmd.insert(1, "--seccomp")
                cmd.insert(2, str(bpf_tf.fileno()))
                pass_fds = (bpf_tf.fileno(),)
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25, check=False, pass_fds=pass_fds)
            finally:
                if bpf_tf is not None:
                    bpf_tf.close()
            if proc.returncode == 0:
                backend = "bwrap"
            elif "bwrap:" in (proc.stderr or ""):
                return False, {}, "bwrap_unavailable_fail_closed: " + (proc.stderr or "")[-200:]
            else:
                return False, {}, (proc.stderr or proc.stdout or "sandbox error")[-300:]

        out_bytes = (work / "output.bin").read_bytes()
        return True, {
            "output_b64": base64.b64encode(out_bytes).decode("ascii"),
            "output_sha256": hashlib.sha256(out_bytes).hexdigest(),
            "backend": backend,
        }, ""
    finally:
        shutil.rmtree(td, ignore_errors=True)


class PowerWorkerServer:
    """Multi-threaded encrypted TCP compute lender (one process per peer in real proofs)."""

    def __init__(
        self,
        peer_id: str,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        limits: LenderLimits | None = None,
        activity_state_file: Path | None = None,
        models: dict[str, str] | None = None,
        vanish_mid_job: bool = False,
        use_ollama: bool = True,
        base_dir: Path | None = None,
    ) -> None:
        self.peer_id = peer_id
        self.host = host
        self.port = port
        self.monitor = OwnerActivityMonitor(limits=limits or LenderLimits(), state_file=activity_state_file)
        self.models = models if models is not None else {"qwen2.5:3b": attest_model_hash("qwen2.5:3b")}
        self.vanish_mid_job = vanish_mid_job
        self.use_ollama = use_ollama
        self.base_dir = base_dir
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.jobs_served = 0

    def start(self) -> tuple[str, int]:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((self.host, self.port))
        s.listen(16)
        s.settimeout(0.25)
        self._sock = s
        self.host, self.port = s.getsockname()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()
        return self.host, self.port

    def _compute_job(self, job_kind: str, payload: dict[str, Any]) -> tuple[bool, dict[str, Any], str]:
        return _run_ephemeral_compute(job_kind, payload)

    def endpoint(self) -> PeerEndpoint:
        return PeerEndpoint(peer_id=self.peer_id, host=self.host, port=self.port, models=dict(self.models))

    def stop(self) -> None:
        self._stop.set()
        if self._sock:
            try: self._sock.close()
            except OSError: pass
        if self._thread:
            self._thread.join(timeout=2.0)

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        conn.settimeout(30.0)
        try:
            ch = EncryptedPowerChannel.handshake_server(conn)
            req = ch.recv_msg()
            req_type = req.get("type")
            if req_type == "ping":
                ch.send_msg({"type": "pong", "peer_id": self.peer_id, "models": self.models})
                return

            allowed, reason = self.monitor.can_lend()
            if not allowed:
                ch.send_msg({"type": "paused", "status": reason, "peer_id": self.peer_id})
                return

            if self.vanish_mid_job:
                conn.close()
                return

            if req_type == "compute":
                job_kind = str(req.get("job_kind") or "compute")
                ok, res, err = self._compute_job(job_kind, req.get("payload") or {})
                allowed2, reason2 = self.monitor.can_lend()
                if not allowed2:
                    ch.send_msg({"type": "paused", "status": reason2, "peer_id": self.peer_id})
                    return
                self.jobs_served += 1
                ch.send_msg({"type": "result", "ok": ok, "peer_id": self.peer_id, "result": res, "error": err})
                record_power_privacy_event(
                    direction="lend", peer_id=str(req.get("borrower_id") or "peer"),
                    job_kind=job_kind, bytes_sent=ch.bytes_sent, bytes_received=ch.bytes_received,
                    encrypted=True, base_dir=self.base_dir,
                )
                return

            if req_type == "llm_infer":
                model = str(req.get("model") or "qwen2.5:3b")
                prompt = str(req.get("prompt") or "")
                if model not in self.models:
                    ch.send_msg({"type": "error", "error": f"Model {model} not available"})
                    return
                self._stream_llm(ch, model, prompt)
                self.jobs_served += 1
                record_power_privacy_event(
                    direction="lend", peer_id=str(req.get("borrower_id") or "peer"),
                    job_kind="llm_infer", bytes_sent=ch.bytes_sent, bytes_received=ch.bytes_received,
                    encrypted=True, base_dir=self.base_dir,
                )
                return

            ch.send_msg({"type": "error", "error": f"Unknown request type: {req_type}"})
        except Exception:
            pass
        finally:
            try: conn.close()
            except OSError: pass

    def _stream_llm(self, ch: EncryptedPowerChannel, model: str, prompt: str) -> None:
        if self.use_ollama:
            url = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/") + "/api/generate"
            body = json.dumps({
                "model": model, "prompt": prompt, "stream": True,
                "options": {"temperature": 0.2, "num_predict": 64},
            }).encode("utf-8")
            req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=25.0) as resp:
                    tok_count = 0
                    for raw_line in resp:
                        allowed, reason = self.monitor.can_lend()
                        if not allowed:
                            ch.send_msg({"type": "paused", "status": reason, "peer_id": self.peer_id})
                            return
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        chunk = json.loads(line)
                        tok = chunk.get("response", "")
                        if tok:
                            tok_count += 1
                            ch.send_msg({"type": "token", "text": tok})
                        if chunk.get("done"):
                            break
                    ch.send_msg({"type": "done", "peer_id": self.peer_id, "model": model, "model_hash": self.models.get(model, ""), "tokens": tok_count, "backend": "ollama"})
                    return
            except Exception:
                pass

        words = f"Encrypted peer ({self.peer_id}) answered: {prompt[:40]}".split()
        for w in words:
            allowed, reason = self.monitor.can_lend()
            if not allowed:
                ch.send_msg({"type": "paused", "status": reason, "peer_id": self.peer_id})
                return
            ch.send_msg({"type": "token", "text": w + " "})
        ch.send_msg({"type": "done", "peer_id": self.peer_id, "model": model, "model_hash": self.models.get(model, ""), "tokens": len(words), "backend": "peer_sim"})
