"""First-boot and on-demand local AI model fetcher with pinned SHA-256 hashes.

Downloads official Qwen2.5 GGUF models from Hugging Face with:
- Pinned SHA-256 verification from models_manifest.json before use
- Resumable HTTP Range downloads (.part files)
- Comfort budget awareness (pauses/paces when the PC is busy)
- Offline fallback to the bundled tiny model (qwen2.5:0.5b), retrying later
- Undo journal logging
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from sios.hardware import AdaptiveConfig, adapt, detect_hardware
from sios.paths import sios_home

MANIFEST_PATH = Path(__file__).with_name("models_manifest.json")

QWEN_TEMPLATE = '''{{- if .Messages }}
{{- if or .System .Tools }}<|im_start|>system
{{- if .System }}
{{ .System }}
{{- end }}
{{- if .Tools }}

# Tools

You may call one or more functions to assist with the user query.

You are provided with function signatures within <tools></tools> XML tags:
<tools>
{{- range .Tools }}
{"type": "function", "function": {{ .Function }}}
{{- end }}
</tools>

For each function call, return a json object with function name and arguments within <tool_call></tool_call> XML tags:
<tool_call>
{"name": <function-name>, "arguments": <args-json-object>}
</tool_call>
{{- end }}<|im_end|>
{{ end }}
{{- range $i, $_ := .Messages }}
{{- $last := eq (len (slice $.Messages $i)) 1 -}}
{{- if eq .Role "user" }}<|im_start|>user
{{ .Content }}<|im_end|>
{{ else if eq .Role "assistant" }}<|im_start|>assistant
{{ if .Content }}{{ .Content }}
{{- else if .ToolCalls }}<tool_call>
{{ range .ToolCalls }}{"name": "{{ .Function.Name }}", "arguments": {{ .Function.Arguments }}}
{{ end }}</tool_call>
{{- end }}{{ if not $last }}<|im_end|>
{{ end }}
{{- else if eq .Role "tool" }}<|im_start|>user
<tool_response>
{{ .Content }}
</tool_response><|im_end|>
{{ end }}
{{- if and (ne .Role "assistant") $last }}<|im_start|>assistant
{{ end }}
{{- end }}
{{- else }}
{{- if .System }}<|im_start|>system
{{ .System }}<|im_end|>
{{ end }}{{ if .Prompt }}<|im_start|>user
{{ .Prompt }}<|im_end|>
{{ end }}<|im_start|>assistant
{{ end }}{{ .Response }}{{ if .Response }}<|im_end|>{{ end }}'''


@dataclass
class ModelPart:
    filename: str
    url: str
    size_bytes: int
    sha256: str


@dataclass
class ModelSpec:
    name: str
    tier: str
    label: str
    repo: str
    filename: str
    size_bytes: int
    min_ram_gb: int
    offline_fallback: bool = False
    url: str | None = None
    sha256: str | None = None
    parts: list[ModelPart] = field(default_factory=list)

    def file_parts(self) -> list[ModelPart]:
        if self.parts:
            return list(self.parts)
        if self.url and self.sha256:
            return [ModelPart(self.filename, self.url, self.size_bytes, self.sha256)]
        return []

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FetchResult:
    status: str  # "already_installed" | "fetched" | "offline_fallback" | "dry_run" | "deferred_comfort" | "error"
    model: str
    message: str
    fallback_model: str = "qwen2.5:0.5b"
    verified_sha256: list[str] = field(default_factory=list)
    bytes_downloaded: int = 0
    retry_later: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_manifest(path: Path | None = None) -> dict[str, ModelSpec]:
    manifest_file = path or MANIFEST_PATH
    raw = json.loads(manifest_file.read_text(encoding="utf-8"))
    out: dict[str, ModelSpec] = {}
    for name, entry in (raw.get("models") or {}).items():
        parts = [
            ModelPart(
                filename=p["filename"],
                url=p["url"],
                size_bytes=int(p["size_bytes"]),
                sha256=str(p["sha256"]).lower(),
            )
            for p in (entry.get("parts") or [])
        ]
        out[name] = ModelSpec(
            name=name,
            tier=str(entry.get("tier") or "small"),
            label=str(entry.get("label") or name),
            repo=str(entry.get("repo") or ""),
            filename=str(entry.get("filename") or ""),
            size_bytes=int(entry.get("size_bytes") or 0),
            min_ram_gb=int(entry.get("min_ram_gb") or 2),
            offline_fallback=bool(entry.get("offline_fallback", False)),
            url=entry.get("url"),
            sha256=str(entry["sha256"]).lower() if entry.get("sha256") else None,
            parts=parts,
        )
    return out


def pick_model_for_hardware(
    profile: AdaptiveConfig | None = None,
    *,
    ram_gb: float | None = None,
    tier: str | None = None,
    manifest: dict[str, ModelSpec] | None = None,
) -> ModelSpec:
    specs = manifest if manifest is not None else load_manifest()
    if profile is None and tier is None:
        hw = detect_hardware()
        profile = adapt(hw)
        if ram_gb is None:
            ram_gb = getattr(hw, 'ram_mb', 8192) / 1024.0
    eff_tier = (tier or (profile.tier if profile else "standard")).lower()
    eff_ram = ram_gb if ram_gb is not None else 8.0

    # Use Model Scout hardware-fit ranking when no explicit legacy tier override was passed
    if tier is None and ram_gb is None and manifest is None:
        try:
            from sios.brain.catalog import load_fallback_catalog
            from sios.brain.fit import rank_candidates_for_hardware
            from sios.brain.manager import load_brain_state

            state = load_brain_state()
            pinned = state.get("pinned_model")
            if pinned and pinned in specs:
                return specs[pinned]
            ranked = rank_candidates_for_hardware(load_fallback_catalog(), detect_hardware())
            if ranked:
                best_id = ranked[0][0].id
                if best_id in specs:
                    return specs[best_id]
        except (ImportError, OSError, ValueError):
            pass

    # Fallback mapping for explicit tier/ram overrides and legacy manifests
    if eff_tier in {"nano", "tiny"} or eff_ram < 4.0:
        key = "qwen2.5:0.5b"
    elif eff_tier in {"lite", "small"} or eff_ram < 8.0:
        key = "qwen2.5:1.5b"
    elif eff_tier in {"performance", "large"} and eff_ram >= 16.0:
        key = "qwen2.5:7b"
    else:
        key = "qwen2.5:3b"

    return specs.get(key) or specs["qwen2.5:0.5b"]


def compute_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def verify_sha256(path: Path, expected_sha256: str) -> bool:
    if not path.is_file():
        return False
    return compute_sha256(path) == expected_sha256.strip().lower()


def _default_comfort_allows() -> bool:
    """Check SiOS comfort budget so background model fetches never lag the PC."""
    try:
        from sios.comfort.budget import compute
        from sios.comfort.sensors import sample

        budget = compute(sample())
        return bool(budget.allow_background)
    except (ImportError, OSError, ValueError):
        return True


def is_online(url: str = "https://huggingface.co", timeout: float = 4.0) -> bool:
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "SiOS/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 500
    except (OSError, ValueError, TimeoutError):
        return False


def download_resumable(
    url: str,
    dest: Path,
    expected_sha256: str,
    *,
    progress_cb: Callable[[int, int | None], None] | None = None,
    comfort_check: Callable[[], bool] | None = None,
    chunk_size: int = 256 * 1024,
    timeout: float = 30.0,
) -> int:
    """Download a file with HTTP Range resume and strict SHA-256 verification.

    Returns total bytes written during this call. Raises ValueError on SHA-256 mismatch.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and verify_sha256(dest, expected_sha256):
        return 0

    part_path = dest.with_suffix(dest.suffix + ".part")
    existing = part_path.stat().st_size if part_path.is_file() else 0

    headers = {"User-Agent": "SiOS-ModelFetcher/0.1"}
    if existing > 0:
        headers["Range"] = f"bytes={existing}-"

    req = urllib.request.Request(url, headers=headers)
    written = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        if existing > 0 and status == 200:
            # Server ignored Range; restart from 0
            existing = 0
            mode = "wb"
        elif existing > 0 and status == 206:
            mode = "ab"
        else:
            existing = 0
            mode = "wb"

        content_len = resp.headers.get("Content-Length")
        total = (existing + int(content_len)) if content_len and content_len.isdigit() else None

        with part_path.open(mode) as fh:
            chunks_since_check = 0
            while True:
                if comfort_check and chunks_since_check >= 16:
                    chunks_since_check = 0
                    if not comfort_check():
                        time.sleep(0.25)
                buf = resp.read(chunk_size)
                if not buf:
                    break
                fh.write(buf)
                written += len(buf)
                chunks_since_check += 1
                if progress_cb:
                    progress_cb(existing + written, total)

    actual = compute_sha256(part_path)
    if actual != expected_sha256.strip().lower():
        part_path.unlink(missing_ok=True)
        raise ValueError(
            f"SHA-256 mismatch for {dest.name}: expected {expected_sha256}, got {actual}"
        )

    part_path.replace(dest)
    return written


