"""System actions the agent can take, with permission levels."""

from __future__ import annotations

import os
import re
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable

from sios.config import load_config, run_first_boot
from sios.hardware import AdaptiveConfig, HardwareProfile, adapt, detect_hardware, format_hardware_report
from sios.modes import mode_status, set_mode
from sios.protected import agent_may_write, is_system_protected

Risk = str  # safe | confirm | deny

DANGEROUS_COMMAND = re.compile(
    r"(?:^|\s)(?:mkfs|dd|shutdown|reboot|poweroff|halt|userdel|passwd)\b|"
    r"rm\s+(-[a-zA-Z]*f[a-zA-Z]*\s+)?/|"
    r":\(\)\s*\{|"
    r">\s*/dev/sd|"
    r"of=/dev/",
    re.I,
)


@dataclass
class ToolSpec:
    name: str
    description: str
    risk: Risk
    handler: Callable[[dict[str, Any]], str]


class _TitleParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_title = False
        self.title = ""
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if len("".join(self._chunks)) < 400:
            text = data.strip()
            if text:
                self._chunks.append(text)

    def snippet(self) -> str:
        return " ".join(self._chunks)[:400]


def _resolve_user_path(raw: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve()


def tool_hardware_info(_: dict[str, Any]) -> str:
    cfg = run_first_boot()
    hw = cfg.get("hardware") or detect_hardware().to_dict()
    ad = cfg.get("adaptive") or adapt(detect_hardware()).to_dict()
    profile = HardwareProfile(
        hostname=hw.get("hostname", "unknown"),
        os_name=hw.get("os_name", ""),
        os_version=hw.get("os_version", ""),
        kernel=hw.get("kernel", ""),
        arch=hw.get("arch", ""),
        cpu_model=hw.get("cpu_model", ""),
        cpu_cores=int(hw.get("cpu_cores") or 1),
        cpu_threads=int(hw.get("cpu_threads") or 1),
        ram_mb=int(hw.get("ram_mb") or 0),
        ram_available_mb=int(hw.get("ram_available_mb") or 0),
        gpus=[],
        storage_total_gb=float(hw.get("storage_total_gb") or 0),
        storage_free_gb=float(hw.get("storage_free_gb") or 0),
        storage_path=hw.get("storage_path") or "/",
        has_battery=bool(hw.get("has_battery")),
    )
    from sios.hardware import GpuInfo

    profile.gpus = [GpuInfo(**g) if isinstance(g, dict) else g for g in hw.get("gpus") or []]
    adaptive = AdaptiveConfig(
        tier=ad.get("tier", "standard"),
        concurrency=int(ad.get("concurrency") or 1),
        llm_preference=ad.get("llm_preference", ""),
        local_model_size=ad.get("local_model_size"),
        enable_local_llm=bool(ad.get("enable_local_llm")),
        enable_gpu=bool(ad.get("enable_gpu")),
        enable_voice=bool(ad.get("enable_voice")),
        enable_desktop=bool(ad.get("enable_desktop")),
        features=list(ad.get("features") or []),
        notes=list(ad.get("notes") or []),
    )
    return format_hardware_report(profile, adaptive)


def tool_list_dir(args: dict[str, Any]) -> str:
    path = _resolve_user_path(str(args.get("path") or "."))
    if is_system_protected(path) and str(path) not in {"/"}:
        # Listing /usr is noisy but not destructive; still keep boot paths closed.
        if str(path).startswith("/boot") or str(path).startswith("/etc/shadow"):
            return f"I cannot list {path}."
    if not path.exists():
        return f"{path} does not exist."
    if not path.is_dir():
        return f"{path} is not a folder."
    try:
        names = sorted(os.listdir(path))
    except OSError as exc:
        return f"I could not list {path}: {exc}"
    if not names:
        return f"{path} is empty."
    shown = names[:50]
    extra = f"\n… and {len(names) - 50} more" if len(names) > 50 else ""
    return f"{path}:\n" + "\n".join(shown) + extra


def tool_read_file(args: dict[str, Any]) -> str:
    path = _resolve_user_path(str(args.get("path") or ""))
    if not path.is_file():
        return f"{path} is not a readable file."
    if is_system_protected(path) and path.name in {"shadow", "sudoers"}:
        return f"I cannot read {path}."
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"I could not read {path}: {exc}"
    if len(text) > 8000:
        text = text[:8000] + "\n… (truncated)"
    return text


def tool_write_file(args: dict[str, Any]) -> str:
    path = _resolve_user_path(str(args.get("path") or ""))
    allowed, reason = agent_may_write(path)
    if not allowed:
        return f"I will not write that file: {reason}."
    content = str(args.get("content") or "")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    except OSError as exc:
        return f"I could not write {path}: {exc}"
    return f"Wrote {path}."


def tool_run_command(args: dict[str, Any]) -> str:
    command = str(args.get("command") or "").strip()
    if not command:
        return "No command was given."
    if DANGEROUS_COMMAND.search(command):
        return "I will not run that command because it can damage the machine."
    try:
        proc = subprocess.run(
            command,
            shell=True,
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except subprocess.TimeoutExpired:
        return "The command took too long and was stopped."
    out = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    out = out.strip() or "(no output)"
    if len(out) > 4000:
        out = out[:4000] + "\n… (truncated)"
    return f"Exit {proc.returncode}\n{out}"


def tool_browse(args: dict[str, Any]) -> str:
    url = str(args.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return "Please give a web address that starts with http:// or https://."
    req = urllib.request.Request(url, headers={"User-Agent": "SiOS/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read(200_000)
            content_type = resp.headers.get("Content-Type", "")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return f"I could not open that page: {exc}"
    if "html" not in content_type.lower() and not raw.lstrip().startswith(b"<"):
        return f"Fetched {url} ({len(raw)} bytes, {content_type or 'unknown type'})."
    parser = _TitleParser()
    parser.feed(raw.decode("utf-8", errors="replace"))
    title = parser.title.strip() or "(no title)"
    snippet = parser.snippet()
    return f"{title}\n{url}\n{snippet}".strip()


def tool_install_software(args: dict[str, Any]) -> str:
    package = str(args.get("package") or "").strip()
    if not package or not re.fullmatch(r"[A-Za-z0-9.+_-]+", package):
        return "Please name a single software package."
    if os.environ.get("SIOS_ALLOW_INSTALL") == "1":
        proc = subprocess.run(
            ["sudo", "-n", "apt-get", "install", "-y", package],
            check=False,
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            return f"Installed {package}."
        return f"Install failed: {(proc.stderr or proc.stdout).strip()}"
    return (
        f"I would install '{package}' with the system package manager. "
        "This skeleton stays in dry-run unless SIOS_ALLOW_INSTALL=1."
    )


def tool_set_mode(args: dict[str, Any]) -> str:
    return set_mode(str(args.get("mode") or ""))


def tool_mode_status(_: dict[str, Any]) -> str:
    return mode_status()


def tool_improve_self(args: dict[str, Any]) -> str:
    from sios.improve import run_improvement_cycle

    result = run_improvement_cycle(demo=bool(args.get("demo", True)))
    return result.summary()


def tool_rollback(_: dict[str, Any]) -> str:
    from sios.improve import rollback_last

    if rollback_last():
        return "Restored the previous version."
    return "There is no earlier version to restore."


def tool_settings(_: dict[str, Any]) -> str:
    cfg = load_config()
    adaptive = cfg.get("adaptive") or {}
    return (
        f"Mode: {cfg.get('mode')}\n"
        f"Language backend: {cfg.get('llm_backend')}\n"
        f"Hardware profile: {adaptive.get('tier', 'not set yet')}\n"
        f"Confirm risky actions: {cfg.get('confirm_risky')}"
    )


TOOLS: dict[str, ToolSpec] = {
    spec.name: spec
    for spec in [
        ToolSpec("hardware_info", "Describe this machine and the chosen profile.", "safe", tool_hardware_info),
        ToolSpec("list_dir", "List files in a folder.", "safe", tool_list_dir),
        ToolSpec("read_file", "Read a text file.", "safe", tool_read_file),
        ToolSpec("write_file", "Write a text file.", "confirm", tool_write_file),
        ToolSpec("run_command", "Run a shell command.", "confirm", tool_run_command),
        ToolSpec("browse", "Fetch a web page title and short summary.", "safe", tool_browse),
        ToolSpec("install_software", "Install a software package.", "confirm", tool_install_software),
        ToolSpec("set_mode", "Switch local or connected improvement mode.", "safe", tool_set_mode),
        ToolSpec("mode_status", "Show the current improvement mode.", "safe", tool_mode_status),
        ToolSpec("improve_self", "Run one safe self-improvement cycle.", "confirm", tool_improve_self),
        ToolSpec("rollback", "Restore the last snapshot.", "confirm", tool_rollback),
        ToolSpec("settings", "Show simple SiOS settings.", "safe", tool_settings),
    ]
}


def tool_catalog() -> list[dict[str, Any]]:
    return [
        {"name": spec.name, "description": spec.description, "risk": spec.risk}
        for spec in TOOLS.values()
    ]


def describe_action(name: str, arguments: dict[str, Any]) -> str:
    if name == "write_file":
        return f"write the file {arguments.get('path')}"
    if name == "run_command":
        return f"run `{arguments.get('command')}`"
    if name == "install_software":
        return f"install {arguments.get('package')}"
    if name == "improve_self":
        return "try a self-improvement"
    if name == "rollback":
        return "restore the previous version"
    return name.replace("_", " ")
