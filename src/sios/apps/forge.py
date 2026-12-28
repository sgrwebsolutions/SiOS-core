"""Sandboxed Local App Forge: offline generation, fail-closed bwrap verification,
sealed Ed25519 manifest signing, Preview-Before-Doing, and Rewind safety."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from sios.apps.forge_builders import build_offline_app_files
from sios.core.preview import PlannedFileOp, build_file_preview
from sios.paths import ensure_home, sios_home
from sios.rewind.store import RewindStore
from sios.security.broker import PermissionBroker
from sios.security.key_sealing import KeySealManager, KeyUnsealError

APP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
MANIFEST_FILENAME = "manifest.json"
FORGE_SCHEMA_VERSION = 1
SEALED_KEY_NAME = "app_forge_ed25519"
SEALED_KEY_PURPOSE = "app_forge_manifest_signing"

APP_CSP_HEADER = (
    "default-src 'self' 'unsafe-inline'; "
    "connect-src 'none'; "
    "img-src 'self' data:; "
    "object-src 'none'; "
    "frame-ancestors 'self'"
)

_WEB_FORBIDDEN_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:https?|wss?)://", re.IGNORECASE), "external URL (http/https/ws/wss) is forbidden in offline apps"),
    (re.compile(r"""(?:src|href|action|data)\s*=\s*["']\s*//""", re.IGNORECASE), "protocol-relative external URL (//...) is forbidden"),
    (re.compile(r"""url\(\s*["']?\s*//""", re.IGNORECASE), "protocol-relative CSS url(//...) is forbidden"),
    (re.compile(r"<script\b[^>]*\bsrc\s*=", re.IGNORECASE), "external <script src=...> tag is forbidden"),
    (re.compile(r"\bfetch\s*\("), "fetch() network call is forbidden in offline apps"),
    (re.compile(r"\bXMLHttpRequest\b"), "XMLHttpRequest is forbidden in offline apps"),
    (re.compile(r"\bWebSocket\b"), "WebSocket is forbidden in offline apps"),
    (re.compile(r"\bEventSource\b"), "EventSource is forbidden in offline apps"),
    (re.compile(r"\bsendBeacon\s*\("), "navigator.sendBeacon() is forbidden in offline apps"),
    (re.compile(r"\beval\s*\("), "eval() is forbidden"),
    (re.compile(r"\bnew\s+Function\s*\("), "new Function() is forbidden"),
)

_PY_FORBIDDEN_MODULES: frozenset[str] = frozenset(
    {
        "urllib",
        "http",
        "socket",
        "ssl",
        "requests",
        "httpx",
        "aiohttp",
        "ftplib",
        "smtplib",
        "poplib",
        "imaplib",
        "telnetlib",
        "xmlrpc",
        "webbrowser",
        "subprocess",
        "pty",
        "ctypes",
        "cffi",
        "importlib",
    }
)

_PY_FORBIDDEN_CALLS: frozenset[str] = frozenset(
    {"eval", "exec", "compile", "__import__", "system", "popen", "execv", "execve", "execl", "spawnv"}
)

_PY_FORBIDDEN_TEXT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:https?|wss?)://", re.IGNORECASE), "external URL is forbidden in offline Python apps"),
    (re.compile(r"(?:~|\$HOME|/)?\.ssh\b"), "access to ~/.ssh is forbidden"),
    (re.compile(r"(?:~|\$HOME|/)?\.gnupg\b"), "access to ~/.gnupg is forbidden"),
    (re.compile(r"(?:~|\$HOME|/)?\.aws\b"), "access to ~/.aws is forbidden"),
    (re.compile(r"/etc/shadow|/etc/passwd"), "access to /etc/shadow or /etc/passwd is forbidden"),
    (re.compile(r"\bid_(?:rsa|ed25519|ecdsa)\b"), "access to SSH private keys is forbidden"),
    (re.compile(r"\.sealed\.json|security/keys"), "access to SiOS sealed key envelopes is forbidden"),
)