def build_modelfile(gguf_path: Path) -> str:
    return (
        f"FROM {gguf_path}\n"
        f'TEMPLATE """{QWEN_TEMPLATE}"""\n'
        'SYSTEM """You are SiOS, a calm, simple assistant that runs the computer for the user."""\n'
        'PARAMETER stop "<|im_start|>"\n'
        'PARAMETER stop "<|im_end|>"\n'
        "PARAMETER temperature 0.2\n"
    )


def import_into_ollama(model_name: str, gguf_path: Path) -> tuple[bool, str]:
    if not shutil.which("ollama"):
        return False, "ollama binary not found"
    with tempfile.NamedTemporaryFile("w", suffix=".Modelfile", delete=False, encoding="utf-8") as tf:
        tf.write(build_modelfile(gguf_path))
        mf_path = Path(tf.name)
    try:
        proc = subprocess.run(
            ["ollama", "create", model_name, "-f", str(mf_path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if proc.returncode == 0:
            return True, proc.stdout.strip() or f"Imported {model_name}"
        return False, (proc.stderr or proc.stdout).strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    finally:
        mf_path.unlink(missing_ok=True)


def _fetch_state_path(custom: Path | None = None) -> Path:
    return custom or (sios_home() / "model_fetch_state.json")


def save_fetch_state(data: dict[str, Any], path: Path | None = None) -> None:
    p = _fetch_state_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def load_fetch_state(path: Path | None = None) -> dict[str, Any]:
    p = _fetch_state_path(path)
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def _log_to_journal(action: str, summary: str, details: dict[str, Any]) -> None:
    try:
        from sios.journal import record

        record(action=action, summary=summary, undo=None, details=details)
    except (ImportError, OSError, ValueError):
        pass


def fetch_first_boot_model(
    *,
    dry_run: bool = False,
    offline: bool = False,
    tier: str | None = None,
    ram_gb: float | None = None,
    model_dir: Path | None = None,
    state_path: Path | None = None,
    installed_models: list[str] | None = None,
    progress_cb: Callable[[int, int | None], None] | None = None,
    respect_comfort: bool = True,
    import_ollama: bool = True,
    manifest: dict[str, ModelSpec] | None = None,
) -> FetchResult:
    """Detect hardware, pick the best pinned model, and fetch it if online."""
    spec = pick_model_for_hardware(tier=tier, ram_gb=ram_gb, manifest=manifest)
    target_dir = model_dir or (sios_home() / "models")

    if installed_models is None:
        try:
            from sios.llm import ollama_models

            installed_models = ollama_models() or []
        except (OSError, ValueError, RuntimeError):
            installed_models = []

    if spec.name in installed_models:
        save_fetch_state({"status": "ready", "model": spec.name, "pending_retry": False}, state_path)
        return FetchResult(
            status="already_installed",
            model=spec.name,
            message=f"{spec.name} is already installed and ready.",
        )

    if dry_run:
        return FetchResult(
            status="dry_run",
            model=spec.name,
            message=(
                f"Would fetch {spec.name} ({spec.size_bytes // (1024 * 1024)} MB) "
                f"from {spec.repo} and verify SHA-256."
            ),
        )

    if respect_comfort and not _default_comfort_allows():
        save_fetch_state(
            {"status": "deferred_comfort", "pending_model": spec.name, "pending_retry": True},
            state_path,
        )
        return FetchResult(
            status="deferred_comfort",
            model=spec.name,
            message="PC is busy; keeping offline fallback model and retrying later.",
            retry_later=True,
        )

    if offline or not is_online():
        save_fetch_state(
            {"status": "offline_fallback", "pending_model": spec.name, "pending_retry": True},
            state_path,
        )
        return FetchResult(
            status="offline_fallback",
            model=spec.name,
            message=(
                f"Offline — keeping tiny fallback model (qwen2.5:0.5b). "
                f"Will download {spec.name} when internet is available."
            ),
            retry_later=True,
        )

    parts = spec.file_parts()
    total_written = 0
    verified: list[str] = []
    downloaded_paths: list[Path] = []
    comfort_fn = _default_comfort_allows if respect_comfort else None

    try:
        for part in parts:
            dest = target_dir / part.filename
            written = download_resumable(
                part.url,
                dest,
                part.sha256,
                progress_cb=progress_cb,
                comfort_check=comfort_fn,
            )
            total_written += written
            verified.append(part.sha256)
            downloaded_paths.append(dest)
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        save_fetch_state(
            {"status": "offline_fallback", "pending_model": spec.name, "pending_retry": True, "error": str(exc)},
            state_path,
        )
        return FetchResult(
            status="offline_fallback",
            model=spec.name,
            message=f"Download interrupted ({exc}); keeping offline fallback and will resume later.",
            retry_later=True,
        )
    except ValueError as exc:
        _log_to_journal("model_fetch_rejected", str(exc), {"model": spec.name})
        return FetchResult(
            status="error",
            model=spec.name,
            message=str(exc),
            retry_later=True,
        )

    if import_ollama and downloaded_paths:
        ok, msg = import_into_ollama(spec.name, downloaded_paths[0])
        if not ok:
            return FetchResult(
                status="error",
                model=spec.name,
                message=f"Downloaded and verified {spec.name}, but Ollama import failed: {msg}",
                verified_sha256=verified,
                bytes_downloaded=total_written,
                retry_later=True,
            )

    save_fetch_state(
        {"status": "ready", "model": spec.name, "pending_retry": False, "sha256": verified},
        state_path,
    )
    _log_to_journal(
        "model_fetch",
        f"Fetched and verified {spec.name} from Hugging Face",
        {"model": spec.name, "repo": spec.repo, "sha256": verified, "bytes": total_written},
    )
    return FetchResult(
        status="fetched",
        model=spec.name,
        message=f"Downloaded, verified (SHA-256), and activated {spec.name}.",
        verified_sha256=verified,
        bytes_downloaded=total_written,
    )


# --- Voice model manifest & fetcher (Stage 5) ---

@dataclass
class VoiceModelSpec:
    name: str
    engine: str
    label: str
    repo: str
    license: str
    min_ram_gb: int
    size_bytes: int
    parts: list[ModelPart] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_voice_manifest(path: Path | None = None) -> dict[str, VoiceModelSpec]:
    manifest_file = path or MANIFEST_PATH
    raw = json.loads(manifest_file.read_text(encoding="utf-8"))
    out: dict[str, VoiceModelSpec] = {}
    for name, entry in (raw.get("voice_models") or {}).items():
        parts = [
            ModelPart(
                filename=p["filename"],
                url=p["url"],
                size_bytes=int(p["size_bytes"]),
                sha256=str(p["sha256"]).lower(),
            )
            for p in (entry.get("parts") or [])
        ]
        out[name] = VoiceModelSpec(
            name=name,
            engine=str(entry.get("engine") or ""),
            label=str(entry.get("label") or name),
            repo=str(entry.get("repo") or ""),
            license=str(entry.get("license") or ""),
            min_ram_gb=int(entry.get("min_ram_gb") or 1),
            size_bytes=int(entry.get("size_bytes") or 0),
            parts=parts,
        )
    return out


def fetch_voice_model(
    name: str = "supertonic-3",
    *,
    dest_dir: Path | None = None,
    dry_run: bool = False,
    manifest_path: Path | None = None,
    comfort_check: Callable[[], bool] | None = None,
    online_check: Callable[[], bool] | None = None,
    progress_cb: Callable[[int, int | None], None] | None = None,
) -> FetchResult:
    """Download and SHA-256 verify a pinned voice model (e.g. supertonic-3)."""
    specs = load_voice_manifest(manifest_path)
    if name not in specs:
        return FetchResult(status="error", model=name, message=f"Unknown voice model: {name}")
    spec = specs[name]
    target_dir = dest_dir or (sios_home() / "voice" / spec.engine)

    # Check if already installed and verified
    if spec.parts and all(verify_sha256(target_dir / p.filename, p.sha256) for p in spec.parts):
        return FetchResult(
            status="already_installed",
            model=name,
            message=f"{spec.label} is already installed and verified at {target_dir}.",
            verified_sha256=[p.sha256 for p in spec.parts],
        )

    if dry_run:
        return FetchResult(
            status="dry_run",
            model=name,
            message=f"Would fetch {spec.label} ({len(spec.parts)} files, {spec.size_bytes // (1024*1024)} MiB) into {target_dir}.",
            verified_sha256=[p.sha256 for p in spec.parts],
        )

    check_online = online_check or is_online
    if not check_online():
        return FetchResult(
            status="offline_fallback",
            model=name,
            message=f"Offline — keeping bundled Piper voice fallback; will retry fetching {name} later.",
            fallback_model="piper-en-clean",
            retry_later=True,
        )

    total_written = 0
    verified: list[str] = []
    check_comfort = comfort_check or _default_comfort_allows
    try:
        for part in spec.parts:
            dest = target_dir / part.filename
            total_written += download_resumable(
                part.url,
                dest,
                part.sha256,
                progress_cb=progress_cb,
                comfort_check=check_comfort,
            )
            verified.append(part.sha256)
    except Exception as exc:
        return FetchResult(
            status="error",
            model=name,
            message=f"Failed fetching {name}: {exc}",
            fallback_model="piper-en-clean",
            retry_later=True,
        )

    return FetchResult(
        status="fetched",
        model=name,
        message=f"Downloaded and verified {spec.label} ({len(verified)} files) into {target_dir}.",
        verified_sha256=verified,
        bytes_downloaded=total_written,
    )
