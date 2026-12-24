"""Minimal stdlib reference HTTPS/HTTP Hive mirror & append-only relay.

Serves static, pull-only endpoints:
  GET  /health            -> {"ok": true, "size": N, "head": "...", "merkle_root": "..."}
  GET  /head.json         -> {"size": N, "head": "...", "merkle_root": "...", "entries": [...], "heads": [...]}
  GET  /entries/<file>    -> raw entry JSON
  GET  /heads/<file>      -> raw signed head JSON

And a validated append-only submit endpoint (for Full bees):
  POST /submit            -> validates signature, scope, privacy, injection and rate limit;
                             appends to the HiveLog and returns 201 + entry JSON.
                             Never modifies or deletes existing entries.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from sios.ants import quorum
from sios.ants.log import HiveLog
from sios.ants.packet import MAX_PACKET_BYTES, check_signature, packet_id
from sios.ants.scrub import injection_findings, privacy_findings
from sios.ants.verifier import static_checks


def validate_submission(log: HiveLog, packet: dict[str, Any]) -> tuple[bool, str]:
    """Validate an incoming packet before appending it to the relay's log."""
    ok, why = check_signature(packet)
    if not ok:
        return False, why
    ptype = packet.get("type")
    if ptype in {"improvement", "recipe"}:
        ok, why = static_checks(packet)
        if not ok:
            return False, why
    else:
        body = packet.get("body") or {}
        if injection_findings(body):
            return False, "packet contains instruction-like text"
        if privacy_findings(body):
            return False, "packet contains personal data"
    # Enforce per-author daily rate limit before appending.
    limits = {
        "improvement": quorum.MAX_IMPROVEMENTS_PER_AUTHOR_PER_DAY,
        "recipe": quorum.MAX_IMPROVEMENTS_PER_AUTHOR_PER_DAY,
        "verification": quorum.MAX_VERIFICATIONS_PER_AUTHOR_PER_DAY,
        "bulletin": quorum.MAX_BULLETIN_PER_AUTHOR_PER_DAY,
        "applied": quorum.MAX_APPLIED_PER_AUTHOR_PER_DAY,
    }
    limit = limits.get(str(ptype))
    if limit is not None:
        day = str(packet.get("time", ""))
        author = str(packet.get("author", ""))
        count = sum(1 for _, p in log.packets(str(ptype)) if p.get("author") == author and p.get("time") == day)
        if count >= limit:
            return False, "daily rate limit exceeded for this author"
    return True, ""


def _safe_filename(name: str) -> bool:
    return bool(name) and "/" not in name and "\\" not in name and ".." not in name and name.endswith(".json")


def make_handler(log: HiveLog, lock: threading.Lock) -> type[BaseHTTPRequestHandler]:
    class RelayHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # quiet by default

        def _send_json(self, code: int, payload: Any) -> None:
            data = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/health":
                size, head, root = log.head()
                self._send_json(200, {"ok": True, "size": size, "head": head, "merkle_root": root})
                return
            if path == "/head.json":
                log.ensure()
                size, head, root = log.head()
                entries = sorted(p.name for p in log.entries_dir.glob("*.json"))
                heads = sorted(p.name for p in log.heads_dir.glob("*.json"))
                self._send_json(
                    200,
                    {"size": size, "head": head, "merkle_root": root, "entries": entries, "heads": heads},
                )
                return
            if path.startswith("/entries/"):
                name = path[len("/entries/"):]
                file_path = log.entries_dir / name
                if not _safe_filename(name) or not file_path.is_file():
                    self._send_json(404, {"error": "entry not found"})
                    return
                raw = file_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if path.startswith("/heads/"):
                name = path[len("/heads/"):]
                file_path = log.heads_dir / name
                if not _safe_filename(name) or not file_path.is_file():
                    self._send_json(404, {"error": "head not found"})
                    return
                raw = file_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path != "/submit":
                self._send_json(404, {"error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"error": "invalid Content-Length"})
                return
            if length <= 0 or length > MAX_PACKET_BYTES + 4096:
                self._send_json(400, {"error": "packet size out of bounds"})
                return
            body = self.rfile.read(length)
            try:
                packet = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "invalid JSON"})
                return
            if not isinstance(packet, dict):
                self._send_json(400, {"error": "packet must be a JSON object"})
                return
            with lock:
                ok, why = validate_submission(log, packet)
                if not ok:
                    self._send_json(400, {"error": why})
                    return
                # Deduplicate identical packet ids.
                pid = packet_id(packet)
                for e in log.entries():
                    if e.get("packet_id") == pid:
                        self._send_json(200, {"status": "duplicate", "entry": e})
                        return
                entry = log.append(packet)
            self._send_json(201, {"status": "appended", "entry": entry})

    return RelayHandler


class HiveRelay:
    """In-process or standalone stdlib Hive relay server."""

    def __init__(self, log_dir: Path | str, host: str = "127.0.0.1", port: int = 0) -> None:
        self.log = HiveLog(log_dir)
        self.log.ensure()
        self.lock = threading.Lock()
        self.server = ThreadingHTTPServer((host, port), make_handler(self.log, self.lock))
        self.host, self.port = self.server.server_address[:2]
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> str:
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        return self.url

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        if self._thread:
            self._thread.join(timeout=3)