@dataclass
class SafetyReport:
    ok: bool
    violations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SandboxCheckResult:
    ok: bool
    backend: str
    output: str = ""
    error: str = ""
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AppVerifyResult:
    ok: bool
    app_id: str
    reason: str
    files_checked: int = 0
    signer_pubkey: str = ""
    manifest: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ForgeResult:
    ok: bool
    app_id: str
    title: str
    kind: str
    error: str = ""
    app_dir: str = ""
    generator: str = ""
    safety: SafetyReport = field(default_factory=lambda: SafetyReport(ok=False))
    sandbox: SandboxCheckResult = field(default_factory=lambda: SandboxCheckResult(ok=False, backend="none"))
    manifest: dict[str, Any] = field(default_factory=dict)
    preview: dict[str, Any] = field(default_factory=dict)
    rewind_snapshot_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "app_id": self.app_id,
            "title": self.title,
            "kind": self.kind,
            "error": self.error,
            "app_dir": self.app_dir,
            "generator": self.generator,
            "safety": self.safety.to_dict(),
            "sandbox": self.sandbox.to_dict(),
            "manifest": self.manifest,
            "preview": self.preview,
            "rewind_snapshot_id": self.rewind_snapshot_id,
        }


def is_valid_app_id(app_id: str) -> bool:
    return bool(isinstance(app_id, str) and APP_ID_RE.match(app_id))


def slugify_app_id(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    if not slug:
        slug = f"app-{int(time.time()) % 100000}"
    if not slug[0].isalnum():
        slug = "a-" + slug
    return slug[:48].rstrip("-_") or "local-app"


def _derive_title(prompt: str) -> str:
    cleaned = re.sub(r"\s+", " ", (prompt or "").strip())
    if not cleaned:
        return "Local Mini-App"
    words = cleaned.split(" ")[:6]
    title = " ".join(words).strip(" .,:;!?")
    return title[:60] if title else "Local Mini-App"


def _is_safe_relpath(rel: str) -> bool:
    if not rel or rel.startswith("/") or "\\" in rel or "\x00" in rel:
        return False
    parts = Path(rel).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        return False
    if rel == MANIFEST_FILENAME:
        return False
    return True


def _check_python_ast(rel: str, content: str, violations: list[str]) -> None:
    try:
        tree = ast.parse(content, filename=rel)
    except SyntaxError as exc:
        violations.append(f"{rel}: Python syntax error: {exc.msg}")
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                if top in _PY_FORBIDDEN_MODULES:
                    violations.append(f"{rel}: forbidden import '{alias.name}'")
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".", 1)[0]
            if top in _PY_FORBIDDEN_MODULES:
                violations.append(f"{rel}: forbidden import from '{node.module}'")
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id in _PY_FORBIDDEN_CALLS:
                violations.append(f"{rel}: forbidden call '{fn.id}()'")
            elif isinstance(fn, ast.Attribute) and fn.attr in _PY_FORBIDDEN_CALLS:
                violations.append(f"{rel}: forbidden attribute call '.{fn.attr}()'")


def analyze_app_safety(files: dict[str, str], kind: str) -> SafetyReport:
    """Fail-closed static safety analyzer for offline web and Python apps."""
    violations: list[str] = []
    if kind not in ("web", "python"):
        return SafetyReport(ok=False, violations=[f"unsupported app kind: {kind}"])
    if not files:
        return SafetyReport(ok=False, violations=["app bundle has no files"])

    expected_entry = "index.html" if kind == "web" else "main.py"
    if expected_entry not in files:
        violations.append(f"missing required entry file '{expected_entry}'")

    for rel, content in sorted(files.items()):
        if not _is_safe_relpath(rel):
            violations.append(f"unsafe relative file path: '{rel}'")
            continue
        if not isinstance(content, str):
            violations.append(f"{rel}: file content must be text")
            continue
        ext = Path(rel).suffix.lower()
        if kind == "web" or ext in (".html", ".htm", ".js", ".css", ".svg"):
            for pat, msg in _WEB_FORBIDDEN_PATTERNS:
                if pat.search(content):
                    violations.append(f"{rel}: {msg}")
        if kind == "python" or ext == ".py":
            _check_python_ast(rel, content, violations)
            for pat, msg in _PY_FORBIDDEN_TEXT_PATTERNS:
                if pat.search(content):
                    violations.append(f"{rel}: {msg}")

    return SafetyReport(ok=(len(violations) == 0), violations=violations)


