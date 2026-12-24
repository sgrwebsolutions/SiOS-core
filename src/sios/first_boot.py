"""End-to-end First-Boot Experience: hardware scan, adaptive setup, and first-chat onboarding."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from sios.ants.settings import set_level as set_ants_level
from sios.config import load_config, update_config
from sios.hardware import AdaptiveConfig, HardwareProfile, adapt, detect_hardware
from sios.hw_autopilot import build_driver_plan, collect_live_snapshot, detect_driver_gaps
from sios.importer.state import ImportOffer, get_first_boot_offer, record_offer_response
from sios.models import pick_model_for_hardware
from sios.modes import set_mode
from sios.voice.capture import list_input_devices
from sios.voice.config import PRESETS as VOICE_PRESETS, load_voice_settings, save_voice_settings
from sios.voice.stt import select_stt_plan

DEFAULT_RECEIPT_PATH = Path("/etc/sios/install-receipt.json")

SUPPORTED_LANGUAGES: tuple[tuple[str, str], ...] = (
    ("en", "English"),
    ("fr", "Français"),
    ("ru", "Русский"),
)

VOICE_OPTIONS: tuple[dict[str, str], ...] = (
    {
        "id": "male",
        "label": "Male voice 2 — Deep & reassuring",
        "detail": VOICE_PRESETS["male"].label,
    },
    {
        "id": "female",
        "label": "Female voice 3 — Warm & calm",
        "detail": VOICE_PRESETS["female"].label,
    },
    {
        "id": "silent",
        "label": "Text only (quiet)",
        "detail": "No spoken replies — you can turn voice on anytime.",
    },
)

ANTS_HONEST_SUMMARY = (
    "Ants is an optional peer-to-peer network of SiOS PCs with no central servers. "
    "It shares ONLY anonymized fix recipes and verification scores — never your files, "
    "names, passwords, or IP address. Every byte that leaves is logged in a verifiable "
    "privacy ledger you can inspect anytime. It is OFF by default."
)

FIRST_BOOT_SCAN_BEATS: tuple[str, ...] = (
    "Getting to know your PC…",
    "Picking the right brain and voice for your hardware…",
    "Checking sound, microphone, and drivers…",
    "All tuned for your PC.",
)


class FirstBootStep(str, Enum):
    SCAN = "scan"
    LANGUAGE = "language"
    VOICE = "voice"
    MODE = "mode"
    ANTS = "ants"
    IMPORT = "import"
    READY = "ready"


@dataclass
class HardwareScanResult:
    hardware: dict[str, Any]
    adaptive: dict[str, Any]
    comfort_tier: str
    ai_model: str
    ai_model_label: str
    stt_engine: str
    stt_model: str
    tts_default_voice: str
    audio_available: bool
    audio_devices: list[str] = field(default_factory=list)
    mic_available: bool = False
    mic_devices: list[str] = field(default_factory=list)
    network_online: bool = False
    network_interfaces: list[str] = field(default_factory=list)
    driver_gaps: list[dict[str, Any]] = field(default_factory=list)
    driver_summary: str = ""
    friendly_beats: list[str] = field(default_factory=lambda: list(FIRST_BOOT_SCAN_BEATS))
    friendly_summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FirstBootChoices:
    language: str = "en"
    voice: str = "male"  # "male" (voice 2) | "female" (voice 3) | "silent"
    mode: str = "local"  # "local" | "connected"
    ants_level: str = "off"  # "off" (default) | "receive" | "full"
    import_choice: str = ""  # "yes" | "not_now" | "never" | ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def read_install_receipt(path: Path | None = None) -> dict[str, Any]:
    """Read the installer receipt written to /etc/sios/install-receipt.json, if present."""
    p = path or Path(os.environ.get("SIOS_INSTALL_RECEIPT", str(DEFAULT_RECEIPT_PATH)))
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def probe_audio_outputs() -> tuple[bool, list[str]]:
    """Detect audio playback devices safely without blocking."""
    devices: list[str] = []
    if shutil.which("pactl"):
        try:
            proc = subprocess.run(
                ["pactl", "list", "short", "sinks"],
                capture_output=True, text=True, timeout=2.0, check=False,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    parts = line.split()
                    if len(parts) >= 2:
                        devices.append(parts[1])
        except (OSError, subprocess.TimeoutExpired):
            pass
    if not devices:
        cards = Path("/proc/asound/cards")
        if cards.is_file():
            try:
                txt = cards.read_text(encoding="utf-8", errors="ignore")
                for line in txt.splitlines():
                    if "]:" in line:
                        devices.append(line.strip())
            except OSError:
                pass
    return (len(devices) > 0), devices


def probe_network() -> tuple[bool, list[str]]:
    """Detect active non-loopback network interfaces."""
    ifaces: list[str] = []
    net_dir = Path("/sys/class/net")
    if net_dir.is_dir():
        try:
            for entry in sorted(net_dir.iterdir()):
                if entry.name == "lo":
                    continue
                oper = entry / "operstate"
                state = oper.read_text(encoding="utf-8", errors="ignore").strip().lower() if oper.is_file() else ""
                if state in {"up", "unknown"}:
                    ifaces.append(entry.name)
        except OSError:
            pass
    return (len(ifaces) > 0), ifaces


def probe_microphones() -> tuple[bool, list[str]]:
    """Detect available audio input devices via sios.voice.capture."""
    try:
        devs = list_input_devices()
        names = [d.label or d.name for d in devs]
        return (len(names) > 0), names
    except Exception:
        return False, []


def _friendly_tier_label(tier: str) -> str:
    return {
        "nano": "Light PC",
        "lite": "Everyday PC",
        "minimal": "Light PC",
        "light": "Everyday PC",
        "standard": "Fast PC",
        "performance": "Powerhouse PC",
        "full": "Powerhouse PC",
    }.get(tier.lower(), "Your PC")


def run_hardware_scan(
    *,
    hw: HardwareProfile | None = None,
    audio_probe: Callable[[], tuple[bool, list[str]]] = probe_audio_outputs,
    mic_probe: Callable[[], tuple[bool, list[str]]] = probe_microphones,
    net_probe: Callable[[], tuple[bool, list[str]]] = probe_network,
    run_autopilot: bool = True,
) -> HardwareScanResult:
    """Run the first-boot hardware scan and pick comfort tier, AI model, STT/TTS, and drivers."""
    profile = hw or detect_hardware()
    adaptive: AdaptiveConfig = adapt(profile)
    ram_gb = round(profile.ram_mb / 1024.0, 1)

    model_spec = pick_model_for_hardware(adaptive, ram_gb=ram_gb)
    voice_settings = load_voice_settings()
    stt_plan = select_stt_plan(voice_settings, hw=profile)

    audio_ok, audio_devs = audio_probe()
    mic_ok, mic_devs = mic_probe()
    net_ok, net_ifaces = net_probe()

    driver_gaps: list[dict[str, Any]] = []
    driver_summary = "All drivers look good."
    if run_autopilot:
        try:
            snap = collect_live_snapshot()
            gaps = detect_driver_gaps(snap)
            driver_gaps = [g.to_dict() for g in gaps]
            if gaps:
                plan = build_driver_plan(gaps, snap)
                driver_summary = f"Found {len(gaps)} driver improvement(s) ready via Hardware Autopilot ({len(plan.steps)} step(s))."
        except Exception:
            driver_summary = "Drivers checked."

    # Short, warm, human-friendly summary — never a raw technical dump
    tier_word = _friendly_tier_label(adaptive.tier)
    io_bits: list[str] = []
    if audio_ok and mic_ok:
        io_bits.append("Sound & mic ready")
    elif audio_ok:
        io_bits.append("Sound ready")
    if net_ok:
        io_bits.append("Online")
    else:
        io_bits.append("Offline-ready")
    summary_parts = [tier_word, f"{profile.cpu_cores} cores", f"{ram_gb:.0f} GB RAM", model_spec.label, *io_bits]
    friendly_summary = " · ".join(summary_parts)

    return HardwareScanResult(
        hardware=profile.to_dict(),
        adaptive=adaptive.to_dict(),
        comfort_tier=adaptive.tier,
        ai_model=model_spec.name,
        ai_model_label=model_spec.label,
        stt_engine=stt_plan.engine,
        stt_model=stt_plan.model,
        tts_default_voice=voice_settings.gender,
        audio_available=audio_ok,
        audio_devices=audio_devs,
        mic_available=mic_ok,
        mic_devices=mic_devs,
        network_online=net_ok,
        network_interfaces=net_ifaces,
        driver_gaps=driver_gaps,
        driver_summary=driver_summary,
        friendly_beats=list(FIRST_BOOT_SCAN_BEATS),
        friendly_summary=friendly_summary,
    )


def should_run_first_boot() -> bool:
    """Return True if first-boot onboarding has not completed yet."""
    cfg = load_config()
    return not bool(cfg.get("first_boot_onboarding_done", False))


class FirstBootFlow:
    """Step-by-step state machine for the SiOS First-Boot Experience."""

    def __init__(
        self,
        *,
        scan: HardwareScanResult | None = None,
        old_os_label: str | None = None,
        receipt_path: Path | None = None,
    ) -> None:
        self.receipt = read_install_receipt(receipt_path)
        if old_os_label is None:
            old_os_label = str(self.receipt.get("old_os_label") or "") if self.receipt.get("mode") == "alongside" else ""
        self.old_os_label = old_os_label.strip()
        self.scan: HardwareScanResult | None = scan
        self.choices = FirstBootChoices()
        self.step: FirstBootStep = FirstBootStep.SCAN
        self.beat_index: int = 0
        self.applied: bool = False
        self.import_offer: ImportOffer = get_first_boot_offer(self.old_os_label or None)

    @property
    def needs_import_step(self) -> bool:
        return bool(self.old_os_label and self.import_offer.should_show)

    @property
    def current_beat(self) -> str:
        beats = self.scan.friendly_beats if self.scan else list(FIRST_BOOT_SCAN_BEATS)
        idx = max(0, min(self.beat_index, len(beats) - 1))
        return beats[idx]

    def perform_scan(self, **scan_kwargs: Any) -> HardwareScanResult:
        if self.scan is None:
            self.scan = run_hardware_scan(**scan_kwargs)
        self.beat_index = len(self.scan.friendly_beats) - 1
        return self.scan

    def finish_scan(self) -> FirstBootStep:
        if self.scan is None:
            self.perform_scan()
        self.step = FirstBootStep.LANGUAGE
        return self.step

    def choose_language(self, lang: str) -> FirstBootStep:
        norm = (lang or "en").strip().lower()
        if norm not in {"en", "fr", "ru"}:
            norm = "en"
        self.choices.language = norm
        self.step = FirstBootStep.VOICE
        return self.step

    def choose_voice(self, voice: str) -> FirstBootStep:
        norm = (voice or "male").strip().lower()
        if norm in {"1", "m", "male", "male2", "male voice 2"}:
            norm = "male"
        elif norm in {"2", "f", "female", "female3", "female voice 3"}:
            norm = "female"
        elif norm in {"3", "silent", "quiet", "off", "text"}:
            norm = "silent"
        else:
            norm = "male"
        self.choices.voice = norm
        self.step = FirstBootStep.MODE
        return self.step

    def choose_mode(self, mode: str) -> FirstBootStep:
        norm = (mode or "local").strip().lower()
        self.choices.mode = "connected" if norm in {"connected", "online", "2"} else "local"
        self.step = FirstBootStep.ANTS
        return self.step

    def choose_ants(self, opt_in: bool | str) -> FirstBootStep:
        if isinstance(opt_in, bool):
            self.choices.ants_level = "full" if opt_in else "off"
        else:
            norm = opt_in.strip().lower()
            if norm in {"full", "join", "yes", "y", "true", "on"}:
                self.choices.ants_level = "full"
            elif norm in {"receive", "pull"}:
                self.choices.ants_level = "receive"
            else:
                self.choices.ants_level = "off"
        self.step = FirstBootStep.IMPORT if self.needs_import_step else FirstBootStep.READY
        return self.step

    def choose_import(self, choice: str) -> FirstBootStep:
        norm = (choice or "not_now").strip().lower()
        if norm in {"yes", "y", "1", "accept"}:
            self.choices.import_choice = "yes"
        elif norm in {"never", "no", "n", "3"}:
            self.choices.import_choice = "never"
        else:
            self.choices.import_choice = "not_now"
        self.step = FirstBootStep.READY
        return self.step

    def apply(self) -> dict[str, Any]:
        """Persist all first-boot scan and onboarding choices safely."""
        if self.scan is None:
            self.perform_scan()
        assert self.scan is not None

        # 1. Core config + mode
        set_mode(self.choices.mode)
        update_config(
            hardware=self.scan.hardware,
            adaptive=self.scan.adaptive,
            language=self.choices.language,
            first_boot_done=True,
            first_boot_onboarding_done=True,
            first_boot_scan=self.scan.to_dict(),
        )

        # 2. Voice & STT language
        vs = load_voice_settings()
        if self.choices.voice == "silent":
            vs.enabled = False
        else:
            vs.enabled = True
            vs.gender = self.choices.voice
        vs.stt_language = self.choices.language
        save_voice_settings(vs)

        # 3. Ants network (off by default unless explicitly opted in)
        set_ants_level(self.choices.ants_level, confirm=True)

        # 4. Optional one-time old-OS file import decision
        if self.old_os_label and self.choices.import_choice:
            self.import_offer = record_offer_response(self.choices.import_choice, self.old_os_label)

        self.step = FirstBootStep.READY
        self.applied = True
        return {
            "ok": True,
            "scan": self.scan.to_dict(),
            "choices": self.choices.to_dict(),
            "old_os_label": self.old_os_label,
            "import_offered": bool(self.old_os_label and bool(self.choices.import_choice)),
            "ready_prompt": "What do you want to do today?",
        }


def run_first_boot_cli(
    *,
    defaults: bool = False,
    answers: dict[str, Any] | None = None,
    old_os_label: str | None = None,
    receipt_path: Path | None = None,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Run the full First-Boot Experience in terminal / serial console."""
    flow = FirstBootFlow(old_os_label=old_os_label, receipt_path=receipt_path)
    output_fn("SiOS — Welcome")
    scan = flow.perform_scan()
    for beat in scan.friendly_beats:
        output_fn(f"  · {beat}")
    output_fn(f"  {scan.friendly_summary}")
    flow.finish_scan()

    ans = answers or {}
    if defaults:
        flow.choose_language(str(ans.get("language", "en")))
        flow.choose_voice(str(ans.get("voice", "male")))
        flow.choose_mode(str(ans.get("mode", "local")))
        flow.choose_ants(ans.get("ants", "off"))
        if flow.needs_import_step:
            flow.choose_import(str(ans.get("import", "not_now")))
    else:
        output_fn("\n1) Language: [en] English  [fr] Français  [ru] Русский")
        flow.choose_language(str(ans.get("language") or input_fn("Language (default en): ").strip() or "en"))

        output_fn("\n2) Voice: [1] Male voice 2 (deep)  [2] Female voice 3 (warm)  [3] Text only")
        flow.choose_voice(str(ans.get("voice") or input_fn("Voice (default 1): ").strip() or "1"))

        output_fn("\n3) Improvement mode: [1] Local (default, only when needed)  [2] Connected (GitHub)")
        flow.choose_mode(str(ans.get("mode") or input_fn("Mode (default 1): ").strip() or "1"))

        output_fn("\n4) Ants network (optional, OFF by default):")
        output_fn("   " + ANTS_HONEST_SUMMARY)
        flow.choose_ants(ans.get("ants") if "ants" in ans else (input_fn("Join Ants? [y/N]: ").strip() or "off"))

        if flow.needs_import_step:
            output_fn(f"\n5) {flow.import_offer.question} (copy only — your old OS stays untouched)")
            output_fn("   [1] Yes  [2] Not now  [3] Never")
            flow.choose_import(str(ans.get("import") or input_fn("Choice (default 2): ").strip() or "not_now"))

    result = flow.apply()
    output_fn("\nAll set! What do you want to do today?")
    return result
