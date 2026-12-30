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
from sios.voice.config import load_voice_settings, save_voice_settings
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
        "label": "Calm Male",
        "detail": "Deep, calm, and reassuring",
    },
    {
        "id": "female",
        "label": "Warm Female",
        "detail": "Warm, natural, and clear",
    },
    {
        "id": "silent",
        "label": "Quiet / Text only",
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
    WIFI = "wifi"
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


MIC_CONSENT_PROMPT = (
    "Can SiOS use your microphone for hands-free conversation? "
    "One tap opens a live voice session — audio stays on this PC and is never saved."
)
APP_INSTALL_PERMISSION_LABEL = "Let SiOS install and set up apps for me"


@dataclass
class FirstBootChoices:
    language: str = "en"
    voice: str = "male"  # "male" (voice 2) | "female" (voice 3) | "silent"
    wake_word_enabled: bool = False  # OFF by default; explicit inline opt-in only
    mic_consent_asked: bool = False
    mic_consent_granted: bool = False  # Plain-language first-run mic consent
    allow_auto_app_installs: bool = True  # Default ON, revocable anytime in Control Center
    mode: str = "local"  # "local" | "connected"
    ants_level: str = "off"  # "off" (default) | "receive" | "full"
    import_choice: str = ""  # "yes" | "not_now" | "never" | ""
    large_text: bool = False
    high_contrast: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)



# --- First-run onboarding polish (ADR 0059) ---------------------------------

PROGRESS_FILE = "first_boot_progress.json"

PERF_MODE_WORDS = {"weak": "Weak", "mid": "Mid", "strong": "Strong"}

TIER_SUGGESTIONS: dict[str, tuple[str, str, str]] = {
    "weak": ("Check this PC", "Open my files", "Make text bigger"),
    "mid": ("Check this PC", "Open my files", "Show my weekly privacy receipt"),
    "strong": ("Play music", "Open my files", "Check this PC"),
}

HANDS_FREE_TIP = "Tip: turn on “Hey SiOS” in Settings to talk hands-free. It stays off until you choose it."

CONNECTION_EXPLAIN = (
    "Local only (default): SiOS improves only on this PC, when needed or when you ask. "
    "Connected: SiOS can also download vetted updates. Nothing about you is uploaded by this choice."
)

PRIVACY_VERIFY_LINK = "You can check your weekly privacy summary anytime in Settings — it lists every byte that ever left this PC."


def detect_default_language(
    env: dict[str, str] | None = None,
    *,
    keyboard_layout: str | None = None,
) -> str:
    """Auto-detect EN/FR/RU from locale or keyboard layout guess. Falls back to English."""
    e = env if env is not None else os.environ
    for key in ("SIOS_LANG", "LC_ALL", "LC_MESSAGES", "LANG"):
        val = (e.get(key) or "").strip().lower()
        if val.startswith("fr"):
            return "fr"
        if val.startswith("ru"):
            return "ru"
        if val.startswith("en"):
            return "en"
    kb = (
        keyboard_layout
        if keyboard_layout is not None
        else (e.get("XKB_DEFAULT_LAYOUT") or e.get("KEYMAP") or "")
    ).strip().lower()
    if kb:
        primary_kb = kb.split(",")[0].split("(")[0].strip()
        if primary_kb in {"fr", "fr-latin9", "azerty", "be", "ca"}:
            return "fr"
        if primary_kb in {"ru", "ruwin", "cyrillic"}:
            return "ru"
        if primary_kb in {"us", "gb", "en", "uk"}:
            return "en"
    return "en"


def scan_sentence(scan: HardwareScanResult) -> str:
    hw = scan.hardware
    cores = int(hw.get("cpu_cores") or 1)
    ram_mb = float(hw.get("ram_mb") or 0)
    ram_gb = ram_mb / 1024.0
    from sios.perf.profile import build_diet_plan

    tier = build_diet_plan(ram_gb=ram_mb / 1024.0, cores=max(1, cores), has_gpu=bool(hw.get("gpus"))).tier
    word = PERF_MODE_WORDS.get(tier, "Mid")
    return f"Your PC: {cores} cores, {ram_gb:.0f} GB. I'll run in {word} mode."