def _build_bwrap_cmd(bwrap: str, stage_dir: Path, inner_cmd: list[str]) -> list[str]:
    cmd: list[str] = [
        bwrap,
        "--unshare-net",
        "--unshare-ipc",
        "--unshare-uts",
        "--die-with-parent",
        "--new-session",
    ]
    ro_paths = ["/usr", "/lib", "/lib64", "/bin", "/etc/ld.so.cache"]
    for prefix in (sys.prefix, sys.base_prefix):
        p = str(Path(prefix).resolve())
        if p and not any(p == existing or p.startswith(existing + "/") for existing in ro_paths):
            ro_paths.append(p)
    for rp in ro_paths:
        if os.path.exists(rp):
            cmd.extend(["--ro-bind", rp, rp])
    cmd.extend(
        [
            "--proc", "/proc",
            "--dev", "/dev",
            "--tmpfs", "/tmp",
            "--ro-bind", str(stage_dir.resolve()), "/app",
            "--chdir", "/app",
            "--clearenv",
            "--setenv", "PATH", "/usr/bin:/bin",
            "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            "--setenv", "HOME", "/tmp",
            "--",
            *inner_cmd,
        ]
    )
    return cmd


_WEB_VERIFY_SCRIPT = r"""
import json, pathlib, sys
from html.parser import HTMLParser

class _Checker(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = set()
        self.external_scripts = []
    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        self.tags.add(t)
        if t == "script":
            for k, v in attrs:
                if k.lower() == "src":
                    self.external_scripts.append(v or "")

html_path = pathlib.Path("/app/index.html")
if not html_path.is_file():
    sys.stderr.write("missing /app/index.html\n")
    sys.exit(2)
text = html_path.read_text(encoding="utf-8")
if not text.strip():
    sys.stderr.write("empty /app/index.html\n")
    sys.exit(3)
chk = _Checker()
chk.feed(text)
chk.close()
missing = [t for t in ("html", "head", "body") if t not in chk.tags]
if missing:
    sys.stderr.write("missing HTML tags: " + ",".join(missing) + "\n")
    sys.exit(4)
if chk.external_scripts:
    sys.stderr.write("external script src forbidden\n")
    sys.exit(5)
print(json.dumps({"ok": True, "tags": sorted(chk.tags), "bytes": len(text.encode("utf-8"))}))
""".strip()

_PY_VERIFY_SCRIPT = """
import py_compile, runpy, sys
py_compile.compile("/app/main.py", cfile="/tmp/main.pyc", doraise=True)
sys.argv = ["/app/main.py", "--smoke-test"]
runpy.run_path("/app/main.py", run_name="__main__")
""".strip()


def verify_in_bwrap(
    stage_dir: Path,
    kind: str,
    *,
    timeout_s: float = 12.0,
    bwrap_bin: str | None = None,
) -> SandboxCheckResult:
    """Verify an app bundle inside a fail-closed Bubblewrap (--unshare-net) sandbox."""
    t0 = time.monotonic()
    bwrap = bwrap_bin if bwrap_bin is not None else shutil.which("bwrap")
    if not bwrap or not os.path.isfile(bwrap):
        return SandboxCheckResult(
            ok=False,
            backend="missing",
            error="Bubblewrap (bwrap) binary not found; failing closed.",
            duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
        )

    if kind == "web":
        inner = [sys.executable, "-I", "-c", _WEB_VERIFY_SCRIPT]
    elif kind == "python":
        inner = [sys.executable, "-I", "-c", _PY_VERIFY_SCRIPT]
    else:
        return SandboxCheckResult(ok=False, backend="bwrap", error=f"unsupported kind: {kind}")

    cmd = _build_bwrap_cmd(bwrap, stage_dir, inner)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired:
        return SandboxCheckResult(
            ok=False,
            backend="bwrap",
            error=f"bwrap sandbox verification timed out after {timeout_s}s",
            duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
        )
    except OSError as exc:
        return SandboxCheckResult(
            ok=False,
            backend="bwrap",
            error=f"failed to launch bwrap: {exc}",
            duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
        )

    elapsed = round((time.monotonic() - t0) * 1000.0, 2)
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        return SandboxCheckResult(
            ok=False,
            backend="bwrap",
            output=out[:400],
            error=err[:400] or f"bwrap exited with code {proc.returncode}",
            duration_ms=elapsed,
        )
    return SandboxCheckResult(ok=True, backend="bwrap", output=out[:400], duration_ms=elapsed)


