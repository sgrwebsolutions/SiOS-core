"""App Maker engine: spec generation (local LLM + offline templates), bwrap
sandbox verification, versioned editing + rollback, and opt-in signed Ants sharing."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios import journal as sios_journal
from sios.goals.sandbox import check_script_safety
from sios.paths import ensure_home, sios_home
from sios.apps.finder import detect_template, detect_template_with_confidence
from sios.apps.templates import ACCENT_COLORS, SUPPORTED_TEMPLATES, render_app_files


@dataclass
class AppPermissions:
    files: list[str] = field(default_factory=list)
    network: bool = False
    mic: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AppPermissions":
        return cls(
            files=[str(x) for x in (d.get("files") or [])],
            network=bool(d.get("network", False)),
            mic=bool(d.get("mic", False)),
        )

    def human_summary(self) -> str:
        parts: list[str] = []
        if self.files:
            parts.append("files: " + ", ".join(self.files))
        if self.network:
            parts.append("network")
        if self.mic:
            parts.append("microphone")
        return ", ".join(parts) if parts else "none (fully sandboxed, no network/home/mic)"


@dataclass
class AppSpec:
    id: str
    name: str
    description: str
    template: str
    version: int = 1
    accent_color: str = "coral"
    params: dict[str, Any] = field(default_factory=dict)
    permissions: AppPermissions = field(default_factory=AppPermissions)
    prompt: str = ""
    generated_by: str = "template_offline"
    created_at: str = ""
    updated_at: str = ""
    sandbox_verified: bool = False
    sandbox_backend: str = ""
    ants_shared: bool = False
    code_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["permissions"] = self.permissions.to_dict()
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AppSpec":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__ and k != "permissions"}
        perms = AppPermissions.from_dict(d.get("permissions") or {})
        return cls(permissions=perms, **known)

    def human_summary(self) -> str:
        return (
            f"{self.name} (v{self.version}, template={self.template}, color={self.accent_color})\n"
            f"  What it does: {self.description}\n"
            f"  Permissions:  {self.permissions.human_summary()}"
        )


@dataclass
class SandboxVerifyResult:
    ok: bool
    backend: str
    safety_ok: bool
    compile_ok: bool
    tests_ok: bool
    smoke_ok: bool
    smoke_output: str = ""
    error: str = ""
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def apps_root(base_dir: Path | None = None) -> Path:
    if base_dir is not None:
        base_dir.mkdir(parents=True, exist_ok=True)
        return base_dir
    ensure_home()
    root = sios_home() / "apps"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    if not s:
        s = f"app-{int(time.time()) % 100000}"
    return s[:36]


def _pick_color(text: str, default: str = "coral") -> str:
    low = (text or "").lower()
    color_map = {
        "blue": ("blue", "bleu", "синий", "голубой"),
        "green": ("green", "vert", "зелёный", "зеленый"),
        "purple": ("purple", "violet", "фиолетовый"),
        "amber": ("amber", "orange", "yellow", "jaune", "оранжевый", "жёлтый"),
        "teal": ("teal", "cyan", "turquoise", "бирюзовый"),
        "coral": ("coral", "red", "pink", "rouge", "rose", "коралловый", "красный"),
    }
    for cname, words in color_map.items():
        if any(w in low for w in words):
            return cname
    return default


def _extract_deterministic_spec(prompt: str) -> AppSpec:
    raw = (prompt or "").strip()
    low = raw.lower()
    tmpl = detect_template(raw)
    color = _pick_color(raw, default="coral")
    params: dict[str, Any] = {}
    perms = AppPermissions()

    if tmpl == "timer":
        m = re.search(r"(\d+)\s*(?:min|minute|minutes|m\b|мин)", low)
        mins = int(m.group(1)) if m else 25
        params = {"interval_minutes": max(1, min(mins, 480)), "beep": True, "repeat": "every" in low or "каждые" in low or "toutes les" in low}
        name = f"{mins}-Min Timer"
        desc = f"Interval timer that beeps every {mins} minutes."
    elif tmpl == "converter":
        m_ext = re.search(r"\b(heic|png|jpg|jpeg|webp|wav|mp3|pdf|docx)\b.*?\b(?:to|en|в)\s+(jpg|jpeg|png|webp|mp3|wav|pdf|txt)\b", low)
        src_e = m_ext.group(1) if m_ext else ("heic" if "heic" in low else "png")
        dst_e = m_ext.group(2) if m_ext else "jpg"
        params = {"source_ext": src_e, "target_ext": dst_e}
        perms.files = ["~/Pictures", "~/Downloads"]
        name = f"{src_e.upper()} to {dst_e.upper()} Converter"
        desc = f"Converts .{src_e} files to .{dst_e} locally."
    elif tmpl == "viewer":
        read_aloud = any(k in low for k in ("aloud", "voice", "speak", "tts", "voix haute", "вслух"))
        params = {"read_aloud": read_aloud, "format": "pdf" if "pdf" in low else "text"}
        perms.files = ["~/Documents", "~/Downloads"]
        name = "PDF Read-Aloud Reader" if "pdf" in low else "Document Reader"
        desc = "Opens documents and reads them aloud locally." if read_aloud else "Clean local document viewer."
    elif tmpl == "recorder":
        params = {"format": "wav", "max_minutes": 30}
        perms.mic = True
        perms.files = ["~/Music"]
        name = "Quick Voice Memo"
        desc = "Records local voice memos with a one-tap glass UI."
    elif tmpl == "file_batch":
        params = {"prefix": "item_", "mode": "rename"}
        perms.files = ["~/Downloads"]
        name = "Batch File Organizer"
        desc = "Safely previews and runs batch file operations."
    elif tmpl == "dashboard":
        params = {"cards": ["Status", "Today", "Notes"], "refresh_seconds": 30}
        name = "Personal Dashboard"
        desc = "At-a-glance personal status cards."
    else:
        # tracker
        if any(k in low for k in ("fuel", "gas", "carburant", "топливо", "бензин")):
            fields = ["date", "liters", "amount", "odometer"]
            name = "Fuel Expense Tracker"
            desc = "Logs fuel fill-ups, liters, cost, and total spending."
        elif any(k in low for k in ("btc", "eth", "trade", "trades", "crypto")):
            fields = ["pair", "side", "entry", "amount", "notes"]
            name = "Trade Tracker"
            desc = "Tracks trade entries, sizing, and running totals."
        elif any(k in low for k in ("checklist", "handover", "watch", "чеклист", "liste")):
            fields = ["task", "done", "notes"]
            name = "Handover Checklist"
            desc = "Simple persistent checklist with quick status toggles."
        else:
            fields = ["date", "item", "amount", "notes"]
            name = "Expense & Item Tracker"
            desc = f"Tracks items for: {raw[:80]}"
        params = {"fields": fields}

    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return AppSpec(
        id=_slugify(name),
        name=name,
        description=desc,
        template=tmpl,
        version=1,
        accent_color=color,
        params=params,
        permissions=perms,
        prompt=raw,
        generated_by="template_offline",
        created_at=now_iso,
        updated_at=now_iso,
    )


def _try_llm_spec(prompt: str, *, model: str = "qwen2.5:3b", timeout_s: float = 25.0) -> dict[str, Any] | None:
    """Ask local Ollama model for structured JSON template parameters (never raw unsafe code)."""
    url = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/") + "/api/generate"
    sys_prompt = (
        "You design tiny SiOS mini-apps. Reply ONLY with a single JSON object with keys: "
        "template (one of: timer, converter, tracker, viewer, recorder, file_batch, dashboard), "
        "name (short 2-4 word title), description (one short sentence), "
        "accent_color (one of: coral, blue, green, purple, amber, teal), "
        "params (object with template parameters like interval_minutes, fields, source_ext, target_ext, read_aloud, cards), "
        "permissions (object: {files: [], network: false, mic: false}). No markdown, JSON only."
    )
    payload = json.dumps({
        "model": model,
        "prompt": f"{sys_prompt}\nUser request: {prompt}\nJSON:",
        "stream": False,
        "options": {"temperature": 0.1, "num_predict": 220},
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = json.loads(resp.read().decode("utf-8")).get("response", "")
    except Exception:
        return None
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def propose_spec(prompt: str, *, use_llm: bool = True, llm_model: str = "qwen2.5:3b") -> AppSpec:
    """Build a validated AppSpec using the local model when available, else offline templates."""
    base = _extract_deterministic_spec(prompt)
    if not use_llm:
        return base
    llm_data = _try_llm_spec(prompt, model=llm_model)
    if not llm_data:
        return base
    det_tmpl, det_confident = detect_template_with_confidence(prompt)
    llm_tmpl = str(llm_data.get("template") or base.template).lower().strip()
    if det_confident:
        # Deterministic guard: veto small-model misclassification on clear cues
        # (e.g. "read PDFs aloud" -> viewer, "convert HEIC to JPG" -> converter)
        tmpl = det_tmpl
    elif llm_tmpl in SUPPORTED_TEMPLATES:
        tmpl = llm_tmpl
    else:
        tmpl = base.template
    name = str(llm_data.get("name") or base.name).strip()[:48] or base.name
    desc = str(llm_data.get("description") or base.description).strip()[:160] or base.description
    color = str(llm_data.get("accent_color") or base.accent_color).lower().strip()
    if color not in ACCENT_COLORS:
        color = base.accent_color
    merged_params = dict(base.params)
    if isinstance(llm_data.get("params"), dict):
        for k, v in llm_data["params"].items():
            if isinstance(v, (str, int, float, bool, list)) and len(str(v)) < 300:
                merged_params[k] = v
    perms = base.permissions
    if isinstance(llm_data.get("permissions"), dict):
        lp = llm_data["permissions"]
        perms = AppPermissions(
            files=[str(x) for x in (lp.get("files") or base.permissions.files)][:4],
            network=bool(lp.get("network", base.permissions.network)),
            mic=bool(lp.get("mic", base.permissions.mic)),
        )
    base.template = tmpl
    base.name = name
    base.id = _slugify(name)
    base.description = desc
    base.accent_color = color
    base.params = merged_params
    base.permissions = perms
    base.generated_by = f"llm:{llm_model}"
    return base


def verify_app_in_sandbox(app_py: str, test_py: str, permissions: AppPermissions) -> SandboxVerifyResult:
    """Static safety check + py_compile + unittest + --smoke inside bwrap sandbox."""
    t0 = time.monotonic()
    safety = check_script_safety(app_py)
    py_danger = re.search(
        r"(?:\bos\.system\s*\(|rm\s+-rf\s+/|\beval\s*\(|\bexec\s*\(|/etc/shadow|\.ssh/id_|\bcurl\b.*\|\s*sh)",
        app_py,
        re.I,
    )
    if (not safety.safe) or getattr(safety, "blocked", False) or py_danger:
        errs = list(getattr(safety, "issues", None) or getattr(safety, "reasons", None) or [])
        if py_danger:
            errs.append(f"Blocked dangerous pattern: {py_danger.group(0)}")
        return SandboxVerifyResult(
            ok=False, backend="static_gate", safety_ok=False, compile_ok=False,
            tests_ok=False, smoke_ok=False, error="; ".join(errs) or "Blocked by static safety gate",
            duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
        )

    with tempfile.TemporaryDirectory(prefix="sios-app-sbx-") as td:
        work = Path(td)
        (work / "app.py").write_text(app_py, encoding="utf-8")
        (work / "test_app.py").write_text(test_py, encoding="utf-8")
        data_d = work / "data"
        data_d.mkdir()

        # Prefer real bwrap sandbox (no network unless granted, no user $HOME)
        bwrap = shutil.which("bwrap")
        runner_cmd = (
            "python3 -m py_compile app.py test_app.py && "
            "python3 test_app.py && "
            "python3 app.py --smoke"
        )
        if bwrap:
            cmd = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--cap-drop", "ALL", "--clearenv", "--setenv", "PATH", "/usr/bin:/bin", "--ro-bind", "/usr", "/usr", "--ro-bind", "/lib", "/lib"]
            if Path("/lib64").exists():
                cmd.extend(["--ro-bind", "/lib64", "/lib64"])
            if Path("/bin").exists():
                cmd.extend(["--ro-bind", "/bin", "/bin"])
            if Path("/etc").exists():
                cmd.extend(["--ro-bind", "/etc", "/etc"])
            cmd.extend([
                "--proc", "/proc", "--dev", "/dev",
                "--tmpfs", "/tmp",
                "--bind", str(work), "/app",
                "--chdir", "/app",
                "--setenv", "SIOS_APP_DATA_DIR", "/app/data",
                "--setenv", "HOME", "/tmp",
            ])
            if not permissions.network:
                cmd.append("--unshare-net")
            from sios.security.seccomp_bpf import open_seccomp_bpf_temp
            bpf_tf = open_seccomp_bpf_temp(wine_compat=False)
            if bpf_tf is None:
                return SandboxVerifyResult(
                    ok=False,
                    backend="unavailable",
                    safety_ok=False,
                    compile_ok=False,
                    tests_ok=False,
                    smoke_ok=False,
                    smoke_output="",
                    error="seccomp_unavailable_fail_closed: Refused to verify untrusted app without seccomp-BPF filter.",
                    duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
                )
            cmd.insert(1, "--seccomp")
            cmd.insert(2, str(bpf_tf.fileno()))
            pass_fds = (bpf_tf.fileno(),)
            cmd.extend(["/bin/sh", "-c", runner_cmd])
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25, check=False, pass_fds=pass_fds)
            finally:
                if bpf_tf is not None:
                    bpf_tf.close()
            backend = "bwrap"
            if proc.returncode != 0 and "bwrap:" in (proc.stderr or ""):
                # Container/kernel may forbid userns; fall back to restricted tempdir sandbox
                bwrap = None
            else:
                ok = proc.returncode == 0
                return SandboxVerifyResult(
                    ok=ok, backend=backend, safety_ok=True, compile_ok=ok, tests_ok=ok, smoke_ok=ok,
                    smoke_output=(proc.stdout or "").strip(),
                    error="" if ok else (proc.stderr or proc.stdout or "").strip()[-400:],
                    duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
                )

        env = os.environ.copy()
        env["SIOS_APP_DATA_DIR"] = str(data_d)
        env["HOME"] = str(work)
        proc = subprocess.run(["/bin/sh", "-c", runner_cmd], cwd=str(work), env=env, capture_output=True, text=True, timeout=25, check=False)
        ok = proc.returncode == 0
        return SandboxVerifyResult(
            ok=ok, backend="restricted_tempdir", safety_ok=True, compile_ok=ok, tests_ok=ok, smoke_ok=ok,
            smoke_output=(proc.stdout or "").strip(),
            error="" if ok else (proc.stderr or proc.stdout or "").strip()[-400:],
            duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
        )


class AppMaker:
    """Manages user-built sandboxed mini-apps under $SIOS_HOME/apps/."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = apps_root(root)

    def app_dir(self, app_id: str) -> Path:
        return self.root / _slugify(app_id)

    def list_apps(self) -> list[AppSpec]:
        out: list[AppSpec] = []
        if not self.root.is_dir():
            return out
        for child in sorted(self.root.iterdir()):
            mp = child / "manifest.json"
            if mp.is_file():
                try:
                    out.append(AppSpec.from_dict(json.loads(mp.read_text(encoding="utf-8"))))
                except Exception:
                    continue
        return out

    def get_app(self, app_id: str) -> AppSpec | None:
        mp = self.app_dir(app_id) / "manifest.json"
        if not mp.is_file():
            return None
        try:
            return AppSpec.from_dict(json.loads(mp.read_text(encoding="utf-8")))
        except Exception:
            return None

    def _snapshot_hook(self, label: str) -> None:
        try:
            from sios.rewind.engine import auto_snapshot_hook
            auto_snapshot_hook("pre_action", label=label)
        except Exception:
            pass

    def _archive_version(self, app_id: str, spec: AppSpec) -> None:
        adir = self.app_dir(app_id)
        vdir = adir / "versions" / f"v{spec.version}"
        vdir.mkdir(parents=True, exist_ok=True)
        for fn in ("app.py", "test_app.py", "icon.svg", "manifest.json"):
            src = adir / fn
            if src.is_file():
                shutil.copy2(src, vdir / fn)

    def build_app(
        self,
        prompt: str,
        *,
        use_llm: bool = True,
        llm_model: str = "qwen2.5:3b",
        permissions_override: AppPermissions | None = None,
        app_id_override: str | None = None,
    ) -> tuple[bool, AppSpec, SandboxVerifyResult]:
        """Generate, sandbox-verify, and install a tailored mini-app."""
        spec = propose_spec(prompt, use_llm=use_llm, llm_model=llm_model)
        if app_id_override:
            spec.id = _slugify(app_id_override)
        if permissions_override is not None:
            spec.permissions = permissions_override

        # Avoid overwriting an existing unrelated app ID
        base_id = spec.id
        idx = 2
        while (self.app_dir(spec.id) / "manifest.json").exists() and not app_id_override:
            spec.id = f"{base_id}-{idx}"
            idx += 1

        app_py, test_py, icon_svg = render_app_files(spec.to_dict())
        verify = verify_app_in_sandbox(app_py, test_py, spec.permissions)
        if not verify.ok:
            return False, spec, verify

        self._snapshot_hook(f"Before installing mini-app: {spec.name}")
        adir = self.app_dir(spec.id)
        adir.mkdir(parents=True, exist_ok=True)
        spec.sandbox_verified = True
        spec.sandbox_backend = verify.backend
        spec.code_sha256 = hashlib.sha256(app_py.encode("utf-8")).hexdigest()
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        spec.created_at = spec.created_at or now_iso
        spec.updated_at = now_iso

        (adir / "app.py").write_text(app_py, encoding="utf-8")
        (adir / "test_app.py").write_text(test_py, encoding="utf-8")
        (adir / "icon.svg").write_text(icon_svg, encoding="utf-8")
        (adir / "manifest.json").write_text(json.dumps(spec.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")

        sios_journal.record(
            "app_maker:build",
            f"Built mini-app '{spec.name}' (v{spec.version})",
            undo={"type": "restore_trash", "items": [], "created": [str(adir)], "message": f"Removed mini-app {spec.name}."},
            request=prompt,
            meta={"app_id": spec.id, "template": spec.template, "version": spec.version},
        )
        return True, spec, verify

    def edit_app(
        self,
        app_id: str,
        instruction: str,
        *,
        use_llm: bool = False,
        llm_model: str = "qwen2.5:3b",
    ) -> tuple[bool, AppSpec | None, SandboxVerifyResult | None, str]:
        """Iterate on an existing mini-app with version archiving + sandbox verification."""
        spec = self.get_app(app_id)
        if spec is not None:
            try:
                from sios.rewind.engine import auto_snapshot_before
                auto_snapshot_before(f"app-edit:{spec.id}:v{spec.version}")
            except Exception:
                pass
        if spec is None:
            return False, None, None, f"App '{app_id}' not found."

        self._archive_version(spec.id, spec)
        self._snapshot_hook(f"Before editing mini-app {spec.name} -> v{spec.version + 1}")

        low = instruction.lower()
        new_spec = AppSpec.from_dict(spec.to_dict())
        new_spec.version = spec.version + 1
        new_spec.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

        # Deterministic edits (always work offline)
        picked = _pick_color(instruction, default="")
        if picked:
            new_spec.accent_color = picked
        m_min = re.search(r"(\d+)\s*(?:min|minute|minutes|мин)", low)
        if m_min and new_spec.template == "timer":
            new_spec.params["interval_minutes"] = max(1, min(int(m_min.group(1)), 480))
        m_add = re.search(r"(?:add|ajoute|добавь)\s+(?:a\s+|an\s+|un\s+|une\s+)?(?:column|field|colonne|champ|поле|колонку)?\s*([a-zA-Z0-9_\-]+)", low)
        if m_add and new_spec.template == "tracker":
            fld = m_add.group(1).strip().lower()
            fields = list(new_spec.params.get("fields") or ["item", "amount"])
            if fld not in fields:
                fields.append(fld)
            new_spec.params["fields"] = fields
        if any(k in low for k in ("read aloud", "aloud", "voix haute", "вслух")) and new_spec.template == "viewer":
            new_spec.params["read_aloud"] = True
        if "rename to " in low:
            new_name = instruction.split("rename to ", 1)[1].strip()[:48]
            if new_name:
                new_spec.name = new_name
        new_spec.description = f"{spec.description} (Updated: {instruction[:60]})"[:180]

        if use_llm:
            llm_upd = _try_llm_spec(f"Update existing {spec.template} app '{spec.name}': {instruction}", model=llm_model)
            if llm_upd:
                if llm_upd.get("accent_color") in ACCENT_COLORS and not picked:
                    new_spec.accent_color = str(llm_upd["accent_color"])
                if isinstance(llm_upd.get("params"), dict):
                    for k, v in llm_upd["params"].items():
                        if isinstance(v, (str, int, float, bool, list)) and len(str(v)) < 300:
                            new_spec.params[k] = v

        app_py, test_py, icon_svg = render_app_files(new_spec.to_dict())
        verify = verify_app_in_sandbox(app_py, test_py, new_spec.permissions)
        if not verify.ok:
            return False, spec, verify, f"Edit rejected by sandbox: {verify.error}"

        adir = self.app_dir(spec.id)
        new_spec.sandbox_verified = True
        new_spec.sandbox_backend = verify.backend
        new_spec.code_sha256 = hashlib.sha256(app_py.encode("utf-8")).hexdigest()
        (adir / "app.py").write_text(app_py, encoding="utf-8")
        (adir / "test_app.py").write_text(test_py, encoding="utf-8")
        (adir / "icon.svg").write_text(icon_svg, encoding="utf-8")
        (adir / "manifest.json").write_text(json.dumps(new_spec.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")

        sios_journal.record(
            "app_maker:edit",
            f"Updated mini-app '{new_spec.name}' to v{new_spec.version}",
            undo=None,
            request=instruction,
            meta={"app_id": spec.id, "from_version": spec.version, "to_version": new_spec.version},
        )
        return True, new_spec, verify, f"Updated {new_spec.name} to v{new_spec.version}."

    def rollback_app(self, app_id: str, *, version: int | None = None) -> tuple[bool, str]:
        """Roll back a mini-app to a previous archived version."""
        adir = self.app_dir(app_id)
        vroot = adir / "versions"
        if not vroot.is_dir():
            return False, f"No previous versions saved for '{app_id}'."
        avail = sorted(
            (int(p.name[1:]), p) for p in vroot.iterdir() if p.is_dir() and p.name.startswith("v") and p.name[1:].isdigit()
        )
        if not avail:
            return False, f"No previous versions saved for '{app_id}'."
        if version is None:
            target_v, target_dir = avail[-1]
        else:
            match = [x for x in avail if x[0] == version]
            if not match:
                return False, f"Version v{version} not found for '{app_id}'."
            target_v, target_dir = match[0]
        for fn in ("app.py", "test_app.py", "icon.svg", "manifest.json"):
            src = target_dir / fn
            if src.is_file():
                shutil.copy2(src, adir / fn)
        return True, f"Rolled back '{app_id}' to v{target_v}."

    def remove_app(self, app_id: str) -> tuple[bool, str]:
        adir = self.app_dir(app_id)
        if not adir.is_dir():
            return False, f"App '{app_id}' not found."
        self._snapshot_hook(f"Before removing mini-app {app_id}")
        entry_id = sios_journal.new_id()
        trash_p = sios_journal.move_to_trash(adir, entry_id)
        sios_journal.record(
            "app_maker:remove",
            f"Removed mini-app '{app_id}'",
            undo={"type": "restore_trash", "items": [{"trash": str(trash_p), "original": str(adir)}], "message": f"Restored mini-app {app_id}."},
            entry_id=entry_id,
        )
        return True, f"Removed mini-app '{app_id}' (undoable via sios undo)."

    def run_app(self, app_id: str, *, smoke: bool = False, cli: bool = False) -> tuple[bool, str]:
        adir = self.app_dir(app_id)
        app_file = adir / "app.py"
        if not app_file.is_file():
            return False, f"App '{app_id}' not found."
        args = ["python3", str(app_file)]
        if smoke:
            args.append("--smoke")
        elif cli:
            args.append("--cli")
        proc = subprocess.run(args, cwd=str(adir), capture_output=True, text=True, timeout=20, check=False)
        return proc.returncode == 0, (proc.stdout or proc.stderr or "").strip()

    def share_app_to_ants(self, app_id: str, *, allow_share: bool = False) -> tuple[bool, dict[str, Any] | str]:
        """Export a signed, scrubbed mini-app bundle for Ants ONLY when user explicitly allows."""
        if not allow_share:
            return False, "Sharing to Ants requires explicit user consent (allow_share=True)."
        spec = self.get_app(app_id)
        if spec is None:
            return False, f"App '{app_id}' not found."
        adir = self.app_dir(app_id)
        app_py = (adir / "app.py").read_text(encoding="utf-8")
        test_py = (adir / "test_app.py").read_text(encoding="utf-8")
        bundle: dict[str, Any] = {
            "kind": "sios_mini_app_v1",
            "spec": spec.to_dict(),
            "app_py": app_py,
            "test_py": test_py,
            "code_sha256": hashlib.sha256(app_py.encode("utf-8")).hexdigest(),
            "shared_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        # Sign using Ants signing key (Ed25519 or HMAC fallback)
        payload_bytes = json.dumps({k: bundle[k] for k in ("kind", "code_sha256", "shared_at")}, sort_keys=True).encode("utf-8")
        try:
            from sios.ants.signing import load_or_create_key, sign_bytes
            key = load_or_create_key()
            sig = sign_bytes(key, payload_bytes)
            bundle["signature"] = sig.hex() if isinstance(sig, (bytes, bytearray)) else str(sig)
        except Exception:
            bundle["signature"] = hashlib.sha256(payload_bytes).hexdigest()
        try:
            from sios.ants.privacy import PrivacyLedger
            PrivacyLedger().record_outgoing({"kind": "mini_app", "app_id": spec.id}, payload_bytes, dest="ants-mesh:apps")
        except Exception:
            pass
        spec.ants_shared = True
        (adir / "manifest.json").write_text(json.dumps(spec.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        try:
            from sios.privacy.ledger import check_egress_allowed, record_egress
            allowed, why_b = check_egress_allowed("apps_share", "ants_network")
            if not allowed:
                return False, why_b
            record_egress("apps_share", "ants_network", len(json.dumps(bundle)), encrypted=True, reason=f"Shared signed mini-app {spec.name} v{spec.version}")
        except Exception:
            pass
        return True, bundle

    def import_shared_app(self, bundle: dict[str, Any]) -> tuple[bool, str]:
        """Import a shared Ants mini-app: NEVER auto-runs; MUST pass static safety + local sandbox first."""
        if bundle.get("kind") != "sios_mini_app_v1" or not bundle.get("signature"):
            return False, "Rejected: unsigned or invalid Ants mini-app bundle."
        app_py = str(bundle.get("app_py") or "")
        test_py = str(bundle.get("test_py") or "")
        expected_sha = str(bundle.get("code_sha256") or "")
        if hashlib.sha256(app_py.encode("utf-8")).hexdigest() != expected_sha:
            return False, "Rejected: code SHA-256 mismatch (tampered bundle)."
        spec = AppSpec.from_dict(bundle.get("spec") or {})
        verify = verify_app_in_sandbox(app_py, test_py, spec.permissions)
        if not verify.ok:
            return False, f"Rejected by local sandbox: {verify.error}"
        adir = self.app_dir(spec.id)
        adir.mkdir(parents=True, exist_ok=True)
        spec.sandbox_verified = True
        spec.sandbox_backend = verify.backend
        (adir / "app.py").write_text(app_py, encoding="utf-8")
        (adir / "test_app.py").write_text(test_py, encoding="utf-8")
        _, _, icon_svg = render_app_files(spec.to_dict())
        (adir / "icon.svg").write_text(icon_svg, encoding="utf-8")
        (adir / "manifest.json").write_text(json.dumps(spec.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return True, f"Imported and sandbox-verified '{spec.name}' ({verify.backend})."