def perf_tier_of(scan: HardwareScanResult | None) -> str:
    if scan is None:
        return "mid"
    hw = scan.hardware
    from sios.perf.profile import build_diet_plan

    cores = int(hw.get("cpu_cores") or 1)
    return build_diet_plan(
        ram_gb=float(hw.get("ram_mb") or 0) / 1024.0,
        cores=max(1, cores),
        has_gpu=bool(hw.get("gpus")),
    ).tier


def suggestions_for_tier(tier: str) -> list[str]:
    return list(TIER_SUGGESTIONS.get(tier, TIER_SUGGESTIONS["mid"]))


def wifi_needed(scan: HardwareScanResult | None, *, sys_net_dir: Path | None = None) -> bool:
    """Offer Wi-Fi only when the PC is offline and a wireless interface exists."""
    if scan is None or scan.network_online:
        return False
    net = sys_net_dir if sys_net_dir is not None else Path("/sys/class/net")
    if not net.is_dir():
        return False
    try:
        for entry in net.iterdir():
            if (entry / "wireless").exists() or (entry / "phy80211").exists():
                return True
    except OSError:
        return False
    return False


def import_estimate(source_home: Path | None, dest_home: Path | None = None) -> dict[str, Any]:
    """Size and time estimate for the optional old-OS import. Never copies."""
    if source_home is None or not Path(source_home).is_dir():
        return {"available": False, "summary": "Size estimate appears once your old OS files are found."}
    from sios.importer.transfer import estimate_import_size

    dest = dest_home or Path.home()
    try:
        est = estimate_import_size(Path(source_home), dest)
    except Exception:
        return {"available": False, "summary": "Size estimate unavailable."}
    data = est.to_dict() if hasattr(est, "to_dict") else {}
    total = int(data.get("total_bytes") or 0)
    seconds = max(1, int(total / (40 * 1024 * 1024))) if total else 0
    if seconds < 60:
        time_txt = f"about {seconds} seconds" if seconds else "under a second"
    else:
        time_txt = f"about {max(1, round(seconds / 60))} minutes"
    size_txt = str(data.get("summary") or f"{total} bytes")
    return {
        "available": True,
        "total_bytes": total,
        "file_count": int(data.get("file_count") or 0),
        "estimated_seconds": seconds,
        "summary": f"{size_txt}. Estimated time: {time_txt}.",
    }


def _progress_path() -> Path:
    from sios.paths import sios_home

    return sios_home() / PROGRESS_FILE


def save_progress(flow: "FirstBootFlow") -> None:
    """Persist onboarding progress atomically so a power cut can resume."""
    path = _progress_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "step": flow.step.value,
        "choices": flow.choices.to_dict(),
        "old_os_label": flow.old_os_label,
        "language_detected": getattr(flow, "language_detected", "en"),
    }
    from sios.core.atomic import write_atomic_json

    write_atomic_json(path, payload, keep_backup=True)


def load_progress() -> dict[str, Any] | None:
    from sios.core.atomic import read_json_with_recovery

    data, _ = read_json_with_recovery(_progress_path(), default=None)
    return data if isinstance(data, dict) else None


def clear_progress() -> None:
    try:
        _progress_path().unlink()
    except OSError:
        pass


def redo_setup() -> dict[str, Any]:
    """Restart onboarding from the beginning. Keeps existing settings until new choices are applied."""
    update_config(first_boot_onboarding_done=False)
    clear_progress()
    return {"ok": True, "message": "Setup will start again.", "step": FirstBootStep.SCAN.value}


def voice_preview_text(voice: str, language: str = "en") -> str:
    lang = language if language in {"en", "fr", "ru"} else "en"
    table = {
        "en": {"male": "Hello. I'm SiOS. This is the male voice.", "female": "Hello. I'm SiOS. This is the female voice."},
        "fr": {"male": "Bonjour. Je suis SiOS. Voici la voix masculine.", "female": "Bonjour. Je suis SiOS. Voici la voix féminine."},
        "ru": {"male": "Здравствуйте. Я SiOS. Это мужской голос.", "female": "Здравствуйте. Я SiOS. Это женский голос."},
    }
    return table[lang].get(voice, table[lang]["male"])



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