def _canonical_manifest_bytes(manifest: dict[str, Any]) -> bytes:
    unsigned = {k: v for k, v in manifest.items() if k != "signature"}
    return json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class AppForge:
    """Sandboxed Local App Forge with sealed Ed25519 signing, Preview, and Rewind."""

    def __init__(self, home: Path | None = None, *, bwrap_bin: str | None = None) -> None:
        if home is None:
            ensure_home()
            self.home = sios_home()
        else:
            self.home = Path(home)
        self.apps_dir = self.home / "apps"
        self.apps_dir.mkdir(parents=True, exist_ok=True)
        self._bwrap_bin = bwrap_bin

    def _seal_manager(self) -> KeySealManager:
        return KeySealManager(base_dir=self.home)

    def _get_or_create_signing_seed(self) -> bytearray:
        mgr = self._seal_manager()
        try:
            raw = mgr.unseal_key(SEALED_KEY_NAME, purpose=SEALED_KEY_PURPOSE)
            if len(raw) == 32:
                return bytearray(raw)
        except KeyUnsealError:
            pass
        seed = os.urandom(32)
        mgr.seal_key(SEALED_KEY_NAME, seed, purpose=SEALED_KEY_PURPOSE)
        return bytearray(seed)

    def _get_node_pubkey(self) -> str | None:
        mgr = self._seal_manager()
        try:
            raw = mgr.unseal_key(SEALED_KEY_NAME, purpose=SEALED_KEY_PURPOSE)
        except KeyUnsealError:
            return None
        buf = bytearray(raw)
        try:
            if len(buf) != 32:
                return None
            pub = Ed25519PrivateKey.from_private_bytes(bytes(buf)).public_key()
            return pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
        finally:
            for i in range(len(buf)):
                buf[i] = 0

    def _sign_manifest(self, manifest_unsigned: dict[str, Any]) -> dict[str, Any]:
        seed_buf = self._get_or_create_signing_seed()
        try:
            priv = Ed25519PrivateKey.from_private_bytes(bytes(seed_buf))
            pub_hex = priv.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            ).hex()
            signed = dict(manifest_unsigned)
            signed["alg"] = "ed25519"
            signed["signer_pubkey"] = pub_hex
            sig = priv.sign(_canonical_manifest_bytes(signed)).hex()
            signed["signature"] = sig
            return signed
        finally:
            for i in range(len(seed_buf)):
                seed_buf[i] = 0

    def _create_rewind_checkpoint(self, label: str) -> str:
        try:
            store = RewindStore(self.home / "rewind")
            snap = store.create_snapshot(
                {"apps": self.apps_dir},
                trigger="manual",
                label=label,
            )
            return str(snap.id)
        except (OSError, RuntimeError, ValueError):
            return ""

    def _choose_app_id(self, requested_id: str | None, title: str) -> str:
        if requested_id is not None:
            return requested_id.strip().lower()
        base = slugify_app_id(title)
        if not (self.apps_dir / base).exists():
            return base
        for n in range(2, 1000):
            cand = f"{base[:42]}-{n}"
            if not (self.apps_dir / cand).exists():
                return cand
        return f"{base[:36]}-{int(time.time()) % 100000}"

    def forge_app(
        self,
        prompt: str,
        *,
        kind: str = "web",
        title: str | None = None,
        app_id: str | None = None,
        use_llm: bool = False,
        files_override: dict[str, str] | None = None,
    ) -> ForgeResult:
        """Build, statically analyze, bwrap-verify, sign, snapshot, and install a local app."""
        clean_prompt = (prompt or "").strip()
        app_title = (title or "").strip() or _derive_title(clean_prompt)
        chosen_id = self._choose_app_id(app_id, app_title)
        if not is_valid_app_id(chosen_id):
            return ForgeResult(
                ok=False,
                app_id=chosen_id,
                title=app_title,
                kind=kind,
                error=f"invalid app_id '{chosen_id}' (must match ^[a-z0-9][a-z0-9_-]{{0,63}}$)",
            )

        if files_override is not None:
            files = dict(files_override)
            generator = "custom_bundle"
        else:
            files, generator = build_offline_app_files(
                clean_prompt, title=app_title, kind=kind, use_llm=use_llm
            )

        safety = analyze_app_safety(files, kind)
        if not safety.ok:
            return ForgeResult(
                ok=False,
                app_id=chosen_id,
                title=app_title,
                kind=kind,
                generator=generator,
                safety=safety,
                error="static safety check failed: " + "; ".join(safety.violations[:5]),
            )

        with tempfile.TemporaryDirectory(prefix="sios-forge-stage-") as td:
            stage = Path(td)
            for rel, content in files.items():
                dest = stage / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")
            sandbox = verify_in_bwrap(stage, kind, bwrap_bin=self._bwrap_bin)

        if not sandbox.ok:
            return ForgeResult(
                ok=False,
                app_id=chosen_id,
                title=app_title,
                kind=kind,
                generator=generator,
                safety=safety,
                sandbox=sandbox,
                error=f"bwrap sandbox verification failed: {sandbox.error}",
            )

        file_hashes = {rel: _sha256_bytes(content.encode("utf-8")) for rel, content in sorted(files.items())}
        entry = "index.html" if kind == "web" else "main.py"
        manifest = self._sign_manifest(
            {
                "schema_version": FORGE_SCHEMA_VERSION,
                "app_id": chosen_id,
                "title": app_title,
                "description": clean_prompt[:240],
                "kind": kind,
                "entry": entry,
                "generator": generator,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "files": file_hashes,
            }
        )
        manifest_text = json.dumps(manifest, indent=2, sort_keys=True) + "\n"

        target_dir = self.apps_dir / chosen_id
        planned_ops = [
            PlannedFileOp(op="create", path=str(target_dir / rel), new_content=content)
            for rel, content in sorted(files.items())
        ]
        planned_ops.append(
            PlannedFileOp(op="create", path=str(target_dir / MANIFEST_FILENAME), new_content=manifest_text)
        )
        preview = build_file_preview(
            planned_ops,
            title=f"Install local app '{chosen_id}'",
            rewind_base_dir=self.home / "rewind",
        )
        rewind_id = self._create_rewind_checkpoint(f"App Forge install: {chosen_id}")

        tmp_install = self.apps_dir / f".tmp-{chosen_id}-{os.getpid()}-{int(time.time() * 1000)}"
        try:
            tmp_install.mkdir(parents=True, exist_ok=True)
            for rel, content in files.items():
                dest = tmp_install / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")
            (tmp_install / MANIFEST_FILENAME).write_text(manifest_text, encoding="utf-8")
            if target_dir.exists():
                shutil.rmtree(target_dir)
            tmp_install.replace(target_dir)
        except OSError as exc:
            if tmp_install.exists():
                shutil.rmtree(tmp_install, ignore_errors=True)
            return ForgeResult(
                ok=False,
                app_id=chosen_id,
                title=app_title,
                kind=kind,
                generator=generator,
                safety=safety,
                sandbox=sandbox,
                error=f"failed to write app bundle: {exc}",
            )

        ver = self.verify_app(chosen_id)
        if not ver.ok:
            return ForgeResult(
                ok=False,
                app_id=chosen_id,
                title=app_title,
                kind=kind,
                generator=generator,
                safety=safety,
                sandbox=sandbox,
                error=f"post-install verification failed: {ver.reason}",
            )

        return ForgeResult(
            ok=True,
            app_id=chosen_id,
            title=app_title,
            kind=kind,
            app_dir=str(target_dir),
            generator=generator,
            safety=safety,
            sandbox=sandbox,
            manifest=manifest,
            preview=preview.to_dict(),
            rewind_snapshot_id=rewind_id,
        )

    def verify_app(self, app_id: str, *, require_node_key: bool = True) -> AppVerifyResult:
        """Verify manifest Ed25519 signature and SHA-256 of every file in the app bundle."""
        if not is_valid_app_id(app_id):
            return AppVerifyResult(ok=False, app_id=str(app_id), reason="invalid app_id")
        app_dir = self.apps_dir / app_id
        if app_dir.is_symlink() or not app_dir.is_dir():
            return AppVerifyResult(ok=False, app_id=app_id, reason="app not found")

        manifest_path = app_dir / MANIFEST_FILENAME
        if manifest_path.is_symlink() or not manifest_path.is_file():
            return AppVerifyResult(ok=False, app_id=app_id, reason="missing manifest.json")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            return AppVerifyResult(ok=False, app_id=app_id, reason=f"corrupt manifest.json: {exc}")

        if not isinstance(manifest, dict):
            return AppVerifyResult(ok=False, app_id=app_id, reason="manifest must be a JSON object")
        if manifest.get("app_id") != app_id:
            return AppVerifyResult(ok=False, app_id=app_id, reason="manifest app_id mismatch")
        if manifest.get("alg") != "ed25519":
            return AppVerifyResult(ok=False, app_id=app_id, reason="unsupported signature algorithm")

        pub_hex = str(manifest.get("signer_pubkey") or "")
        sig_hex = str(manifest.get("signature") or "")
        if not pub_hex or not sig_hex:
            return AppVerifyResult(ok=False, app_id=app_id, reason="missing signature or signer_pubkey")

        if require_node_key:
            node_pub = self._get_node_pubkey()
            if not node_pub or pub_hex != node_pub:
                return AppVerifyResult(
                    ok=False,
                    app_id=app_id,
                    reason="signer_pubkey does not match node sealed Ed25519 key",
                    signer_pubkey=pub_hex,
                )

        try:
            pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub_hex))
            pub.verify(bytes.fromhex(sig_hex), _canonical_manifest_bytes(manifest))
        except (InvalidSignature, ValueError, TypeError):
            return AppVerifyResult(
                ok=False,
                app_id=app_id,
                reason="invalid Ed25519 manifest signature",
                signer_pubkey=pub_hex,
            )

        files_map = manifest.get("files")
        if not isinstance(files_map, dict) or not files_map:
            return AppVerifyResult(ok=False, app_id=app_id, reason="manifest has no signed files")

        app_root_resolved = app_dir.resolve()
        checked = 0
        expected_rels: set[str] = set()
        for rel, expected_sha in files_map.items():
            if not isinstance(rel, str) or not _is_safe_relpath(rel):
                return AppVerifyResult(ok=False, app_id=app_id, reason=f"unsafe file path in manifest: {rel}")
            fpath = app_dir / rel
            if fpath.is_symlink() or not fpath.is_file():
                return AppVerifyResult(ok=False, app_id=app_id, reason=f"missing or symlinked file: {rel}")
            resolved = fpath.resolve()
            if app_root_resolved not in resolved.parents:
                return AppVerifyResult(ok=False, app_id=app_id, reason=f"path escapes app root: {rel}")
            actual_sha = _sha256_bytes(fpath.read_bytes())
            if actual_sha != str(expected_sha):
                return AppVerifyResult(
                    ok=False,
                    app_id=app_id,
                    reason=f"SHA-256 mismatch for '{rel}' (tampering detected)",
                    signer_pubkey=pub_hex,
                )
            expected_rels.add(rel)
            checked += 1

        # Reject any unsigned extra files present in the app bundle
        for p in app_dir.rglob("*"):
            if p.is_symlink():
                return AppVerifyResult(ok=False, app_id=app_id, reason=f"symlink forbidden in app bundle: {p.name}")
            if p.is_file():
                rel = p.relative_to(app_dir).as_posix()
                if rel != MANIFEST_FILENAME and rel not in expected_rels:
                    return AppVerifyResult(
                        ok=False,
                        app_id=app_id,
                        reason=f"unsigned extra file detected: '{rel}'",
                        signer_pubkey=pub_hex,
                    )

        return AppVerifyResult(
            ok=True,
            app_id=app_id,
            reason="verified",
            files_checked=checked,
            signer_pubkey=pub_hex,
            manifest=manifest,
        )

    def resolve_verified_file(self, app_id: str, subpath: str = "") -> tuple[int, Path | None, str]:
        """Verify an app and safely resolve a file subpath inside it.

        Returns (http_status, file_path_or_none, error_reason).
        """
        if not is_valid_app_id(app_id):
            return 400, None, "invalid app_id"
        ver = self.verify_app(app_id)
        if not ver.ok:
            status = 404 if ver.reason == "app not found" else 403
            return status, None, ver.reason

        rel = (subpath or "").lstrip("/")
        if not rel:
            rel = str(ver.manifest.get("entry") or "index.html")
        if not _is_safe_relpath(rel):
            return 400, None, "invalid subpath"

        app_dir = (self.apps_dir / app_id).resolve()
        cand = self.apps_dir / app_id / rel
        if cand.is_symlink():
            return 403, None, "symlink forbidden"
        target = cand.resolve()
        if app_dir not in target.parents or not target.is_file():
            return 404, None, "file not found"
        return 200, target, ""

    def list_apps(self) -> list[dict[str, Any]]:
        """List installed forged apps with live cryptographic verification status."""
        results: list[dict[str, Any]] = []
        if not self.apps_dir.is_dir():
            return results
        for entry in sorted(self.apps_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_dir() or entry.is_symlink() or entry.name.startswith("."):
                continue
            manifest_path = entry / MANIFEST_FILENAME
            if not manifest_path.is_file():
                continue
            app_id = entry.name
            ver = self.verify_app(app_id)
            title = app_id
            kind = "web"
            created_at = ""
            if ver.manifest:
                title = str(ver.manifest.get("title") or app_id)
                kind = str(ver.manifest.get("kind") or "web")
                created_at = str(ver.manifest.get("created_at") or "")
            else:
                try:
                    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        title = str(raw.get("title") or app_id)
                        kind = str(raw.get("kind") or "web")
                        created_at = str(raw.get("created_at") or "")
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                    pass
            results.append(
                {
                    "app_id": app_id,
                    "title": title,
                    "kind": kind,
                    "created_at": created_at,
                    "verified": ver.ok,
                    "verify_reason": ver.reason,
                    "url": f"/apps/{app_id}/" if kind == "web" else "",
                }
            )
        return results

    def remove_app(self, app_id: str, *, broker: PermissionBroker | None = None) -> dict[str, Any]:
        """Remove an installed app, gated fail-closed by PermissionBroker + Rewind checkpoint."""
        if not is_valid_app_id(app_id):
            return {"ok": False, "app_id": str(app_id), "error": "invalid app_id"}
        app_dir = self.apps_dir / app_id
        if app_dir.is_symlink() or not app_dir.is_dir():
            return {"ok": False, "app_id": app_id, "error": "app not found"}

        active_broker = broker if broker is not None else PermissionBroker(confirm=None, base_dir=self.home)
        decision = active_broker.authorize(
            "app_remove",
            "confirm",
            {"app_id": app_id},
            f"remove installed local app '{app_id}'",
        )
        if not decision.allowed:
            return {"ok": False, "app_id": app_id, "error": decision.reason, "denied": True}

        rewind_id = self._create_rewind_checkpoint(f"Pre-remove local app: {app_id}")
        shutil.rmtree(app_dir)
        return {"ok": True, "app_id": app_id, "rewind_snapshot_id": rewind_id}

    def launch_app(self, app_id: str, *, simulate: bool = False) -> dict[str, Any]:
        """Verify and launch an installed local app (zero root, no shell=True)."""
        from sios.security.guard import is_secret_path

        if not is_valid_app_id(app_id):
            return {"ok": False, "app_id": str(app_id), "error": "invalid app_id"}
        ver = self.verify_app(app_id)
        if not ver.ok:
            return {
                "ok": False,
                "app_id": app_id,
                "error": f"app verification failed: {ver.reason}",
            }
        manifest = ver.manifest or {}
        title = str(manifest.get("title") or app_id)
        kind = str(manifest.get("kind") or "web")
        entry_rel = str(manifest.get("entry") or ("index.html" if kind == "web" else "main.py"))
        status, entry_path, err = self.resolve_verified_file(app_id, entry_rel)
        if status != 200 or entry_path is None:
            return {"ok": False, "app_id": app_id, "title": title, "error": err or "entry file missing"}
        blocked, why = is_secret_path(entry_path)
        if blocked:
            return {"ok": False, "app_id": app_id, "title": title, "error": why}
        do_sim = simulate or os.environ.get("SIOS_FORGE_OPEN_SIMULATE", "").strip().lower() in {"1", "true", "yes"}
        if do_sim:
            return {
                "ok": True,
                "simulated": True,
                "app_id": app_id,
                "title": title,
                "kind": kind,
                "entry_path": str(entry_path),
                "message": f"Opening {title} for you.",
            }
        cmd = [sys.executable, str(entry_path)] if kind == "cli" else ["xdg-open", str(entry_path)]
        if kind != "cli" and not shutil.which("xdg-open"):
            return {
                "ok": True,
                "simulated": True,
                "app_id": app_id,
                "title": title,
                "kind": kind,
                "entry_path": str(entry_path),
                "message": f"{title} is ready at {entry_path}.",
            }
        try:
            subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            return {"ok": False, "app_id": app_id, "title": title, "error": str(exc)}
        return {
            "ok": True,
            "simulated": False,
            "app_id": app_id,
            "title": title,
            "kind": kind,
            "entry_path": str(entry_path),
            "message": f"Opening {title} for you.",
        }