def _friendly_ai_tier_label(model_name: str, tier: str) -> str:
    """Plain-English description of the selected local AI — never leaks raw model tags."""
    low = (model_name or "").strip().lower()
    if "0.5b" in low or tier in {"nano", "minimal"}:
        return "lightweight local AI selected"
    if "1.5b" in low or tier in {"lite", "light"}:
        return "fast local AI selected"
    if "3b" in low or tier == "standard":
        return "balanced local AI selected"
    if "7b" in low or "14b" in low or tier in {"performance", "full"}:
        return "full-power local AI selected"
    return "fast local AI selected"


def _friendly_gpu_label(gpus: list[Any]) -> str:
    if not gpus:
        return "built-in graphics"
    first = gpus[0]
    vendor = str(first.get("vendor") if isinstance(first, dict) else getattr(first, "vendor", "") or "").strip()
    if vendor and vendor.lower() not in {"unknown", "none"}:
        return f"{vendor} graphics ready"
    return "dedicated graphics ready"


def _friendly_storage_label(hw: dict[str, Any]) -> str:
    free_gb = float(hw.get("storage_free_gb") or 0.0)
    total_gb = float(hw.get("storage_total_gb") or 0.0)
    if free_gb >= 1.0:
        return f"{free_gb:.0f} GB free space"
    if total_gb >= 1.0:
        return f"{total_gb:.0f} GB storage"
    return ""


def welcome_hardware_detail(scan: HardwareScanResult | None) -> str:
    """Calm, jargon-free hardware & AI summary for the first-boot Welcome screen."""
    if scan is None:
        return "Getting to know your PC — you can skip any step."
    hw = scan.hardware or {}
    cores = int(hw.get("cpu_cores") or 1)
    ram_gb = float(hw.get("ram_mb") or 0.0) / 1024.0
    gpu_txt = _friendly_gpu_label(list(hw.get("gpus") or []))
    storage_txt = _friendly_storage_label(hw)
    ai_txt = _friendly_ai_tier_label(scan.ai_model, scan.comfort_tier)
    parts = [f"{cores} cores", f"{ram_gb:.0f} GB memory", gpu_txt]
    if storage_txt:
        parts.append(storage_txt)
    parts.append(ai_txt)
    return "Your PC is ready — " + ", ".join(parts) + "."


def mic_status_note(scan: HardwareScanResult | None) -> str:
    """Plain-English microphone note for the Welcome voice picker."""
    if scan is not None and not scan.mic_available:
        return "No mic detected — you can type anytime."
    return "Microphone ready — you can speak or type anytime."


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
                driver_summary = f"Found {len(gaps)} driver improvement(s) ready when you want ({len(plan.steps)} step(s))."
        except Exception:
            driver_summary = "Drivers checked."

    # Short, warm, human-friendly summary — never a raw technical dump or model tag
    tier_word = _friendly_tier_label(adaptive.tier)
    ai_word = _friendly_ai_tier_label(model_spec.name, adaptive.tier)
    gpu_word = _friendly_gpu_label(profile.gpus)
    storage_word = _friendly_storage_label(profile.to_dict())
    io_bits: list[str] = []
    if audio_ok and mic_ok:
        io_bits.append("Sound & mic ready")
    elif audio_ok:
        io_bits.append("Sound ready")
    else:
        io_bits.append("No mic detected — you can type anytime")
    if net_ok:
        io_bits.append("Online")
    else:
        io_bits.append("Offline-ready")
    summary_parts = [tier_word, f"{profile.cpu_cores} cores", f"{ram_gb:.0f} GB memory", gpu_word]
    if storage_word:
        summary_parts.append(storage_word)
    summary_parts.extend([ai_word, *io_bits])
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
        self.language_detected: str = detect_default_language()
        self.choices.language = self.language_detected
        self.skipped: list[str] = []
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
        detected = detect_default_language()
        self.language_detected = detected
        self.choices.language = detected
        save_progress(self)
        return self.step

    def choose_language(self, lang: str) -> FirstBootStep:
        norm = (lang or "en").strip().lower()
        if norm not in {"en", "fr", "ru"}:
            norm = "en"
        self.choices.language = norm
        self.step = FirstBootStep.VOICE
        save_progress(self)
        return self.step

    def choose_voice(self, voice: str) -> FirstBootStep:
        norm = (voice or "male").strip().lower()
        if norm in {"1", "m", "male", "male2", "male voice 2", "calm male"}:
            norm = "male"
        elif norm in {"2", "f", "female", "female3", "female voice 3", "warm female"}:
            norm = "female"
        elif norm in {"3", "silent", "quiet", "off", "text", "quiet / text only", "text only"}:
            norm = "silent"
        else:
            norm = "male"
        self.choices.voice = norm
        self.step = FirstBootStep.WIFI if wifi_needed(self.scan) else FirstBootStep.MODE
        save_progress(self)
        return self.step

    def choose_mode(self, mode: str) -> FirstBootStep:
        norm = (mode or "local").strip().lower()
        self.choices.mode = "connected" if norm in {"connected", "online", "2"} else "local"
        self.step = FirstBootStep.ANTS
        save_progress(self)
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
        save_progress(self)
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
        save_progress(self)
        return self.step

    def choose_wifi(self, choice: str = "skip") -> FirstBootStep:
        """Wi-Fi is optional. Skipping keeps the PC offline-ready."""
        self.choices_wifi = (choice or "skip").strip().lower()
        self.step = FirstBootStep.MODE
        save_progress(self)
        return self.step

    def skip_step(self) -> FirstBootStep:
        """Skip the current step using its sensible default."""
        step = self.step
        self.skipped.append(step.value)
        if step == FirstBootStep.SCAN:
            return self.finish_scan()
        if step == FirstBootStep.LANGUAGE:
            return self.choose_language(self.language_detected)
        if step == FirstBootStep.VOICE:
            return self.choose_voice(self.choices.voice or "male")
        if step == FirstBootStep.WIFI:
            return self.choose_wifi("skip")
        if step == FirstBootStep.MODE:
            return self.choose_mode("local")
        if step == FirstBootStep.ANTS:
            return self.choose_ants("off")
        if step == FirstBootStep.IMPORT:
            return self.choose_import("not_now")
        return step

    def answer_by_voice(self, text: str) -> FirstBootStep:
        """Map a short spoken answer onto the current step. Unknown speech skips with the default."""
        t = (text or "").strip().lower()
        step = self.step
        if any(w in t for w in ("skip", "passer", "пропуст", "default", "continue", "next")):
            return self.skip_step()
        if step == FirstBootStep.SCAN:
            return self.finish_scan()
        if step == FirstBootStep.LANGUAGE:
            if "fran" in t or t == "fr":
                return self.choose_language("fr")
            if "russ" in t or "рус" in t or t == "ru":
                return self.choose_language("ru")
            if "english" in t or "anglais" in t or t == "en":
                return self.choose_language("en")
            return self.skip_step()
        if step == FirstBootStep.VOICE:
            if "female" in t or "femme" in t or "жен" in t:
                return self.choose_voice("female")
            if "text" in t or "quiet" in t or "silent" in t:
                return self.choose_voice("silent")
            if "male" in t or "homme" in t or "муж" in t:
                return self.choose_voice("male")
            return self.skip_step()
        if step == FirstBootStep.WIFI:
            return self.choose_wifi("skip" if "skip" in t or not t else "connect")
        if step == FirstBootStep.MODE:
            if "connect" in t:
                return self.choose_mode("connected")
            return self.choose_mode("local")
        if step == FirstBootStep.ANTS:
            if any(w in t for w in ("join", "yes", "oui", "да")) and "don't" not in t and "not" not in t:
                return self.choose_ants("full")
            return self.choose_ants("off")
        if step == FirstBootStep.IMPORT:
            if "never" in t or "jamais" in t:
                return self.choose_import("never")
            if any(w in t for w in ("yes", "bring", "oui")):
                return self.choose_import("yes")
            return self.choose_import("not_now")
        return step

    def set_language(self, lang: str) -> str:
        """One-tap inline language change without advancing a multi-screen wizard."""
        norm = (lang or "en").strip().lower()
        if norm not in {"en", "fr", "ru"}:
            norm = "en"
        self.choices.language = norm
        save_progress(self)
        return norm

    def cycle_language(self) -> str:
        """Cycle EN -> FR -> RU -> EN in one tap."""
        order = ("en", "fr", "ru")
        cur = self.choices.language if self.choices.language in order else "en"
        nxt = order[(order.index(cur) + 1) % len(order)]
        return self.set_language(nxt)

    def set_voice(self, voice: str) -> str:
        """Inline voice choice without advancing a multi-screen wizard."""
        norm = (voice or "male").strip().lower()
        if norm in {"1", "m", "male", "male2", "male voice 2", "calm male"}:
            norm = "male"
        elif norm in {"2", "f", "female", "female3", "female voice 3", "warm female"}:
            norm = "female"
        elif norm in {"3", "silent", "quiet", "off", "text", "quiet / text only", "text only"}:
            norm = "silent"
        else:
            norm = "male"
        self.choices.voice = norm
        save_progress(self)
        return norm

    def set_wake_word(self, enabled: bool) -> bool:
        """Inline wake-word opt-in (OFF by default)."""
        self.choices.wake_word_enabled = bool(enabled)
        save_progress(self)
        return self.choices.wake_word_enabled

    def set_mic_consent(self, granted: bool) -> bool:
        """Record first-run plain-language mic consent; turns conversation mode on if granted."""
        self.choices.mic_consent_asked = True
        self.choices.mic_consent_granted = bool(granted)
        save_progress(self)
        return self.choices.mic_consent_granted

    def set_allow_auto_app_installs(self, allowed: bool) -> bool:
        """One-time first-run permission: 'Let SiOS install and set up apps for me' (default on)."""
        self.choices.allow_auto_app_installs = bool(allowed)
        save_progress(self)
        return self.choices.allow_auto_app_installs

    def set_mode(self, mode: str) -> str:
        """Explicit inline connection mode choice ('local' default, never silently 'connected')."""
        norm = (mode or "local").strip().lower()
        self.choices.mode = "connected" if norm in {"connected", "online", "2"} else "local"
        save_progress(self)
        return self.choices.mode

    def set_ants(self, opt_in: bool | str) -> str:
        """Explicit inline Ants sharing choice ('off' default, never silently enabled)."""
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
        save_progress(self)
        return self.choices.ants_level

    def set_accessibility(
        self,
        *,
        large_text: bool | None = None,
        high_contrast: bool | None = None,
    ) -> dict[str, bool]:
        """Inline accessibility toggles reachable during first-run."""
        if large_text is not None:
            self.choices.large_text = bool(large_text)
        if high_contrast is not None:
            self.choices.high_contrast = bool(high_contrast)
        save_progress(self)
        return {
            "large_text": self.choices.large_text,
            "high_contrast": self.choices.high_contrast,
        }

    def set_import_choice(self, choice: str) -> str:
        """Inline old-OS import choice for alongside installs."""
        norm = (choice or "not_now").strip().lower()
        if norm in {"yes", "y", "1", "accept"}:
            self.choices.import_choice = "yes"
        elif norm in {"never", "no", "n", "3"}:
            self.choices.import_choice = "never"
        else:
            self.choices.import_choice = "not_now"
        save_progress(self)
        return self.choices.import_choice

    def welcome_state(self, *, sys_net_dir: Path | None = None) -> dict[str, Any]:
        """Single-screen Welcome state (ADR 0180): at most 1 screen before the glass bar."""
        if self.scan is None:
            self.perform_scan(run_autopilot=False)
        assert self.scan is not None
        tier = perf_tier_of(self.scan)
        return {
            "screens_before_glass_bar": 1,
            "tier": tier,
            "scan_sentence": scan_sentence(self.scan),
            "hardware_detail": welcome_hardware_detail(self.scan),
            "mic_note": mic_status_note(self.scan),
            "language": self.choices.language,
            "language_detected": self.language_detected,
            "languages": list(SUPPORTED_LANGUAGES),
            "voice": self.choices.voice,
            "wake_word_enabled": self.choices.wake_word_enabled,
            "mic_consent_prompt": MIC_CONSENT_PROMPT,
            "mic_consent_asked": self.choices.mic_consent_asked,
            "mic_consent_granted": self.choices.mic_consent_granted,
            "app_install_permission_label": APP_INSTALL_PERMISSION_LABEL,
            "allow_auto_app_installs": self.choices.allow_auto_app_installs,
            "voices": [dict(v) for v in VOICE_OPTIONS],
            "show_wifi": wifi_needed(self.scan, sys_net_dir=sys_net_dir),
            "network_online": bool(self.scan.network_online),
            "mode": self.choices.mode,
            "ants_level": self.choices.ants_level,
            "privacy_summary": CONNECTION_EXPLAIN,
            "ants_summary": ANTS_HONEST_SUMMARY,
            "privacy_verify_note": PRIVACY_VERIFY_LINK,
            "large_text": self.choices.large_text,
            "high_contrast": self.choices.high_contrast,
            "show_import": self.needs_import_step,
            "old_os_label": self.old_os_label,
            "import_choice": self.choices.import_choice or "not_now",
            "try_saying": suggestions_for_tier(tier),
        }

    def complete_quick_start(self) -> dict[str, Any]:
        """Complete first-run in one step using smart defaults + any inline toggles."""
        if self.needs_import_step and not self.choices.import_choice:
            self.choices.import_choice = "not_now"
        return self.apply()

    def restore_progress(self) -> bool:
        data = load_progress()
        if not data or self.applied:
            return False
        try:
            self.step = FirstBootStep(str(data.get("step") or "scan"))
        except ValueError:
            return False
        ch = data.get("choices") or {}
        if isinstance(ch, dict):
            for key in (
                "language",
                "voice",
                "wake_word_enabled",
                "mic_consent_asked",
                "mic_consent_granted",
                "allow_auto_app_installs",
                "mode",
                "ants_level",
                "import_choice",
                "large_text",
                "high_contrast",
            ):
                if key in ch:
                    setattr(self.choices, key, ch[key])
        self.language_detected = str(data.get("language_detected") or self.language_detected)
        return True

    def ready_screen(self) -> dict[str, Any]:
        tier = perf_tier_of(self.scan)
        return {
            "prompt": "What do you want to do today?",
            "chips": suggestions_for_tier(tier),
            "tip": HANDS_FREE_TIP,
            "tier": tier,
            "scan_sentence": scan_sentence(self.scan) if self.scan else "",
        }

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

        # 2. Voice, wake-word opt-in & STT language + Human Settings sync
        vs = load_voice_settings()
        if self.choices.voice == "silent":
            vs.enabled = False
        else:
            vs.enabled = True
            vs.gender = self.choices.voice
        vs.wake_word_enabled = bool(self.choices.wake_word_enabled)
        vs.mic_consent_asked = bool(self.choices.mic_consent_asked)
        vs.mic_consent_granted = bool(self.choices.mic_consent_granted)
        if self.choices.mic_consent_granted:
            vs.conversation_mode_enabled = True
        vs.stt_language = self.choices.language
        save_voice_settings(vs)
        try:
            from sios.security.priv_helper import set_app_install_permission

            set_app_install_permission(bool(self.choices.allow_auto_app_installs))
        except Exception:
            update_config(allow_auto_app_installs=bool(self.choices.allow_auto_app_installs))
        try:
            from sios.core.human_settings import sync_from_external

            sync_from_external("voice_muted", not vs.enabled, source="first_boot")
            if vs.gender in ("male", "female"):
                sync_from_external("voice_gender", vs.gender, source="first_boot")
        except Exception:
            pass

        # 2b. Accessibility toggles (large text, high contrast)
        try:
            from sios.accessibility.settings import load_settings as load_a11y, save_settings as save_a11y

            a11y = load_a11y()
            a11y["large_text"] = bool(self.choices.large_text)
            a11y["high_contrast"] = bool(self.choices.high_contrast)
            save_a11y(a11y)
            try:
                from sios.core.human_settings import sync_from_external

                sync_from_external("high_contrast", bool(self.choices.high_contrast), source="first_boot")
                if self.choices.large_text:
                    sync_from_external("text_size", "large", source="first_boot")
            except Exception:
                pass
        except Exception:
            pass

        # 3. Ants network (off by default unless explicitly opted in)
        set_ants_level(self.choices.ants_level, confirm=True)

        # 4. Optional one-time old-OS file import decision
        if self.old_os_label and self.choices.import_choice:
            self.import_offer = record_offer_response(self.choices.import_choice, self.old_os_label)

        self.step = FirstBootStep.READY
        self.applied = True
        clear_progress()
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

