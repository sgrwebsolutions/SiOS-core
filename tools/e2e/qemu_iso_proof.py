#!/usr/bin/env python3
"""Reusable automated QEMU ISO install-to-desktop proof for SiOS (ADR 0099 / ADR 0123 / ADR 0134 / ADR 0142 / ADR 0146).

Boots a built SiOS live ISO in QEMU, verifies live networking + apt-update +
unauthenticated firewall rejection, installs SiOS onto a fresh virtual disk via
authenticated sios-priv-helper, reboots from the installed disk ONLY (no ISO attached),
and verifies:
  1. /home/sios ownership is sios:sios (mode 700)
  2. NetworkManager is active with an IPv4 address
  3. /etc/sios-live-iso marker was removed on the installed system
  4. install-disk is refused on the installed system (non-zero exit code)
  5. Breath desktop processes (labwc / sios ui) start on tty1
  6. verify_protected_core() reports healthy=True (0 mismatches, 0 missing)
  7. Core CLI & rewind_hub features (chain, apps-ready, app-plan, checkup, rewind_hub)
  8. Audit 5 live security & NLU checks (SSRF localtest.me, Documents/passwords.txt,
     natural-language slow-laptop & deleted-essay routing, BreathShellServer GET / token/cookie leak)
  9. Upgrades 59-65 live VM checks (sios undo, preflight 7 pillars, mode status,
     open-any vlc-setup.exe native route, human_errors.translate_error)
 10. Upgrades 67-69 live VM checks (sios resume continuity, sios catchup status preview_only,
     sios privacy-receipt --verify SHA-256, sios want "play Cyberpunk" hardware-honest guidance)
 11. Optional QEMU screendump PNG is captured after desktop renders

Usage:
  python3 tools/e2e/qemu_iso_proof.py --iso path/to/sios.iso [--screenshot out.png]
"""

from __future__ import annotations

import argparse
import json
import os
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

KEYMAP: dict[str, str] = {
    "a": "a", "b": "b", "c": "c", "d": "d", "e": "e", "f": "f", "g": "g", "h": "h",
    "i": "i", "j": "j", "k": "k", "l": "l", "m": "m", "n": "n", "o": "o", "p": "p",
    "q": "q", "r": "r", "s": "s", "t": "t", "u": "u", "v": "v", "w": "w", "x": "x",
    "y": "y", "z": "z", "0": "0", "1": "1", "2": "2", "3": "3", "4": "4", "5": "5",
    "6": "6", "7": "7", "8": "8", "9": "9", "-": "minus", "_": "shift-minus",
    ".": "dot", "/": "slash", " ": "spc", "\n": "ret",
}


def mon_cmd(mon_sock: str, cmd: str, wait: float = 0.25) -> str:
    """Send one command to the QEMU monitor unix socket."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(mon_sock)
    try:
        try:
            s.recv(4096)
        except OSError:
            pass
        s.sendall((cmd + "\n").encode("utf-8"))
        time.sleep(wait)
        try:
            return s.recv(8192).decode("utf-8", errors="replace")
        except OSError:
            return ""
    finally:
        s.close()


def send_text_mon(mon_sock: str, text: str) -> None:
    """Type ASCII text into QEMU tty1 via monitor sendkey."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(mon_sock)
    try:
        try:
            s.recv(4096)
        except OSError:
            pass
        for ch in text:
            k = KEYMAP.get(ch)
            if not k:
                continue
            s.sendall(f"sendkey {k}\n".encode("utf-8"))
            time.sleep(0.06)
        time.sleep(0.2)
    finally:
        s.close()


class SerialClient:
    """Non-blocking unix-socket client for QEMU ttyS0 serial console."""

    def __init__(self, ser_sock: str) -> None:
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.connect(ser_sock)
        self.s.setblocking(False)
        self.buf = ""

    def read_until(self, needles: list[str], timeout: float = 180.0) -> str:
        deadline = time.time() + timeout
        start_len = len(self.buf)
        while time.time() < deadline:
            r, _, _ = select.select([self.s], [], [], 0.25)
            if r:
                try:
                    data = self.s.recv(8192)
                    if data:
                        self.buf += data.decode("utf-8", errors="replace")
                except OSError:
                    pass
            recent = self.buf[start_len:]
            for needle in needles:
                if needle in recent:
                    return recent
        return self.buf[start_len:]

    def send(self, text: str) -> None:
        self.s.sendall(text.encode("utf-8"))

    def close(self) -> None:
        self.s.close()


def wait_for_sock(path: Path, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists():
            time.sleep(0.3)
            return
        time.sleep(0.2)
    raise RuntimeError(f"QEMU socket did not appear: {path}")


def _kvm_usable() -> bool:
    """True only if /dev/kvm can actually be opened. A stale device node is not enough."""
    if not (os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK)):
        return False
    try:
        fd = os.open("/dev/kvm", os.O_RDWR)
    except OSError:
        return False
    os.close(fd)
    return True


def qemu_base_args(mon: Path, ser: Path, *, memory_mb: int = 2048, cpus: int = 2) -> list[str]:
    args = ["qemu-system-x86_64", "-m", str(memory_mb), "-smp", str(cpus)]
    if _kvm_usable():
        args.extend(["-enable-kvm", "-cpu", "host"])
    args.extend([
        "-nic", "user,model=virtio-net-pci",
        "-vga", "std",
        "-display", "none",
        "-monitor", f"unix:{mon},server,nowait",
        "-serial", f"unix:{ser},server,nowait",
    ])
    return args


def login_ttyS0(sc: SerialClient, mon: Path, password: str) -> None:
    for attempt in range(1, 4):
        print(f"Logging in on ttyS0 as sios (attempt {attempt})...", flush=True)
        sc.send("sios\n")
        pw_prompt = sc.read_until(["Password:"], timeout=25)
        if "Password:" not in pw_prompt:
            sc.send("\n")
            sc.read_until(["login:"], timeout=15)
            continue
        sc.send(f"{password}\n")
        out = sc.read_until(["$ ", "Login incorrect", "New password:"], timeout=25)
        if "New password:" in out:
            sc.send(f"{password}\n")
            sc.read_until(["Confirm password:"], timeout=15)
            sc.send(f"{password}\n")
            out = sc.read_until(["$ "], timeout=20)
        if "$ " in out:
            print("Logged into bash shell on ttyS0.", flush=True)
            return
        send_text_mon(str(mon), f"{password}\n")
        time.sleep(1.5)
        send_text_mon(str(mon), f"{password}\n")
        time.sleep(4)
        sc.read_until(["login:"], timeout=20)
    raise RuntimeError("Failed to log in on ttyS0 as sios")


def _u94_u96_dialogue_planner_probe_snippet() -> str:
    """Return installed-guest Python snippet verifying U94-U96 dialogue follow-ups, multi-step safety & 0600 state."""
    return (
        "    import stat as _u96stat, tempfile as _u96tf\n"
        "    from sios.core.chat_router import route_chat_message as _u96_route\n"
        "    from sios.core.dialogue_state import dialogue_state_path as _u96_dspath\n"
        "    from sios.core.local_planner import propose_local_ai_plan as _u96_plan\n"
        "    _u96_td = _u96tf.TemporaryDirectory()\n"
        "    try:\n"
        "        _u96_base = Path(_u96_td.name) / 'sios_home'\n"
        "        _u96_home = Path(_u96_td.name) / 'user_home'\n"
        "        (_u96_home / 'Documents').mkdir(parents=True, exist_ok=True)\n"
        "        (_u96_home / 'Downloads').mkdir(parents=True, exist_ok=True)\n"
        "        _u96_base.mkdir(parents=True, exist_ok=True)\n"
        "        _u96_t1 = _u96_route('mute audio', base_dir=_u96_base, home_dir=_u96_home, record_continuity=True)\n"
        "        _u96_t2 = _u96_route('do that again', base_dir=_u96_base, home_dir=_u96_home, record_continuity=True)\n"
        "        _u96_followup_ok = bool(_u96_t1.handled) and bool(_u96_t2.handled) and ((_u96_t2.data or {}).get('resolved_command') == 'mute audio')\n"
        "        _u96_ms = _u96_route('create folder ProbeAlpha in Documents then remind me at 6pm', base_dir=_u96_base, home_dir=_u96_home, record_continuity=True)\n"
        "        _u96_steps = ((_u96_ms.data or {}).get('plan') or {}).get('steps') or []\n"
        "        _u96_multistep_ok = bool(_u96_ms.handled) and (len(_u96_steps) >= 2) and (not bool((_u96_ms.data or {}).get('mutated'))) and (not (_u96_home / 'Documents' / 'ProbeAlpha').exists())\n"
        "        _u96_nomodel = _u96_plan('organize my workspace', base_dir=_u96_base, home_dir=_u96_home, ai_backend_factory=lambda: type('_NoModel', (), {'name': 'mock'})(), use_cache=False)\n"
        "        _u96_nomodel_ok = (not _u96_nomodel.valid) and (_u96_nomodel.rejection_reason == 'no_local_backend') and ('1.' in _u96_nomodel.fallback_reply) and ('2.' in _u96_nomodel.fallback_reply) and ('3.' in _u96_nomodel.fallback_reply)\n"
        "        _u96_ds_path = _u96_dspath(_u96_base)\n"
        "        _u96_perm_ok = _u96_ds_path.is_file() and (_u96stat.S_IMODE(_u96_ds_path.stat().st_mode) == 0o600)\n"
        "        u94_u96_dialogue_planner_ok = bool(_u96_followup_ok and _u96_multistep_ok and _u96_nomodel_ok and _u96_perm_ok)\n"
        "    finally:\n"
        "        _u96_td.cleanup()\n"
    )



def _u97_field_kit_probe_snippet() -> str:
    """Return the installed-guest Python snippet verifying U97 field kit, scrubbing, and safe-graphics GRUB."""
    return (
        "u97_field_kit_ok = False\n"
        "if True:\n"
        "    import re as _u97re, stat as _u97stat, tempfile as _u97tf\n"
        "    from pathlib import Path as _u97P\n"
        "    from sios.core.field_kit import run_field_kit as _u97_run, save_field_report as _u97_save\n"
        "    from sios.install.grub import parse_menu_entries as _u97_top, parse_all_menu_entries as _u97_all\n"
        "    _u97_td = _u97tf.TemporaryDirectory(prefix='sios-u97-probe-')\n"
        "    try:\n"
        "        _u97_rep = _u97_run()\n"
        "        _u97_saved = _u97_save(_u97_rep, output_dir=_u97_td.name)\n"
        "        _u97_md = _u97P(_u97_saved['md_path'])\n"
        "        _u97_js = _u97P(_u97_saved['json_path'])\n"
        "        _u97_txt = _u97_md.read_text(encoding='utf-8') + chr(10) + _u97_js.read_text(encoding='utf-8')\n"
        "        _u97_no_mac = _u97re.search(r'\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b', _u97_txt) is None\n"
        "        _u97_no_uuid = _u97re.search(r'\b[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\b', _u97_txt) is None\n"
        "        _u97_perm = (_u97stat.S_IMODE(_u97_md.stat().st_mode) == 0o600) and (_u97stat.S_IMODE(_u97_js.stat().st_mode) == 0o600)\n"
        "        _u97_grub_p = _u97P('/boot/grub/grub.cfg')\n"
        "        _u97_grub_txt = _u97_grub_p.read_text(encoding='utf-8', errors='replace') if _u97_grub_p.is_file() else ''\n"
        "        _u97_grub_ok = ('SiOS (safe graphics)' in _u97_all(_u97_grub_txt)) and ('nomodeset' in _u97_grub_txt) and ('sios.safe_graphics=1' in _u97_grub_txt) and (_u97_top(_u97_grub_txt) == ['SiOS'])\n"
        "        u97_field_kit_ok = bool((len(_u97_rep.get('checks') or []) == 10) and _u97_rep.get('read_only') and _u97_no_mac and _u97_no_uuid and _u97_perm and _u97_grub_ok)\n"
        "    finally:\n"
        "        _u97_td.cleanup()\n"
    )

def _u100_hybrid_modes_and_opener_probe_snippet() -> str:
    """Return the installed-guest Python snippet verifying U100 Hybrid clarify+execute, Talk/Hybrid/Manual modes, and Open Anything hardening."""
    return (
        "u100_hybrid_clarify_ok = False\n"
        "u100_modes_ok = False\n"
        "u100_open_anything_ok = False\n"
        "if True:\n"
        "    import os as _u100os, tempfile as _u100tf\n"
        "    from pathlib import Path as _u100P\n"
        "    from sios.core.mode_bridge import switch_mode as _u100_sw, get_mode_state as _u100_gm\n"
        "    from sios.core.local_planner import propose_local_ai_plan as _u100_plan\n"
        "    from sios.core.chat_router import route_chat_message as _u100_route\n"
        "    from sios.opener.resolve import open_anything as _u100_open\n"
        "    _u100_td = _u100tf.TemporaryDirectory(prefix='sios-u100-probe-')\n"
        "    try:\n"
        "        _u100_root = _u100P(_u100_td.name)\n"
        "        _u100_home = _u100_root / 'home'\n"
        "        (_u100_home / 'Documents').mkdir(parents=True, exist_ok=True)\n"
        "        (_u100_home / 'Documents' / 'notes.txt').write_text('hello from u100', encoding='utf-8')\n"
        "        _u100_base = _u100_root / 'sios'\n"
        "        _u100_base.mkdir(parents=True, exist_ok=True)\n"
        "        _u100_sw('hybrid', reason='u100_probe', sios_home=_u100_base)\n"
        "        _u100_m_hyb = _u100_gm(sios_home=_u100_base).get('mode')\n"
        "        _u100_pres = _u100_plan('open something useful', base_dir=_u100_base, home_dir=_u100_home, llm_fn=lambda _p: '{\"s\":[{\"a\":\"open\",\"t\":\"something\"}]}', allow_escalation=False)\n"
        "        _u100_opts = list(_u100_pres.clarify_options or [])\n"
        "        _u100_exec_ok = False\n"
        "        if _u100_opts and _u100_opts[0].get('prompt'):\n"
        "            _u100_er = _u100_route(str(_u100_opts[0]['prompt']), base_dir=_u100_base)\n"
        "            _u100_exec_ok = bool(_u100_er.handled and str(_u100_er.reply or '').strip())\n"
        "        _u100_idx_html = _u100P('/opt/sios/src/sios/ui/web/index.html').read_text(encoding='utf-8', errors='replace')\n"
        "        _u100_dom_ok = ('id=\"hybrid-clarify-choices\"' in _u100_idx_html) and ('renderHybridClarifyChoices' in _u100_idx_html)\n"
        "        u100_hybrid_clarify_ok = bool(_u100_m_hyb == 'hybrid' and _u100_pres.needs_clarification and (1 <= len(_u100_opts) <= 2) and all(o.get('label') and o.get('prompt') for o in _u100_opts) and _u100_exec_ok and _u100_dom_ok)\n"
        "        _u100_sw('talk', reason='u100_probe', sios_home=_u100_base)\n"
        "        _m1 = _u100_gm(sios_home=_u100_base).get('mode')\n"
        "        _talk_r = _u100_route('how much ram do I have', base_dir=_u100_base)\n"
        "        _u100_sw('hybrid', reason='u100_probe', sios_home=_u100_base)\n"
        "        _m2 = _u100_gm(sios_home=_u100_base).get('mode')\n"
        "        _u100_sw('manual', reason='u100_probe', sios_home=_u100_base)\n"
        "        _m3 = _u100_gm(sios_home=_u100_base).get('mode')\n"
        "        _u100_sw('talk', reason='u100_probe', sios_home=_u100_base)\n"
        "        u100_modes_ok = bool(_m1 == 'talk' and _m2 == 'hybrid' and _m3 == 'manual' and _talk_r.handled and ('ram' in str(_talk_r.reply).lower() or 'gb' in str(_talk_r.reply).lower() or 'mb' in str(_talk_r.reply).lower()))\n"
        "        _old_sim = _u100os.environ.get('SIOS_OPEN')\n"
        "        _u100os.environ['SIOS_OPEN'] = 'simulate'\n"
        "        try:\n"
        "            _f_empty = _u100_root / 'empty.exe'; _f_empty.write_bytes(b'')\n"
        "            _r_empty = _u100_open(str(_f_empty), assume_yes=True)\n"
        "            _f_html = _u100_root / 'broken.AppImage'; _f_html.write_bytes(b'<!DOCTYPE html><html>404</html>')\n"
        "            _r_html = _u100_open(str(_f_html), assume_yes=True)\n"
        "            _f_dmg = _u100_root / 'MacTool.dmg'; _f_dmg.write_bytes(bytes(2048) + b'koly' + bytes(508))\n"
        "            _r_dmg = _u100_open(str(_f_dmg), assume_yes=True)\n"
        "            _f_unk = _u100_root / 'mystery.qzx'; _f_unk.write_bytes(bytes([0x99, 0x88, 0x77, 0x66, 0x00, 0x01]) + b'bin')\n"
        "            _r_unk = _u100_open(str(_f_unk), assume_yes=True)\n"
        "            u100_open_anything_ok = bool((not _r_empty.ok) and _r_empty.strategy == 'broken_file' and ('next step:' in _r_empty.reply.lower()) and (not _r_html.ok) and _r_html.strategy == 'broken_file' and (not _r_dmg.ok) and ('mac' in _r_dmg.reply.lower()) and (not _r_unk.ok) and ('next step:' in _r_unk.reply.lower()))\n"
        "        finally:\n"
        "            if _old_sim is None: _u100os.environ.pop('SIOS_OPEN', None)\n"
        "            else: _u100os.environ['SIOS_OPEN'] = _old_sim\n"
        "    finally:\n"
        "        _u100_td.cleanup()\n"
    )


def _u104_first_run_probe_snippet() -> str:
    """Return installed-guest Python snippet verifying U104 1-screen first-run, privacy defaults & offline hints."""
    return (
        "    import os as _u104os, tempfile as _u104tf\n"
        "    from pathlib import Path as _u104P\n"
        "    from sios.accessibility.settings import load_settings as _u104_a11y\n"
        "    from sios.ants.settings import get_level as _u104_ants\n"
        "    from sios.config import load_config as _u104_cfg\n"
        "    from sios.core.chat_router import route_chat_message as _u104_route\n"
        "    from sios.first_boot import FirstBootFlow as _u104FB, should_run_first_boot as _u104_should\n"
        "    from sios.voice.config import load_voice_settings as _u104_vs\n"
        "    _u104_td = _u104tf.TemporaryDirectory(prefix='sios-u104-probe-')\n"
        "    _u104_old_sios = _u104os.environ.get('SIOS_HOME')\n"
        "    _u104_old_llm = _u104os.environ.get('SIOS_LLM')\n"
        "    try:\n"
        "        _u104_base = _u104P(_u104_td.name) / 'sios'\n"
        "        _u104_home = _u104P(_u104_td.name) / 'home'\n"
        "        _u104_base.mkdir(parents=True, exist_ok=True)\n"
        "        _u104_home.mkdir(parents=True, exist_ok=True)\n"
        "        _u104os.environ['SIOS_HOME'] = str(_u104_base)\n"
        "        _u104os.environ['SIOS_LLM'] = 'mock'\n"
        "        _u104_fb = _u104FB()\n"
        "        _u104_st = _u104_fb.welcome_state()\n"
        "        _u104_one_screen = (_u104_st.get('screens_before_glass_bar') == 1) and (_u104_st.get('mode') == 'local') and (_u104_st.get('ants_level') == 'off') and (not bool(_u104_st.get('wake_word_enabled')))\n"
        "        _u104_fb.set_accessibility(large_text=True)\n"
        "        _u104_res = _u104_fb.complete_quick_start()\n"
        "        _u104_c = _u104_cfg()\n"
        "        _u104_v = _u104_vs()\n"
        "        _u104_a = _u104_a11y()\n"
        "        _u104_hints = list(_u104_st.get('try_saying') or [])\n"
        "        _u104_hints_ok = (len(_u104_hints) == 3) and all(_u104_route(p, base_dir=_u104_base, home_dir=_u104_home).handled for p in _u104_hints)\n"
        "        u104_first_run_ok = bool(_u104_one_screen and _u104_res.get('ok') and (not _u104_should()) and (_u104_c.get('mode') == 'local') and (_u104_ants() == 'off') and (not _u104_v.wake_word_enabled) and bool(_u104_a.get('large_text')) and _u104_hints_ok)\n"
        "    finally:\n"
        "        if _u104_old_sios is None: _u104os.environ.pop('SIOS_HOME', None)\n"
        "        else: _u104os.environ['SIOS_HOME'] = _u104_old_sios\n"
        "        if _u104_old_llm is None: _u104os.environ.pop('SIOS_LLM', None)\n"
        "        else: _u104os.environ['SIOS_LLM'] = _u104_old_llm\n"
        "        _u104_td.cleanup()\n"
    )


def _u92_u93_voice_overlay_probe_snippet() -> str:
    """Return the installed-guest Python snippet verifying U92/U93 voice overlay & live wake."""
    return (
        "    u92_labwc_raise_ok = ('ForEach' in u90_rc_txt) and ('org.sios.BreathShell' in u90_rc_txt) and ('Raise' in u90_rc_txt)\n"
        "    from sios.voice.config import VoiceSettings as _U92VS\n"
        "    from sios.voice.stt import STTResult as _U92SR, initial_prompt_for_language as _u92_ip\n"
        "    from sios.ui.voice_overlay import VoiceOverlayController as _U92VC\n"
        "    u92_wake_off_ok = (not _U92VS().wake_word_enabled)\n"
        "    u92_prompt_ok = (_u92_ip('fr') == 'Salut SiOS') and (_u92_ip('en') == 'Hey SiOS') and (_u92_ip(None) is None)\n"
        "    _u92_vc_nomic = _U92VC(_U92VS(), start_capture_fn=lambda: False)\n"
        "    _u92_st_nomic = _u92_vc_nomic.summon_voice(source='ptt')\n"
        "    u92_nomic_ok = (not _u92_st_nomic.mic_available) and (not _u92_st_nomic.listening)\n"
        "    _u92_vc_nomic.close()\n"
        "    _u92_spoken = []\n"
        "    _u92_vc_ptt = _U92VC(_U92VS(enabled=True, wake_word_enabled=False), start_capture_fn=lambda: True, stop_capture_fn=lambda: b'\\x01\\x00' * 1600, stt_fn=lambda _b: _U92SR(ok=True, engine='faster-whisper', model='small', text='what time is it', language='en', latency_s=0.01), route_fn=lambda t, _c: {'reply': 'It is 10 AM.', 'needs_confirm': False}, speak_fn=lambda s: (_u92_spoken.append(s) or True))\n"
        "    _u92_vc_ptt.summon_voice(source='ptt')\n"
        "    _u92_res = _u92_vc_ptt.finish_listening_and_run()\n"
        "    u92_ptt_ok = bool(_u92_res.get('ok')) and bool(_u92_spoken) and (_u92_res.get('privacy', {}).get('network_bytes_sent', 1) == 0)\n"
        "    _u92_vc_ptt.close()\n"
        "    from sios.voice.capture import LiveWakeFrameSource as _U93LWS\n"
        "    from sios.ui.voice_overlay import HoldToTalkStateMachine as _U93HTT, StreamingTranscriptWorker as _U93STW, WakeOverlayListener as _U93WOL\n"
        "    import math as _u93m, struct as _u93s, threading as _u93th, sys as _u93sys\n"
        "    _u93_feeder = \"import sys, math, struct, time; n=8000; s=bytes(9600)+struct.pack('<8000h',*[int(9000*math.sin(2*math.pi*440*i/16000)) for i in range(n)])+bytes(28800); [sys.stdout.buffer.write(s[i:i+960]) or sys.stdout.buffer.flush() or time.sleep(0.004) for i in range(0,len(s),960)]\"\n"
        "    _u93_ev = _u93th.Event(); _u93_cmds = []\n"
        "    _u93_src = _U93LWS(command=[_u93sys.executable, '-c', _u93_feeder], backend_name='u93-stub')\n"
        "    _u93_wl = _U93WOL(enabled=True, phrase='Hey SiOS', live_source=_u93_src, spotter_fn=lambda _u: 'Hey SiOS open notes', on_wake=lambda c: (_u93_cmds.append(c), _u93_ev.set()))\n"
        "    _u93_wl.start(); _u93_woke = _u93_ev.wait(timeout=4.0); _u93_wl.stop()\n"
        "    _u93_htt = _U93HTT(hold_threshold_s=0.25)\n"
        "    _u93_htt_ok = (_u93_htt.on_press(now=1.0) == 'start') and (_u93_htt.on_release(now=1.4) == 'stop_send')\n"
        "    _u93_parts = []; _u93_pe = _u93th.Event()\n"
        "    _u93_sw = _U93STW(snapshot_pcm_fn=lambda _m: bytes([1, 0]) * 4000, stt_fn=lambda _b: _U92SR(ok=True, engine='faster-whisper', model='small', text='open notes', language='en', latency_s=0.01), on_partial=lambda t: (_u93_parts.append(t), _u93_pe.set()), interval_s=0.03, min_new_bytes=1000)\n"
        "    _u93_sw.start(); _u93_pe.wait(timeout=1.5); _u93_sw.stop()\n"
        "    u93_rc_floating_ok = ('title=\"Ask SiOS\"' in u90_rc_txt) and ('ToggleAlwaysOnTop' in u90_rc_txt)\n"
        "    u93_live_wake_ok = bool(_u93_woke and (_u93_cmds == ['open notes']) and (_u93_wl.privacy_audit.network_bytes_sent == 0) and (_u93_wl.privacy_audit.audio_files_written == 0) and _u93_htt_ok and ('open notes' in _u93_parts) and u93_rc_floating_ok)\n"
    )


def _u111_jarvis_probe_snippet() -> str:
    return (
        "    import os as _u111_os, struct as _u111_st\n"
        "    _u111_old_open = _u111_os.environ.get('SIOS_OPEN')\n"
        "    _u111_os.environ['SIOS_OPEN'] = 'simulate'\n"
        "    try:\n"
        "        _u111_dl = nc_home / 'Downloads'; _u111_dl.mkdir(parents=True, exist_ok=True)\n"
        "        _u111_pe = bytearray(0x400); _u111_pe[0:2] = b'MZ'; _u111_st.pack_into('<I', _u111_pe, 0x3C, 0x80)\n"
        "        _u111_pe[0x80:0x84] = b'PE\\x00\\x00'; _u111_st.pack_into('<H', _u111_pe, 0x84, 0x8664)\n"
        "        _u111_st.pack_into('<H', _u111_pe, 0x98, 0x20B); _u111_st.pack_into('<H', _u111_pe, 0xDC, 2)\n"
        "        (_u111_dl / 'portable-clock.exe').write_bytes(bytes(_u111_pe))\n"
        "        _u111_exe = route_chat_message('open portable-clock.exe', base_dir=nc_home, home_dir=nc_home)\n"
        "        from sios.core.human_settings import apply_human_setting as _u111_ahs\n"
        "        _u111_ahs('warm_screen', True, base_dir=nc_home)\n"
        "        _u111_rw = route_chat_message('rewind my last change', base_dir=nc_home, home_dir=nc_home)\n"
        "        import xml.etree.ElementTree as _u111_xml\n"
        "        _u111_policy = _u111_xml.parse('/usr/share/polkit-1/actions/org.sios.priv-helper.policy').getroot()\n"
        "        _u111_action = next((a for a in _u111_policy.findall('action') if a.get('id') == 'org.sios.priv-helper.app-install'), None)\n"
        "        _u111_polkit = bool(_u111_action is not None and any(a.get('key') == 'org.freedesktop.policykit.exec.argv1' and a.text == 'app-install' for a in _u111_action.findall('annotate')))\n"
        "        from sios.ui import live_conversation as _u111_live\n"
        "        from sios.ui.app import _BreathAppMixin as _u111_app\n"
        "        _u111_desktop = bool(callable(_u111_live.LiveConversation.start) and callable(_u111_app._on_conversation_wake) and (_u111_exe.data or {}).get('ok'))\n"
        "        u111_jarvis_act_first_ok = bool(_u111_desktop and _u111_exe.handled and _u111_exe.intent == 'open_anything' and not (_u111_exe.data or {}).get('needs_confirmation') and _u111_rw.handled and _u111_rw.intent == 'rewind_hub_undo_execute' and (_u111_rw.data or {}).get('mutated') and _u111_polkit)\n"
        "    finally:\n"
        "        if _u111_old_open is None: _u111_os.environ.pop('SIOS_OPEN', None)\n"
        "        else: _u111_os.environ['SIOS_OPEN'] = _u111_old_open\n"
        "    # Upgrade 115 (ADR 0189): PipeWire WebRTC echo-cancel drop-in + module load + conversation start with virtual source\n"
        "    _u115_conf = Path('/etc/pipewire/pipewire.conf.d/60-sios-echo-cancel.conf')\n"
        "    _u115_so = Path('/usr/lib/x86_64-linux-gnu/pipewire-0.3/libpipewire-module-echo-cancel.so')\n"
        "    _u115_conf_ok = bool(_u115_conf.is_file() and 'libpipewire-module-echo-cancel' in _u115_conf.read_text(encoding='utf-8') and 'sios-aec-source' in _u115_conf.read_text(encoding='utf-8') and _u115_so.is_file())\n"
        "    _u115_pw_loaded = False\n"
        "    try:\n"
        "        _u115_rt = _u111_os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{_u111_os.getuid()}'\n"
        "        _u115_env = dict(_u111_os.environ, XDG_RUNTIME_DIR=_u115_rt)\n"
        "        _u115_dump = subprocess.run(['pw-dump'], env=_u115_env, capture_output=True, text=True, timeout=10)\n"
        "        if _u115_dump.returncode == 0 and 'sios-aec-source' in (_u115_dump.stdout or ''):\n"
        "            _u115_pw_loaded = True\n"
        "        else:\n"
        "            _u115_rd = tempfile.mkdtemp(prefix='sios-pw-')\n"
        "            _u115_env2 = dict(_u111_os.environ, XDG_RUNTIME_DIR=_u115_rd)\n"
        "            _u115_pw = subprocess.Popen(['pipewire'], env=_u115_env2, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "            import time as _u115_time\n"
        "            for _ in range(15):\n"
        "                _u115_time.sleep(0.3)\n"
        "                _u115_d2 = subprocess.run(['pw-dump'], env=_u115_env2, capture_output=True, text=True, timeout=5)\n"
        "                if _u115_d2.returncode == 0 and 'sios-aec-source' in (_u115_d2.stdout or ''):\n"
        "                    _u115_pw_loaded = True\n"
        "                    break\n"
        "            _u115_pw.terminate()\n"
        "            try: _u115_pw.wait(timeout=3)\n"
        "            except Exception: _u115_pw.kill()\n"
        "            shutil.rmtree(_u115_rd, ignore_errors=True)\n"
        "    except Exception:\n"
        "        _u115_pw_loaded = False\n"
        "    _u115_conv_ok = False\n"
        "    try:\n"
        "        from types import SimpleNamespace as _u115_NS\n"
        "        from sios.voice.capture import AudioDevice as _u115_AD\n"
        "        from sios.voice.config import VoiceSettings as _u115_VS\n"
        "        class _u115_VSrc:\n"
        "            running = False\n"
        "            device = _u115_AD(id='sios-aec-source', name='SiOS Echo-Cancelled Microphone', backend='pipewire', is_default=True)\n"
        "            def start(self): self.running = True; return True\n"
        "            def stop(self): self.running = False\n"
        "        _u115_cfg = _u115_VS(mic_consent_asked=True, mic_consent_granted=True, conversation_mode_enabled=True, echo_cancel_enabled=True)\n"
        "        _u115_app = _u115_NS(_ram_gb=8.0, _voice_cfg=_u115_cfg, _voice_visual_state='idle', _ctrl=_u115_NS(voice_mic_available=True), _GLib=_u115_NS(idle_add=lambda fn, *a: fn(*a)), _active_synth=_u115_NS(is_speaking=False, playback_ref=None), _barge_in_stop_speaking=lambda: True, _set_overlay_transcript=lambda _t: None, _set_reply_display=lambda _t, **kw: None, _set_voice_visual_state=lambda _s: None)\n"
        "        _u115_conv = _u111_live.LiveConversation(_u115_app, _u115_cfg, source=_u115_VSrc())\n"
        "        _u115_started = _u115_conv.start(run_thread=False)\n"
        "        _u115_conv_ok = bool(_u115_started and _u115_conv.aec_status.active and _u115_conv.aec_status.backend == 'pipewire-webrtc')\n"
        "        _u115_conv.stop('user_tap')\n"
        "    except Exception:\n"
        "        _u115_conv_ok = False\n"
        "    u115_real_mic_aec_ok = bool(_u115_conf_ok and _u115_pw_loaded and _u115_conv_ok)\n"
        '    # Upgrade 116 (ADR 0190): web shell continuous conversation over the shared LiveConversation pipeline\n'
        '    u116_web_conversation_ok = False\n'
        '    try:\n'
        '        import math as _u116_math, struct as _u116_st\n'
        '        from sios.ui import web_conversation as _u116_wc\n'
        '        from sios.ui.web_shell import WEB_DIR as _u116_web\n'
        '        from sios.voice.config import load_voice_settings as _u116_load, save_voice_settings as _u116_save\n'
        '        from sios.voice.stt import STTResult as _u116_STT\n'
        '        _u116_cfg = _u116_load(); _u116_cfg.mic_consent_asked = True; _u116_cfg.mic_consent_granted = True; _u116_cfg.hold_to_talk_only = False; _u116_cfg.conversation_mode_enabled = True; _u116_save(_u116_cfg)\n'
        "        _u116_html = (_u116_web / 'index.html').read_text(encoding='utf-8')\n"
        "        _u116_js = (_u116_web / 'conversation.js').read_text(encoding='utf-8')\n"
        '        _u116_ui = bool(\'id="chat-mic-btn"\' in _u116_html and \'/web/conversation.js\' in _u116_html and \'getUserMedia\' in _u116_js and \'innerHTML\' not in _u116_js)\n'
        "        _u116_words = iter(['open downloads', 'turn the volume up', 'bye'])\n"
        '        _u116_calls = []\n'
        '        def _u116_tr(_pcm):\n'
        "            return _u116_STT(ok=True, engine='mock', model='tiny', text=next(_u116_words, ''), language='en', latency_s=0.0)\n"
        '        def _u116_chat(text, lang):\n'
        "            _u116_calls.append(text); return {'ok': True, 'reply': 'Done'}\n"
        '        _u116_started = _u116_wc.start_session(transcribe=_u116_tr, chat=_u116_chat)\n'
        "        _u116_sess = _u116_wc.get_session(str(_u116_started.get('session') or ''))\n"
        "        _u116_speech = b''.join(_u116_st.pack('<h', int(9000 * _u116_math.sin(2 * _u116_math.pi * 330 * i / 16000))) for i in range(11200))\n"
        "        _u116_utt = b'\\x00' * 4800 + _u116_speech + b'\\x00' * 28800\n"
        '        _u116_seq = 0\n'
        '        for _u116_turn in range(3):\n'
        '            for _u116_off in range(0, len(_u116_utt), 3840):\n'
        '                if _u116_sess is None or not _u116_sess.active: break\n'
        '                _u116_sess.push_audio(_u116_utt[_u116_off:_u116_off + 3840], _u116_seq); _u116_seq += 1\n'
        '            if _u116_sess is not None: _u116_sess.drain()\n'
        "        u116_web_conversation_ok = bool(_u116_ui and _u116_started.get('active') and _u116_sess is not None and not _u116_sess.active and _u116_sess.close_reason == 'user_end' and _u116_calls == ['open downloads', 'turn the volume up'])\n"
        '    except Exception:\n'
        '        u116_web_conversation_ok = False\n'
        '    # Upgrade 117 (ADR 0191): queued follow-up turns, mic-gain check after speech, AudioWorklet capture\n'
        '    u117_turn_taking_ok = False\n'
        '    try:\n'
        '        import math as _u117_math, struct as _u117_st, time as _u117_time, threading as _u117_th\n'
        '        from sios.ui import web_conversation as _u117_wc\n'
        '        from sios.ui.web_shell import WEB_DIR as _u117_web\n'
        '        from sios.voice.config import load_voice_settings as _u117_load, save_voice_settings as _u117_save\n'
        '        from sios.voice.stt import STTResult as _u117_STT\n'
        '        _u117_cfg = _u117_load(); _u117_cfg.mic_consent_asked = True; _u117_cfg.mic_consent_granted = True; _u117_cfg.hold_to_talk_only = False; _u117_cfg.conversation_mode_enabled = True; _u117_save(_u117_cfg)\n'
        "        _u117_js = (_u117_web / 'conversation.js').read_text(encoding='utf-8')\n"
        "        _u117_wl = (_u117_web / 'pcm-capture-worklet.js').read_text(encoding='utf-8')\n"
        "        _u117_ui = bool('AudioWorkletNode' in _u117_js and '/web/pcm-capture-worklet.js' in _u117_js and 'createScriptProcessor' in _u117_js and 'pttReleasedEarly' in _u117_js and 'registerProcessor' in _u117_wl and 'innerHTML' not in _u117_js)\n"
        '        _u117_gate = _u117_th.Event()\n'
        "        _u117_words = iter(['set volume to 50', 'actually make it 30%'])\n"
        '        _u117_calls = []\n'
        '        def _u117_tr(_pcm):\n'
        "            return _u117_STT(ok=True, engine='mock', model='tiny', text=next(_u117_words, ''), language='en', latency_s=0.0)\n"
        '        def _u117_chat(text, lang):\n'
        "            _u117_gate.wait(5.0); _u117_calls.append(text); return {'ok': True, 'reply': 'Done'}\n"
        '        _u117_sess = _u117_wc.WebConversationSession(transcribe=_u117_tr, chat=_u117_chat)\n'
        '        _u117_sess.start()\n'
        "        _u117_speech = b''.join(_u117_st.pack('<h', int(9000 * _u117_math.sin(2 * _u117_math.pi * 330 * i / 16000))) for i in range(11200))\n"
        "        _u117_utt = b'\\x00' * 4800 + _u117_speech + b'\\x00' * 28800\n"
        '        _u117_seq = [0]\n'
        '        def _u117_push(pcm):\n'
        '            for _o in range(0, len(pcm), 3840):\n'
        '                _u117_sess.push_audio(pcm[_o:_o + 3840], _u117_seq[0]); _u117_seq[0] += 1\n'
        '        _u117_push(_u117_utt)\n'
        '        _u117_time.sleep(0.3)\n'
        '        _u117_push(_u117_utt)\n'
        '        _u117_gate.set()\n'
        '        for _i in range(8):\n'
        '            _u117_sess.drain(); _u117_time.sleep(0.05)\n'
        "        _u117_push(b'\\x00' * 9600)\n"
        '        for _i in range(4):\n'
        '            _u117_sess.drain(); _u117_time.sleep(0.05)\n'
        "        _u117_sess.stop('user_tap')\n"
        "        u117_turn_taking_ok = bool(_u117_ui and _u117_calls == ['set volume to 50', 'actually make it 30%'])\n"
        '    except Exception:\n'
        '        u117_turn_taking_ok = False\n'
        '    # Upgrade 118 (ADR 0192): conversational corrections and short-term context\n'
        '    u118_corrections_context_ok = False\n'
        '    try:\n'
        '        import os as _o, tempfile as _t\n'
        '        from sios.core.everyday_controls import set_command_runner as _scr\n'
        '        from sios.ui.native_chat import handle_native_chat as _nc\n'
        '        from sios.ui.web_conversation import default_chat as _wv\n'
        '        from sios.ui.web_shell import BreathShellBridge as _B\n'
        '        from sios.core import conversation_context as _cc\n'
        "        _st = {'v': 70}\n"
        '        def _run(c):\n'
        "            if c[0] != 'pactl': return 1, ''\n"
        "            if c[1] == 'get-sink-volume': return 0, 'Volume: front-left: 0 / %d%%' % _st['v']\n"
        "            if c[1] == 'set-sink-volume': _st['v'] = int(c[3].strip('%')); return 0, ''\n"
        "            return 0, 'Mute: no'\n"
        "        _scr(_run); _o.environ['SIOS_LLM'] = 'mock'; _res = []\n"
        '        try:\n'
        "            for _s in ('typed', 'voice', 'web', 'webvoice'):\n"
        "                _b = _t.mkdtemp(); _o.environ['SIOS_HOME'] = _b; _cc.clear_conversation_context(); _st['v'] = 70\n"
        "                _fn = {'typed': lambda t: _nc(t, base_dir=_b), 'voice': lambda t: _nc(t, base_dir=_b, input_style='voice'), 'web': _B(base_dir=_b).handle_chat, 'webvoice': lambda t: _wv(t, 'en')}[_s]\n"
        "                _fn('set volume to 50'); _r = _fn('actually make it 30%')\n"
        "                _ok = _st['v'] == 30 and '30' in str(_r.get('reply'))\n"
        "                _fn('undo that'); _res.append(bool(_ok and _st['v'] == 50))\n"
        '        finally:\n'
        '            _scr(None)\n'
        '        u118_corrections_context_ok = len(_res) == 4 and all(_res)\n'
        '    except Exception:\n'
        '        u118_corrections_context_ok = False\n'
        '    # Upgrade 119 (ADR 0193): conversation context hardening\n'
        '    u119_context_hardening_ok = False\n'
        '    try:\n'
        '        import os as _o2, tempfile as _t2\n'
        '        from pathlib import Path as _P2\n'
        '        from sios.core.everyday_controls import set_command_runner as _scr2\n'
        '        from sios.ui.native_chat import handle_native_chat as _nc2\n'
        '        from sios.core import conversation_context as _cc2\n'
        "        _s2 = {'v': 70}\n"
        '        def _run2(c):\n'
        "            if c[0] != 'pactl': return 1, ''\n"
        "            if c[1] == 'get-sink-volume': return 0, 'Volume: front-left: 0 / %d%%' % _s2['v']\n"
        "            if c[1] == 'set-sink-volume': _s2['v'] = int(c[3].strip('%')); return 0, ''\n"
        "            return 0, 'Mute: no'\n"
        "        _scr2(_run2); _o2.environ['SIOS_LLM'] = 'mock'\n"
        '        try:\n'
        "            _b2 = _t2.mkdtemp(); _o2.environ['SIOS_HOME'] = _b2; _cc2.clear_conversation_context()\n"
        "            _nc2('set volume to 50', base_dir=_b2); _nc2('en fait mets 30%', base_dir=_b2)\n"
        "            _ok_fr = _s2['v'] == 30\n"
        "            _nc2('annule ça', base_dir=_b2); _ok_fr2 = _s2['v'] == 50\n"
        "            _nc2('set volume to 50', base_dir=_b2); _nc2('вообще-то сделай 30%', base_dir=_b2)\n"
        "            _ok_ru = _s2['v'] == 30\n"
        "            _nc2('отмени это', base_dir=_b2); _ok_ru2 = _s2['v'] == 50\n"
        '            _src2 = _P2(_cc2.__file__).read_text()\n'
        "            _ok_sec = 'xdg-open' not in _src2 and 'subprocess' not in _src2\n"
        "            _st2 = _P2(_b2) / 'dialogue_recent.json'\n"
        '            _mode_ok = _st2.exists() and (_st2.stat().st_mode & 0o777) == 0o600\n'
        '        finally:\n'
        '            _scr2(None)\n'
        '        u119_context_hardening_ok = bool(_ok_fr and _ok_fr2 and _ok_ru and _ok_ru2 and _ok_sec and _mode_ok)\n'
        '    except Exception:\n'
        '        u119_context_hardening_ok = False\n'
        '    # Upgrade 121 (ADR 0194): send files to people\n'
        '    u121_send_to_people_ok = False\n'
        '    try:\n'
        '        import os as _o3, tempfile as _t3\n'
        '        from pathlib import Path as _P3\n'
        '        from sios.ui.native_chat import handle_native_chat as _nc3\n'
        '        from sios.ui.web_shell import BreathShellBridge as _B3\n'
        '        from sios.core import conversation_context as _cc3\n'
        '        from sios.core import send_to_people as _sp3\n'
        '        _o3.environ["SIOS_LLM"] = "mock"\n'
        '        _calls3 = []\n'
        '        def _mail3(argv):\n'
        "            _calls3.append(list(argv)); return 0, ''\n"
        '        _mail3.mail_available = lambda: True\n'
        '        _sp3.set_mail_launcher(_mail3)\n'
        '        try:\n'
        '            _h3 = _t3.mkdtemp(); _o3.environ["HOME"] = _h3; _P3(_h3, "Downloads").mkdir()\n'
        '            _P3(_h3, "Downloads", "gamma_report.pdf").write_text("gamma")\n'
        '            _b3 = _t3.mkdtemp(); _o3.environ["SIOS_HOME"] = _b3; _cc3.clear_conversation_context()\n'
        '            _nc3("add Alex as a contact, email alex@example.com", base_dir=_b3)\n'
        '            _cf3 = _P3(_b3) / "contacts.json"\n'
        '            _ok_c = _cf3.exists() and (_cf3.stat().st_mode & 0o777) == 0o600\n'
        '            _nc3("find gamma", base_dir=_b3); _q3 = _nc3("send that to Alex", base_dir=_b3)\n'
        '            _ok_q = "by email" in str(_q3.get("reply")) and not _calls3\n'
        '            _r3 = _nc3("yes", base_dir=_b3)\n'
        '            _ok_m = len(_calls3) == 1 and "alex@example.com" in _calls3[0] and "--attach" in _calls3[0]\n'
        '            _bb3 = _B3(base_dir=_b3); _bb3.handle_chat("find gamma"); _qw3 = _bb3.handle_chat("envoie ça à Alex")\n'
        '            _ok_w = "by email" in str(_qw3.get("reply"))\n'
        '            _bb3.handle_chat("non")\n'
        '            _ok_n = len(_calls3) == 1\n'
        '        finally:\n'
        '            _sp3.set_mail_launcher(None)\n'
        '        u121_send_to_people_ok = bool(_ok_c and _ok_q and _ok_m and _ok_w and _ok_n)\n'
        '    except Exception:\n'
        '        u121_send_to_people_ok = False\n'
    )


def _u122_nearby_transfer_probe_snippet() -> str:
    return (
        '    # Upgrade 122 (ADR 0195): encrypted nearby transfer + short-code pairing + systemd user unit\n'
        '    u122_nearby_transfer_ok = False\n'
        '    try:\n'
        '        import http.client as _hc4, socket as _sk4, tempfile as _t4\n'
        '        from pathlib import Path as _P4\n'
        '        from sios.core import nearby_transfer as _nt4\n'
        '        from sios.core import send_to_people as _sp4\n'
        '        _td4 = _t4.TemporaryDirectory()\n'
        '        _r4 = _P4(_td4.name)\n'
        '        _ha4, _ba4, _hb4, _bb4 = _r4/"ha", _r4/"ba", _r4/"hb", _r4/"bb"\n'
        '        for _d4 in (_ha4/"Downloads", _hb4/"Downloads", _ba4, _bb4): _d4.mkdir(parents=True, exist_ok=True)\n'
        '        (_ha4/"Downloads"/"alpha.txt").write_bytes(b"u122-vm-tls")\n'
        '        with _sk4.socket() as _s4: _s4.bind(("127.0.0.1", 0)); _p4 = int(_s4.getsockname()[1])\n'
        '        _nt4.set_inbox_config(_bb4, enabled=True, port=_p4)\n'
        '        _srv4 = _nt4.NearbyTLSServer(_bb4, _hb4, host="127.0.0.1", port=_p4)\n'
        '        _srv4.start()\n'
        '        try:\n'
        '            _plain_rej = False\n'
        '            try:\n'
        '                _c4 = _hc4.HTTPConnection("127.0.0.1", _p4, timeout=2); _c4.request("POST", "/sios-inbox", body=b"x"); _c4.getresponse()\n'
        '            except Exception:\n'
        '                _plain_rej = True\n'
        '            _se4 = _nt4.start_pairing("Sam", base_dir=_bb4, host="127.0.0.1", port=_p4)\n'
        '            _rq4 = _nt4.request_pairing("Alex", "127.0.0.1", _p4, _se4["code"], base_dir=_ba4)\n'
        '            _cf4 = _nt4.confirm_pairing(_se4["session_id"], _se4["code"], base_dir=_bb4)\n'
        '            _cp4 = _nt4.complete_pairing(_rq4["session_id"], _se4["code"], base_dir=_ba4)\n'
        '            _dv4 = (_sp4.find_contact("Alex", _ba4) or {}).get("device") or {}\n'
        '            _ok_tx4, _ = _nt4.send_file_encrypted(_dv4, str(_ha4/"Downloads"/"alpha.txt"), base_dir=_ba4)\n'
        '            _got4 = _hb4/"Downloads"/"SiOS Received"/"alpha.txt"\n'
        '            _unit4 = _P4("/usr/lib/systemd/user/sios-nearby.service").is_file()\n'
        '            u122_nearby_transfer_ok = bool(_plain_rej and _rq4.get("ok") and _cf4.get("ok") and _cp4.get("ok") and _ok_tx4 and _got4.is_file() and _got4.read_bytes() == b"u122-vm-tls" and _unit4)\n'
        '        finally:\n'
        '            _srv4.stop(); _td4.cleanup()\n'
        '    except Exception:\n'
        '        u122_nearby_transfer_ok = False\n'
    )


def _u123_open_anything_probe_snippet() -> str:
    return (
        '    # Upgrade 123 (ADR 0196): Open Anything reliability (archive peek, spaced names, downloaded installer phrase)\n'
        '    u123_open_anything_ok = False\n'
        '    try:\n'
        '        import os as _o5, tempfile as _t5, zipfile as _z5\n'
        '        from pathlib import Path as _P5\n'
        '        from sios.ui.native_chat import handle_native_chat as _chat5\n'
        '        _o5.environ["SIOS_OPEN"] = "simulate"\n'
        '        _h5 = _P5(_t5.mkdtemp(prefix="u123-home-")); _dl5 = _h5 / "Downloads"; _dl5.mkdir()\n'
        '        _o5.environ["HOME"] = str(_h5); _o5.environ["SIOS_HOME"] = _t5.mkdtemp(prefix="u123-sios-")\n'
        '        _o5.chdir(_dl5)\n'
        '        _pe5 = b"MZ" + b"\\x00" * 0x3A + (0x40).to_bytes(4, "little") + b"PE\\x00\\x00" + b"\\x64\\x86" + b"\\x00" * 300 + b"NullsoftInst"\n'
        '        (_dl5 / "My Setup (2).exe").write_bytes(_pe5)\n'
        '        with _z5.ZipFile(_dl5 / "bundle.zip", "w") as _zz5: _zz5.writestr("setup.exe", _pe5)\n'
        '        _r_zip5 = str(_chat5("open bundle.zip").get("reply") or "")\n'
        '        _r_yes5 = str(_chat5("yes").get("reply") or "")\n'
        '        _r_sp5 = str(_chat5(\'open "My Setup (2).exe"\').get("reply") or "")\n'
        '        (_dl5 / "bundle.zip").unlink(); import shutil as _sh5; _sh5.rmtree(_dl5 / "bundle", ignore_errors=True)\n'
        '        (_dl5 / "My Setup (2).exe").unlink(); (_dl5 / "setup.exe").write_bytes(_pe5)\n'
        '        _r_dl5 = str(_chat5("open the installer I just downloaded", input_style="voice").get("reply") or "")\n'
        '        u123_open_anything_ok = bool("contains setup.exe" in _r_zip5 and "Wine" in _r_yes5 and "Wine" in _r_sp5 and "My Setup (2).exe" in _r_sp5 and "setup.exe" in _r_dl5 and "Wine" in _r_dl5)\n'
        '    except Exception:\n'
        '        u123_open_anything_ok = False\n'
    )


def _u128_weak_pc_probe_snippet() -> str:
    return (
        '    # Upgrade 128 (ADR 0200): weak-PC pass - idle nearby service exits, lazy core exports, summon watch\n'
        '    u128_weak_pc_ok = False\n'
        '    u128_nearby_idle_exit = False\n'
        '    u128_nearby_unit_state = ""\n'
        '    try:\n'
        '        import os as _o8, subprocess as _sp8, sys as _sy8, tempfile as _t8, time as _tm8\n'
        '        from pathlib import Path as _P8\n'
        '        _b8 = _t8.mkdtemp(prefix="u128-home-")\n'
        '        _env8 = dict(_o8.environ, SIOS_HOME=_b8, PYTHONPATH="/opt/sios/src")\n'
        '        _t08 = _tm8.monotonic()\n'
        '        _pr8 = _sp8.run([_sy8.executable, "-m", "sios.core.nearby_service", "--host", "127.0.0.1", "--link-port", "0", "--inbox-port", "0"], env=_env8, capture_output=True, text=True, timeout=30)\n'
        '        u128_nearby_idle_exit = bool(_pr8.returncode == 0 and _tm8.monotonic() - _t08 < 15 and not (_P8(_b8) / "nearby_service.json").exists())\n'
        '        _lz8 = _sp8.run([_sy8.executable, "-c", "import sys, sios.core.nearby_service; print(\'sios.core.preview\' in sys.modules)"], env=_env8, capture_output=True, text=True, timeout=30)\n'
        '        _lazy8 = _lz8.stdout.strip() == "False"\n'
        '        import sios.core as _core8\n'
        '        _exp8 = hasattr(_core8, "ActionPreview")\n'
        '        _src8 = _P8("/opt/sios/src/sios/ui/app.py").read_text(encoding="utf-8")\n'
        '        _watch8 = "_watch_summon_signal" in _src8\n'
        '        _envu8 = dict(_o8.environ)\n'
        '        _envu8.setdefault("XDG_RUNTIME_DIR", "/run/user/%d" % _o8.getuid())\n'
        '        _st8 = _sp8.run(["systemctl", "--user", "show", "-p", "ActiveState,SubState,Result,NRestarts", "sios-nearby.service"], env=_envu8, capture_output=True, text=True, timeout=20)\n'
        '        u128_nearby_unit_state = " ".join((_st8.stdout or _st8.stderr).split())[:160]\n'
        '        _unit8 = _P8("/usr/lib/systemd/user/sios-nearby.service").read_text(encoding="utf-8")\n'
        '        _unitstate8 = dict(x.split("=", 1) for x in u128_nearby_unit_state.split() if "=" in x)\n'
        '        _unitok8 = bool("Environment=PYTHONPATH=/opt/sios/src" in _unit8.splitlines() and _unitstate8.get("Result") == "success" and _unitstate8.get("NRestarts") == "0" and _unitstate8.get("SubState") != "auto-restart")\n'
        '        u128_weak_pc_ok = bool(u128_nearby_idle_exit and _lazy8 and _exp8 and _watch8 and _unitok8)\n'
        '    except Exception:\n'
        '        u128_weak_pc_ok = False\n'
    )


def _run_installed_feature_checks(sc: SerialClient) -> dict[str, Any]:
    """Verify protected core manifest, core CLI features, and Audit 5 security/NLU checks on the installed OS."""
    import base64

    probe_src = (
        "import http.client, json, shutil, subprocess, tempfile\n"
        "from pathlib import Path\n"
        "from sios.ui.perf_recovery_api import verify_protected_core\n"
        "from sios.core.rewind_hub import VALID_REWIND_SOURCES, list_rewind_timeline\n"
        "from sios.security.guard import is_secret_path, validate_safe_url\n"
        "from sios.core.human_orchestrator import match_clause\n"
        "from sios.ui.web_shell import BreathShellServer\n"
        "from sios.core import human_errors\n"
        "core = verify_protected_core()\n"
        "rw = list_rewind_timeline()\n"
        "def run_j(args):\n"
        "    p = subprocess.run(['sios', *args], capture_output=True, text=True, timeout=30)\n"
        "    data = json.loads(p.stdout) if p.returncode == 0 and p.stdout.strip() else None\n"
        "    return {'rc': p.returncode, 'data': data, 'err': p.stderr[:200]}\n"
        "ch = run_j(['chain', '--capabilities', '--json'])\n"
        "ar = run_j(['apps-ready', '--json'])\n"
        "ap = run_j(['app-plan', 'VLC', '--json'])\n"
        "ck = run_j(['checkup', '--json'])\n"
        "un = run_j(['undo', '--json'])\n"
        "pf = run_j(['preflight', '--json'])\n"
        "md = run_j(['mode', 'status', '--json'])\n"
        "oa = run_j(['open-any', 'vlc-setup.exe', '--json'])\n"
        "he = human_errors.translate_error(FileNotFoundError('essay.txt'))\n"
        "rs = run_j(['resume', '--json'])\n"
        "cu = run_j(['catchup', 'status', '--json'])\n"
        "pr = run_j(['privacy-receipt', '--verify', '--json'])\n"
        "wt = run_j(['want', 'play Cyberpunk', '--json'])\n"
        "mf = run_j(['model-fit', 'status', '--json'])\n"
        "mb = run_j(['model-fit', 'bundle', '--json'])\n"
        "mg = run_j(['migrate', 'status', '--json'])\n"
        "sn = run_j(['sentinel', 'status', '--json'])\n"
        "from sios.ui.native_chat import handle_native_chat\n"
        "from sios.core.continuity_engine import record_activity_safe\n"
        "with tempfile.TemporaryDirectory(prefix='sios-vm-nc-') as ncd:\n"
        "    nc_home = Path(ncd)\n"
        "    sample_f = nc_home / 'ProjectAlpha.txt'\n"
        "    sample_f.write_text('hello', encoding='utf-8')\n"
        "    record_activity_safe('file', str(sample_f), intent='open_file', sios_home=nc_home)\n"
        "    nc_res1 = handle_native_chat('pick up where I left off', base_dir=nc_home)\n"
        "    nc_res_no = handle_native_chat('not now', base_dir=nc_home)\n"
        "    nc_app1 = handle_native_chat('I want to edit a PDF', base_dir=nc_home)\n"
        "    nc_app_no = handle_native_chat('cancel', base_dir=nc_home)\n"
        "    nc_man = handle_native_chat('I wanna use the pc manually', base_dir=nc_home)\n"
        "    nc_talk = handle_native_chat('back to breath', base_dir=nc_home)\n"
        "    import zipfile\n"
        "    from sios.opener.resolve import open_anything\n"
        "    bad_zip = nc_home / 'slip.zip'\n"
        "    with zipfile.ZipFile(bad_zip, 'w') as zf:\n"
        "        zf.writestr('../escape.txt', 'nope')\n"
        "    u82_zip = open_anything(str(bad_zip))\n"
        "    u82_sec = open_anything(str(Path.home() / '.ssh' / 'id_rsa'))\n"
        "    u82_url_ok, _ = validate_safe_url('javascript:alert(1)')\n"
        "    from sios.llm import hardware_llm_profile\n"
        "    u83_rem = handle_native_chat('remember that I prefer dark mode', base_dir=nc_home)\n"
        "    u83_fgt = handle_native_chat('forget dark mode', base_dir=nc_home)\n"
        "    u83_prof = hardware_llm_profile()\n"
        "    from sios.helper.detector import StruggleDetector, StruggleEvent, SuppressionContext\n"
        "    from sios.helper.flow import HelpFlowSession, HelpFlowState\n"
        "    u84_det = StruggleDetector(log_path=nc_home / 'helper.jsonl')\n"
        "    u84_sec_dec = u84_det.observe(StruggleEvent('app_launch_failed', str(Path.home() / '.ssh' / 'id_rsa')))\n"
        "    u84_qh_dec = u84_det.observe(StruggleEvent('app_launch_failed', 'Setup.exe'), context=SuppressionContext(quiet_hours=True))\n"
        "    u84_ok_dec = u84_det.observe(StruggleEvent('app_launch_failed', 'Setup.exe', 'failed'))\n"
        "    u84_flow = HelpFlowSession(u84_det, log_path=nc_home / 'helper.jsonl')\n"
        "    u84_t1 = u84_flow.start_offer(u84_ok_dec.offer) if u84_ok_dec.offer else None\n"
        "    u84_t2 = u84_flow.accept_offer() if u84_t1 else None\n"
        "    u84_flow.decline_offer(snooze_s=1800.0)\n"
        "    u84_cd_dec = u84_det.observe(StruggleEvent('app_launch_failed', 'Other.exe', 'failed'))\n"
        "    from sios.first_boot import FirstBootFlow, voice_preview_text\n"
        "    from sios.voice import load_voice_settings\n"
        "    u85_vcfg = load_voice_settings()\n"
        "    u85_pm = voice_preview_text('male')\n"
        "    u85_pf = voice_preview_text('female')\n"
        "    u85_fb = FirstBootFlow()\n"
        "    from sios.ants import settings as u86_ants_cfg\n"
        "    from sios.power.config import load_power_settings as u86_load_power\n"
        "    from sios.core.chat_router import route_chat_message\n"
        "    u86_ants_lvl = u86_ants_cfg.get_level()\n"
        "    u86_ants_proof = route_chat_message('what did Ants send?', base_dir=nc_home)\n"
        "    u86_si_stat = route_chat_message('show self-improvement status', base_dir=nc_home)\n"
        "    u86_bp = u86_load_power()\n"
        "    u87_off = route_chat_message('what did I miss while offline?', base_dir=nc_home)\n"
        "    u87_rec = route_chat_message('show my weekly privacy receipt', base_dir=nc_home)\n"
        "    u87_exp = route_chat_message('export my weekly privacy receipt', base_dir=nc_home)\n"
        "    u87_exp_path = Path(str((u87_exp.data or {}).get('exported_path', '')))\n"
        "    u87_exp_ok = u87_exp_path.is_file() and '# SiOS Weekly Privacy Receipt' in u87_exp_path.read_text(encoding='utf-8')\n"
        "    from sios.ui.app import _BreathAppMixin\n"
        "    class _W: pass\n"
        "    u88_m = _BreathAppMixin()\n"
        "    _w1024 = _W(); _w1024.get_height = lambda: 768; u88_m.win = _w1024\n"
        "    u88_h768 = u88_m._compute_settings_max_height()\n"
        "    _w600 = _W(); _w600.get_height = lambda: 600; u88_m.win = _w600\n"
        "    u88_h600 = u88_m._compute_settings_max_height()\n"
        "    u90_rc_paths = [Path('/home/sios/.config/labwc/rc.xml'), Path('/etc/xdg/labwc/rc.xml'), Path('/etc/skel/.config/labwc/rc.xml')]\n"
        "    u90_rc_txt = next((p.read_text(encoding='utf-8', errors='replace') for p in u90_rc_paths if p.is_file()), '')\n"
        "    u90_labwc_bind_ok = ('W-space' in u90_rc_txt) and ('--summon' in u90_rc_txt)\n"
        + _u92_u93_voice_overlay_probe_snippet()
        + _u94_u96_dialogue_planner_probe_snippet()
        + _u97_field_kit_probe_snippet()
        + _u100_hybrid_modes_and_opener_probe_snippet()
        + _u104_first_run_probe_snippet()
        +
        "    u90_chain = route_chat_message('make a folder ProjectAlpha in Documents and remind me at 6pm', base_dir=nc_home, home_dir=nc_home)\n"
        "    u90_chain_ok = (u90_chain.intent == 'task_chain_plan') and (not bool((u90_chain.data or {}).get('mutated'))) and (len(((u90_chain.data or {}).get('plan') or {}).get('steps', [])) == 2) and (not (nc_home / 'Documents' / 'ProjectAlpha').exists())\n"
        "    from sios.ui.app import compute_manual_bar_layout\n"
        "    u91_b1024 = compute_manual_bar_layout(1024)\n"
        "    u91_b800 = compute_manual_bar_layout(800)\n"
        "    u91_bar_ok = (u91_b1024.get('tier') == 'compact') and bool(u91_b1024.get('show_more')) and (set(u91_b1024.get('always_visible', ())) == {'ask_orb', 'mode_switcher', 'back_to_chat'}) and (u91_b800.get('tier') == 'narrow') and bool(u91_b800.get('show_more'))\n"
        + _u111_jarvis_probe_snippet()
        + _u122_nearby_transfer_probe_snippet()
        + _u123_open_anything_probe_snippet()
        + _u128_weak_pc_probe_snippet() +
        "ssrf_ok, ssrf_why = validate_safe_url('http://localtest.me/')\n"
        "sec_blocked, sec_why = is_secret_path(Path.home() / 'Documents' / 'passwords.txt')\n"
        "nlu_slow = match_clause('why is my laptop so slow lately')\n"
        "nlu_essay = match_clause('I deleted my essay by accident, get it back')\n"
        "with tempfile.TemporaryDirectory(prefix='sios-vm-web-') as td:\n"
        "    srv = BreathShellServer(host='127.0.0.1', port=0, base_dir=Path(td))\n"
        "    wh, wp = srv.start()\n"
        "    try:\n"
        "        conn = http.client.HTTPConnection(wh, wp, timeout=15)\n"
        "        conn.request('GET', '/', headers={'Host': f'{wh}:{wp}'})\n"
        "        resp = conn.getresponse()\n"
        "        body = resp.read().decode('utf-8', errors='replace')\n"
        "        hdrs = {k.lower(): v for k, v in resp.getheaders()}\n"
        "        web_status = resp.status\n"
        "        web_no_tok = (srv.session_token not in body) and ('sios-token' not in body)\n"
        "        web_no_cookie = 'sios_session=' not in hdrs.get('set-cookie', '')\n"
        "        conn.close()\n"
        "    finally:\n"
        "        srv.stop()\n"
        "res = {\n"
        "    'core_healthy': bool(core.get('healthy')),\n"
        "    'core_files_checked': int(core.get('files_checked', 0)),\n"
        "    'core_mismatches': len(core.get('mismatches', [])),\n"
        "    'core_missing': len(core.get('missing_files', [])),\n"
        "    'rewind_sources': len(VALID_REWIND_SOURCES),\n"
        "    'rewind_ok': bool(rw.get('ok')),\n"
        "    'chain_ok': bool((ch['data'] or {}).get('ok')),\n"
        "    'chain_capabilities': len((ch['data'] or {}).get('capabilities', [])),\n"
        "    'apps_ready_ok': bool((ar['data'] or {}).get('ok')),\n"
        "    'apps_ready_count': int((ar['data'] or {}).get('ready_count', 0)),\n"
        "    'app_plan_vlc_ok': bool((ap['data'] or {}).get('ok')) and (ap['data'] or {}).get('display_name') == 'VLC Media Player',\n"
        "    'app_plan_vlc_status': (ap['data'] or {}).get('status', ''),\n"
        "    'checkup_ok': bool((ck['data'] or {}).get('ok')) and bool((ck['data'] or {}).get('read_only')),\n"
        "    'checkup_pillars': len((ck['data'] or {}).get('pillars', [])),\n"
        "    'ssrf_localtest_blocked': (not bool(ssrf_ok)),\n"
        "    'ssrf_localtest_reason': str(ssrf_why),\n"
        "    'secret_passwords_blocked': bool(sec_blocked),\n"
        "    'secret_passwords_reason': str(sec_why),\n"
        "    'nlu_slow_laptop_cap': str(nlu_slow),\n"
        "    'nlu_slow_laptop_ok': nlu_slow in {'live_explainer', 'system_health', 'os_checkup'},\n"
        "    'nlu_deleted_essay_cap': str(nlu_essay),\n"
        "    'nlu_deleted_essay_ok': nlu_essay in {'file_recovery', 'file_recovery_preview'},\n"
        "    'web_get_status': web_status,\n"
        "    'web_get_no_token_leak': bool(web_no_tok),\n"
        "    'web_get_no_session_cookie': bool(web_no_cookie),\n"
        "    'undo_ok': un['rc'] == 0 and isinstance(un['data'], dict) and bool(un['data'].get('ok')),\n"
        "    'preflight_verdict': str((pf['data'] or {}).get('verdict', '')),\n"
        "    'preflight_pillars': len((pf['data'] or {}).get('checks', [])),\n"
        "    'preflight_ok': pf['rc'] == 0 and (pf['data'] or {}).get('verdict') in {'ready', 'ready_with_notes'} and len((pf['data'] or {}).get('checks', [])) == 7,\n"
        "    'mode_current': str((md['data'] or {}).get('mode', '')),\n"
        "    'mode_status_ok': md['rc'] == 0 and bool((md['data'] or {}).get('ok')) and (md['data'] or {}).get('mode') in {'talk', 'hybrid', 'manual'},\n"
        "    'open_any_tier': str((oa['data'] or {}).get('recommended_tier', '')),\n"
        "    'open_any_vlc_native_ok': oa['rc'] == 0 and bool((oa['data'] or {}).get('ok')) and (oa['data'] or {}).get('recommended_tier') == 'native' and bool(((oa['data'] or {}).get('native_route') or {}).get('available')),\n"
        "    'human_error_code': str((he or {}).get('code', '')),\n"
        "    'human_error_message': str((he or {}).get('human_message', '')),\n"
        "    'human_error_ok': isinstance(he, dict) and he.get('code') == 'file_not_found' and bool(he.get('human_message')) and ('Traceback' not in str(he)) and ('FileNotFoundError' not in str(he.get('human_message', ''))),\n"
        "    'continuity_ok': rs['rc'] == 0 and isinstance(rs['data'], dict) and bool(rs['data'].get('ok')) and isinstance(rs['data'].get('continuity'), dict) and bool(rs['data']['continuity'].get('ok')),\n"
        "    'catchup_preview_only': bool((cu['data'] or {}).get('preview_only')),\n"
        "    'catchup_ok': cu['rc'] == 0 and isinstance(cu['data'], dict) and bool(cu['data'].get('ok')) and bool(cu['data'].get('preview_only')) and bool(((cu['data'].get('catchup_plan') or {}).get('preview_only'))),\n"
        "    'privacy_receipt_digest_len': len(str(((pr['data'] or {}).get('receipt') or {}).get('digest_sha256', ''))),\n"
        "    'privacy_receipt_valid': bool(((pr['data'] or {}).get('verification') or {}).get('valid')),\n"
        "    'privacy_receipt_ok': pr['rc'] == 0 and isinstance(pr['data'], dict) and bool(pr['data'].get('ok')) and len(str((pr['data'].get('receipt') or {}).get('digest_sha256', ''))) == 64 and bool((pr['data'].get('verification') or {}).get('valid')),\n"
        "    'app_goal_tier': str((wt['data'] or {}).get('hardware_tier', '')),\n"
        "    'app_goal_fit': str((wt['data'] or {}).get('hardware_fit', '')),\n"
        "    'app_goal_on_demand': bool((wt['data'] or {}).get('game_store_on_demand')),\n"
        "    'app_goal_ok': wt['rc'] == 0 and isinstance(wt['data'], dict) and bool(wt['data'].get('ok')) and wt['data'].get('hardware_fit') == 'heavy_for_this_pc' and bool(wt['data'].get('game_store_on_demand')) and ('Steam' in str(wt['data'].get('steps', ''))) and ('Proton' in str(wt['data'].get('steps', ''))),\n"
        "    'model_fit_tier': str(((mf['data'] or {}).get('recommendation') or {}).get('tier', '')),\n"
        "    'model_fit_recommended': str(((mf['data'] or {}).get('recommendation') or {}).get('recommended_model', '')),\n"
        "    'model_fit_glitch_free': bool(((mf['data'] or {}).get('recommendation') or {}).get('glitch_free_guarantee')),\n"
        "    'model_fit_ok': mf['rc'] == 0 and isinstance(mf['data'], dict) and bool(mf['data'].get('ok')) and bool(((mf['data'].get('recommendation') or {}).get('glitch_free_guarantee'))),\n"
        "    'model_bundle_digest_len': len(str((mb['data'] or {}).get('digest_sha256', ''))),\n"
        "    'model_bundle_secrets_excluded': bool((mb['data'] or {}).get('secrets_excluded')),\n"
        "    'model_bundle_ok': mb['rc'] == 0 and isinstance(mb['data'], dict) and bool(mb['data'].get('ok')) and len(str(mb['data'].get('digest_sha256', ''))) == 64 and bool(mb['data'].get('secrets_excluded')),\n"
        "    'migrate_optional': bool((mg['data'] or {}).get('optional')),\n"
        "    'migrate_source_readonly': bool((mg['data'] or {}).get('source_readonly')),\n"
        "    'migrate_status_ok': mg['rc'] == 0 and isinstance(mg['data'], dict) and bool(mg['data'].get('ok')) and bool(mg['data'].get('optional')) and bool(mg['data'].get('skippable')) and bool(mg['data'].get('source_readonly')),\n"
        "    'sentinel_verdict': str((sn['data'] or {}).get('verdict', '')),\n"
        "    'sentinel_ok': sn['rc'] == 0 and isinstance(sn['data'], dict) and bool(sn['data'].get('ok')) and bool(sn['data'].get('can_talk_to_user')) and bool(sn['data'].get('safe_to_reboot')),\n"
        "    'native_chat_resume_ok': bool(nc_res1.get('ok')) and nc_res1.get('intent') == 'continuity_resume' and ('cnt-' not in str(nc_res1.get('reply', ''))) and nc_res_no.get('intent') == 'pending_confirm_cancelled',\n"
        "    'native_chat_app_goal_ok': bool(nc_app1.get('ok')) and nc_app1.get('intent') == 'app_goal_concierge' and ('ag-' not in str(nc_app1.get('reply', ''))) and nc_app_no.get('intent') == 'pending_confirm_cancelled',\n"
        "    'native_chat_mode_ok': nc_man.get('action') == 'switch_manual' and nc_talk.get('action') == 'switch_breath',\n"
        "    'everyday_tools': {t: bool(shutil.which(t)) for t in ('wpctl', 'brightnessctl', 'grim', 'swaylock', 'nmcli')},\n"
        "    'everyday_tools_ok': all(bool(shutil.which(t)) for t in ('wpctl', 'brightnessctl', 'grim', 'swaylock', 'nmcli')),\n"
        "    'u82_opener_safety_ok': (not bool(u82_zip.ok)) and (not bool(u82_sec.ok)) and (not bool(u82_url_ok)),\n"
        "    'u83_memory_and_llm_ok': bool(u83_rem.get('ok')) and bool(u83_fgt.get('ok')) and bool(getattr(u83_prof, 'tier_label', '')) and int(getattr(u83_prof, 'num_ctx', 0)) > 0,\n"
        "    'u84_helper_flow_ok': (not u84_sec_dec.should_offer) and (u84_sec_dec.reason == 'suppressed:secret_path') and (not u84_qh_dec.should_offer) and (u84_qh_dec.reason == 'suppressed:quiet_hours') and bool(u84_ok_dec.should_offer) and (u84_t1 is not None and u84_t1.state == HelpFlowState.OFFERED) and (u84_t2 is not None and u84_t2.state == HelpFlowState.CONFIRMING) and (not u84_cd_dec.should_offer),\n"
        "    'u85_welcome_voice_ok': bool(u85_pm) and bool(u85_pf) and (u85_vcfg.gender in {'male', 'female'}) and (getattr(u85_fb, 'ants_level', 'off') == 'off'),\n"
        "    'u86_si_ants_borrow_ok': (u86_ants_lvl == 'off') and bool(u86_ants_proof.handled) and bool(u86_si_stat.handled) and (not bool(u86_bp.borrow_enabled)),\n"
        "    'u87_signature_features_ok': bool(u87_off.handled) and bool(u87_rec.handled) and bool(u87_exp.handled) and bool(u87_exp_ok),\n"
        "    'u88_settings_scroll_ok': (220 <= u88_h768 <= 480) and (220 <= u88_h600 <= 390) and (u88_h600 < u88_h768),\n"
        "    'u90_labwc_bind_ok': bool(u90_labwc_bind_ok),\n"
        "    'u90_chain_non_mutating_ok': bool(u90_chain_ok),\n"
        "    'u91_manual_bar_layout_ok': bool(u91_bar_ok),\n"
        "    'u90_u91_overlay_core_ok': bool(u90_labwc_bind_ok and u90_chain_ok and u91_bar_ok),\n"
        "    'u92_labwc_raise_ok': bool(u92_labwc_raise_ok),\n"
        "    'u92_voice_overlay_core_ok': bool(u92_labwc_raise_ok and u92_wake_off_ok and u92_prompt_ok and u92_nomic_ok and u92_ptt_ok),\n"
        "    'u93_live_wake_ok': bool(u93_live_wake_ok),\n"
        "    'u93_rc_floating_ok': bool(u93_rc_floating_ok),\n"
        "    'u94_u96_dialogue_planner_ok': bool(u94_u96_dialogue_planner_ok),\n"
        "    'u97_field_kit_ok': bool(u97_field_kit_ok),\n"
        "    'u100_hybrid_clarify_ok': bool(u100_hybrid_clarify_ok),\n"
        "    'u100_modes_ok': bool(u100_modes_ok),\n"
        "    'u100_open_anything_ok': bool(u100_open_anything_ok),\n"
        "    'u104_first_run_ok': bool(u104_first_run_ok),\n"
        "    'u111_jarvis_act_first_ok': bool(u111_jarvis_act_first_ok),\n"
        "    'u115_real_mic_aec_ok': bool(u115_real_mic_aec_ok),\n"
        "    'u116_web_conversation_ok': bool(u116_web_conversation_ok),\n"
        "    'u117_turn_taking_ok': bool(u117_turn_taking_ok),\n"
        "    'u118_corrections_context_ok': bool(u118_corrections_context_ok),\n"
        "    'u119_context_hardening_ok': bool(u119_context_hardening_ok),\n"
        "    'u121_send_to_people_ok': bool(u121_send_to_people_ok),\n"
        "    'u122_nearby_transfer_ok': bool(u122_nearby_transfer_ok),\n"
        "    'u123_open_anything_ok': bool(u123_open_anything_ok),\n"
        "    'u128_weak_pc_ok': bool(u128_weak_pc_ok),\n"
        "    'u128_nearby_idle_exit': bool(u128_nearby_idle_exit),\n"
        "    'u128_nearby_unit_state': str(u128_nearby_unit_state),\n"
        "}\n"
        "print('__FEAT_JSON_' + 'START__' + json.dumps(res) + '__FEAT_JSON_' + 'END__')\n"
    )
    b64 = base64.b64encode(probe_src.encode("utf-8")).decode("ascii")
    cmd = (
        f"echo '{b64}' | base64 -d > /tmp/_sios_probe.py && "
        'PYTHONPATH=/opt/sios/src python3 /tmp/_sios_probe.py; rm -f /tmp/_sios_probe.py; echo "__FEAT""_DONE__"\n'
    )
    sc.send(cmd)
    out = sc.read_until(["__FEAT_DONE__"], timeout=240)
    start_tag = "__FEAT_JSON_START__"
    end_tag = "__FEAT_JSON_END__"
    if start_tag in out and end_tag in out:
        payload = out.rsplit(start_tag, 1)[1].split(end_tag, 1)[0].strip()
        return json.loads(payload)
    return {"error": "feature_probe_failed", "tail": out[-600:]}


def _capture_desktop_screenshot(mon: Path, workdir: Path, screenshot: Path) -> tuple[str, int]:
    """Poll QEMU screendump until Breath GTK4 desktop renders (PNG > 8000 bytes)."""
    ppm = workdir / "installed_desktop.ppm"
    screenshot.parent.mkdir(parents=True, exist_ok=True)
    has_convert = bool(shutil.which("convert")) and screenshot.suffix.lower() == ".png"
    last_size = 0
    for attempt in range(1, 13):
        mon_cmd(str(mon), f"screendump {ppm}", wait=1.2)
        if has_convert:
            subprocess.run(["convert", str(ppm), str(screenshot)], check=True)
            last_size = screenshot.stat().st_size
            print(f"Screenshot poll #{attempt}: {last_size} bytes", flush=True)
            if last_size > 8000:
                time.sleep(3)
                mon_cmd(str(mon), f"screendump {ppm}", wait=1.2)
                subprocess.run(["convert", str(ppm), str(screenshot)], check=True)
                last_size = screenshot.stat().st_size
                return str(screenshot), last_size
        elif ppm.is_file():
            shutil.copy2(ppm, screenshot)
            last_size = screenshot.stat().st_size
            return str(screenshot), last_size
        time.sleep(5)
    return str(screenshot), last_size


def run_live_install_phase(
    *,
    iso: Path,
    disk: Path,
    workdir: Path,
    disk_size: str,
    password: str,
    memory_mb: int,
    cpus: int,
    boot_timeout: int,
    install_timeout: int,
) -> dict[str, Any]:
    """Phase 1-3: create empty disk, boot live ISO, check networking & firewall auth, install to disk."""
    subprocess.run(["qemu-img", "create", "-f", "qcow2", str(disk), disk_size], check=True)
    mon = workdir / "live-mon.sock"
    ser = workdir / "live-ser.sock"
    for sock in (mon, ser):
        sock.unlink(missing_ok=True)

    cmd = qemu_base_args(mon, ser, memory_mb=memory_mb, cpus=cpus) + [
        "-cdrom", str(iso),
        "-drive", f"file={disk},format=qcow2,if=virtio",
        "-boot", "d",
    ]
    qemu = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        wait_for_sock(mon)
        wait_for_sock(ser)
        sc = SerialClient(str(ser))
        boot_out = sc.read_until(["sios login:"], timeout=float(boot_timeout))
        if "sios login:" not in boot_out:
            raise RuntimeError("Live ISO did not reach login prompt on ttyS0")

        time.sleep(6)
        send_text_mon(str(mon), f"{password}\n")
        time.sleep(1.5)
        send_text_mon(str(mon), f"{password}\n")
        time.sleep(5)
        login_ttyS0(sc, mon, password)

        net_cmd = (
            "echo '=== LIVE_NM ==='; systemctl is-active NetworkManager; "
            "echo '=== LIVE_IP ==='; ip -4 addr show; "
            "echo '=== LIVE_APT ==='; sudo -n /usr/local/libexec/sios-priv-helper apt-update && echo APT_OK || echo APT_FAIL; "
            "echo '=== LIVE_FW_UNAUTH ==='; sudo -n /usr/local/libexec/sios-priv-helper kidnet-clear 2>&1; echo FW_CLEAR_RC=$?; "
            "sudo -n /usr/local/libexec/sios-priv-helper kidnet-apply /dev/null 2>&1; echo FW_APPLY_RC=$?; "
            "echo '__LIVE''_NET_DONE__'\n"
        )
        sc.send(net_cmd)
        net_out = sc.read_until(["__LIVE_NET_DONE__"], timeout=120)
        live_nm_active = "active" in net_out
        live_apt_ok = "APT_OK" in net_out
        fw_clear_rejected = ("FW_CLEAR_RC=" in net_out) and ("FW_CLEAR_RC=0" not in net_out)
        fw_apply_rejected = ("FW_APPLY_RC=" in net_out) and ("FW_APPLY_RC=0" not in net_out)
        live_firewall_unauth_rejected = fw_clear_rejected and fw_apply_rejected

        fk_cmd = (
            "PYTHONPATH=/opt/sios/src python3 -c \"import re, stat; from pathlib import Path; "
            "from sios.core.field_kit import save_field_report; "
            "r = save_field_report(output_dir='/tmp/sios-live-field-report'); "
            "md = Path(r['md_path']); js = Path(r['json_path']); "
            "txt = md.read_text() + js.read_text(); "
            "no_mac = re.search(r'\\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\\b', txt) is None; "
            "no_uuid = re.search(r'\\b[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\\b', txt) is None; "
            "perm = stat.S_IMODE(md.stat().st_mode) == 0o600 and stat.S_IMODE(js.stat().st_mode) == 0o600; "
            "print('LIVE_FK_OK' if (no_mac and no_uuid and perm) else 'LIVE_FK_FAIL')\"; "
            "echo '__LIVE_FK''_DONE__'\n"
        )
        sc.send(fk_cmd)
        fk_out = sc.read_until(["__LIVE_FK_DONE__"], timeout=60)
        live_field_kit_ok = "LIVE_FK_OK" in fk_out

        inst_cmd = (
            f"printf '%s\\n' '{password}' | sudo -S /usr/local/libexec/sios-priv-helper install-disk "
            "--choice replace --target-disk /dev/vda --real "
            "--i-understand-this-will-modify-disks --confirm-replace "
            '--extra-cmdline "console=tty0 console=ttyS0,115200n8"; '
            'echo "INSTALL_RC=$?"; sync; echo "__INST""ALL_DONE__"\n'
        )
        sc.send(inst_cmd)
        inst_out = sc.read_until(["__INSTALL_DONE__"], timeout=float(install_timeout))
        install_ok = "INSTALL_RC=0" in inst_out
        time.sleep(1.5)
        sc.close()
        mon_cmd(str(mon), "quit")
        if not install_ok:
            raise RuntimeError(f"Live ISO install-disk failed (tail={inst_out[-800:]!r})")
        return {
            "live_nm_active": live_nm_active,
            "live_apt_ok": live_apt_ok,
            "live_firewall_unauth_rejected": live_firewall_unauth_rejected,
            "live_field_kit_ok": live_field_kit_ok,
            "install_ok": install_ok,
        }
    finally:
        try:
            qemu.wait(timeout=15)
        except subprocess.TimeoutExpired:
            qemu.kill()


def _advance_past_welcome_to_home(sc: SerialClient, mon: Path, workdir: Path, home_screenshot: Path) -> tuple[str, int]:
    """Complete first-boot onboarding on the installed VM, relaunch Breath UI, and capture main Home."""
    cmd = (
        "PYTHONPATH=/opt/sios/src python3 -c \"from sios.first_boot import FirstBootFlow; "
        "f = FirstBootFlow(); f.apply()\" && "
        "rm -f /home/sios/.sios/first_boot_progress.json && "
        "pkill -f 'python3 -m sios ui' || true; "
        "sleep 2; "
        "nohup env PYTHONPATH=/opt/sios/src WAYLAND_DISPLAY=wayland-0 XDG_RUNTIME_DIR=/run/user/$(id -u) "
        "GSK_RENDERER=cairo SIOS_GLASS_RENDERER=frames python3 -m sios ui --fullscreen >/tmp/sios_home_ui.log 2>&1 & "
        "sleep 6; echo '__HOME_UI''_READY__'\n"
    )
    sc.send(cmd)
    sc.read_until(["__HOME_UI_READY__"], timeout=45)
    return _capture_desktop_screenshot(mon, workdir, home_screenshot)


def _summon_overlay_and_capture(
    sc: SerialClient, mon: Path, workdir: Path, overlay_screenshot: Path | None
) -> tuple[bool, str, int]:
    """Invoke 'sios ui --summon' inside the running installed VM and capture the overlay screenshot."""
    cmd = (
        "PYTHONPATH=/opt/sios/src python3 -m sios ui --summon; "
        "echo SUMMON_RC=$?; sleep 3; echo '__OVERLAY''_READY__'\n"
    )
    sc.send(cmd)
    out = sc.read_until(["__OVERLAY_READY__"], timeout=30)
    summon_ok = "SUMMON_RC=0" in out
    saved = ""
    nbytes = 0
    if overlay_screenshot is not None:
        saved, nbytes = _capture_desktop_screenshot(mon, workdir, overlay_screenshot)
    return summon_ok, saved, nbytes


def _visible_wayland_display_setup() -> str:
    """Shell snippet exporting WAYLAND_DISPLAY of the newest Breath UI (welcome relaunch uses wayland-1)."""
    return (
        "export XDG_RUNTIME_DIR=/run/user/$(id -u); "
        "_u92_pid=$(pgrep -f 'python3 -m sios ui' | while read p; do "
        "d=$(tr '\\000' '\\n' < /proc/$p/environ 2>/dev/null | sed -n 's/^WAYLAND_DISPLAY=//p'); "
        "[ -n \"$d\" ] && echo \"$p $d\"; done | sort -n | tail -n 1 | awk '{print $2}'); "
        "export WAYLAND_DISPLAY=${_u92_pid:-wayland-0}; echo U92_DISPLAY=$WAYLAND_DISPLAY; "
    )


def _dark_fraction(png: Path, box: tuple[float, float, float, float]) -> float:
    """Fraction of dark pixels inside a relative box of the screenshot."""
    try:
        from PIL import Image
    except ImportError:
        return 0.0
    if not png.is_file():
        return 0.0
    with Image.open(png) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        crop = rgb.crop((int(w * box[0]), int(h * box[1]), int(w * box[2]), int(h * box[3])))
        px = list(crop.getdata())
    if not px:
        return 0.0
    return round(sum(1 for r, g, b in px if r < 60 and g < 60 and b < 60) / len(px), 3)

def _overlay_card_visible(png: Path) -> tuple[bool, float]:
    """Return (visible, light_fraction) for the Ask SiOS card area near the top centre of the frame."""
    try:
        from PIL import Image
    except ImportError:
        return False, 0.0
    if not png.is_file():
        return False, 0.0
    with Image.open(png) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        box = rgb.crop((int(w * 0.36), int(h * 0.42), int(w * 0.64), int(h * 0.55)))
        px = list(box.getdata())
    if not px:
        return False, 0.0
    light = sum(1 for r, g, b in px if r > 200 and g > 200 and b > 200)
    frac = light / len(px)
    return frac >= 0.5, round(frac, 3)


def _summon_overlay_over_app_via_sendkey(
    sc: SerialClient, mon: Path, workdir: Path, screenshot: Path | None
) -> tuple[bool, str, int]:
    """Open foot (another Wayland app), inject real Super+Space via QEMU sendkey, verify overlay raises on top."""
    # Dismiss any open overlay first so Breath is clean behind foot
    mon_cmd(str(mon), "sendkey esc", wait=0.8)
    # The serial shell is already the unprivileged 'sios' user; 'su - sios' would prompt for a password.
    launch_cmd = (
        _visible_wayland_display_setup()
        + "rm -f /run/user/$(id -u)/sios-summon /tmp/sios-summon-$(id -u); "
        "nohup foot -T OtherApp >/tmp/foot-u92.log 2>&1 & "
        "sleep 3; echo FOOT_PIDS=$(pgrep -x foot | tr '\\n' ','); echo '__FOOT''_READY__'\n"
    )
    sc.send(launch_cmd)
    launch_out = sc.read_until(["__FOOT_READY__"], timeout=30)
    foot_running = any(
        ln.strip().startswith("FOOT_PIDS=") and any(ch.isdigit() for ch in ln)
        for ln in launch_out.splitlines()
    )
    before_png = workdir / "u92_foot_before_sendkey.png"
    _capture_desktop_screenshot(mon, workdir, before_png)
    before_dark = _dark_fraction(before_png, (0.30, 0.30, 0.70, 0.75))
    foot_visible = before_dark >= 0.5

    # Inject real hardware Super+Space via QEMU monitor so labwc handles W-space
    mon_cmd(str(mon), "sendkey meta_l-spc", wait=3.0)

    saved = ""
    nbytes = 0
    if screenshot is not None:
        saved, nbytes = _capture_desktop_screenshot(mon, workdir, screenshot)
        after_png = screenshot
    else:
        after_png = workdir / "u92_after_sendkey.png"
        _capture_desktop_screenshot(mon, workdir, after_png)
    overlay_visible, after_frac = _overlay_card_visible(after_png)
    # Verify foot remains visible AROUND the compact floating card (lower/side regions still dark)
    around_above_dark = _dark_fraction(after_png, (0.40, 0.26, 0.60, 0.36))
    around_below_dark = _dark_fraction(after_png, (0.40, 0.60, 0.60, 0.78))
    foot_visible_around = around_above_dark >= 0.5 and around_below_dark >= 0.5

    # Press Esc and confirm the overlay card is dismissed and foot is back in front
    mon_cmd(str(mon), "sendkey esc", wait=1.5)
    after_esc_png = workdir / "u93_foot_after_esc.png"
    _capture_desktop_screenshot(mon, workdir, after_esc_png)
    esc_card_still_visible, esc_light = _overlay_card_visible(after_esc_png)
    esc_foot_dark = _dark_fraction(after_esc_png, (0.36, 0.42, 0.64, 0.55))
    esc_returned_foot = (not esc_card_still_visible) and (esc_foot_dark >= 0.5)

    print(
        f"u93 floating-overlay probe: foot_running={foot_running} foot_visible_before={foot_visible} (dark={before_dark}) "
        f"overlay_after={overlay_visible} ({after_frac}) foot_visible_around={foot_visible_around} "
        f"(above={around_above_dark}, below={around_below_dark}) esc_returned_foot={esc_returned_foot} "
        f"(esc_light={esc_light}, esc_dark={esc_foot_dark})",
        flush=True,
    )

    sc.send("pkill -x foot 2>/dev/null || true; echo '__FOOT''_CLEAN__'\n")
    sc.read_until(["__FOOT_CLEAN__"], timeout=15)
    return bool(foot_running and foot_visible and overlay_visible and foot_visible_around and esc_returned_foot), saved, nbytes


def _capture_manual_1024_in_guest(
    sc: SerialClient, mon: Path, workdir: Path, screenshot: Path | None
) -> tuple[bool, str, int]:
    """Resize the guest output to 1024x768 via wlr-randr, open Manual mode, and capture the Manual bar."""
    if screenshot is None:
        return False, "", 0
    mon_cmd(str(mon), "sendkey esc", wait=0.6)
    cmd = (
        _visible_wayland_display_setup()
        + "wlr-randr --output Virtual-1 --mode 1024x768 2>&1; echo RANDR_RC=$?; "
        "sleep 2; printf 'manual\\n' > /tmp/sios-ui-screen; "
        "sleep 4; wlr-randr 2>/dev/null | grep -F current; echo '__RANDR''_DONE__'\n"
    )
    sc.send(cmd)
    out = sc.read_until(["__RANDR_DONE__"], timeout=40)
    resized = "RANDR_RC=0" in out and "1024x768" in out
    saved, nbytes = _capture_desktop_screenshot(mon, workdir, screenshot)
    try:
        from PIL import Image

        with Image.open(screenshot) as im:
            print(f"u92 manual screenshot size: {im.size}", flush=True)
            resized = resized and im.size == (1024, 768)
    except Exception:
        resized = False
    return bool(resized), saved, nbytes



U124_JQ_URL = "https://github.com/jqlang/jq/releases/download/jq-1.7.1/jq-windows-amd64.exe"
U124_JQ_SHA256 = "7451fbbf37feffb9bf262bd97c54f0da558c63f0748e64152dd87b0a07b6d6ab"


def _compile_u124_wine_exes(workdir: Path) -> tuple[bytes, bytes]:
    """Cross-compile tiny console + GUI Windows x86-64 .exe binaries at test time with mingw-w64."""
    cc = shutil.which("x86_64-w64-mingw32-gcc")
    if not cc:
        raise RuntimeError("x86_64-w64-mingw32-gcc is required on host to build u124 Windows test binaries")
    bdir = workdir / "u124_bins"
    bdir.mkdir(parents=True, exist_ok=True)
    console_c = bdir / "hello_console.c"
    gui_c = bdir / "hello_gui.c"
    console_exe = bdir / "hello_console.exe"
    gui_exe = bdir / "hello_gui.exe"

    console_c.write_text(
        '#include <stdio.h>\n'
        'int main(void) {\n'
        '    printf("SIOS_WINE_CONSOLE_OK 42\\n");\n'
        '    fflush(stdout);\n'
        '    return 0;\n'
        '}\n',
        encoding="utf-8",
    )
    gui_c.write_text(
        '#include <windows.h>\n'
        'static LRESULT CALLBACK WndProc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {\n'
        '    if (msg == WM_TIMER) { PostQuitMessage(0); return 0; }\n'
        '    if (msg == WM_DESTROY) { PostQuitMessage(0); return 0; }\n'
        '    return DefWindowProcA(hwnd, msg, wp, lp);\n'
        '}\n'
        'int WINAPI WinMain(HINSTANCE hInst, HINSTANCE hPrev, LPSTR lpCmd, int nShow) {\n'
        '    WNDCLASSA wc = {0};\n'
        '    wc.lpfnWndProc = WndProc;\n'
        '    wc.hInstance = hInst;\n'
        '    wc.lpszClassName = "SiOSWineProofClass";\n'
        '    RegisterClassA(&wc);\n'
        '    HWND hwnd = CreateWindowA("SiOSWineProofClass", "SiOS Wine Proof Window",\n'
        '        WS_OVERLAPPEDWINDOW, 40, 40, 320, 180, NULL, NULL, hInst, NULL);\n'
        '    ShowWindow(hwnd, SW_SHOW);\n'
        '    UpdateWindow(hwnd);\n'
        '    SetTimer(hwnd, 1, 25000, NULL);\n'
        '    MSG msg;\n'
        '    while (GetMessageA(&msg, NULL, 0, 0) > 0) {\n'
        '        TranslateMessage(&msg);\n'
        '        DispatchMessageA(&msg);\n'
        '    }\n'
        '    return 0;\n'
        '}\n',
        encoding="utf-8",
    )
    subprocess.run([cc, "-Os", "-s", str(console_c), "-o", str(console_exe)], check=True)
    subprocess.run([cc, "-Os", "-s", "-mwindows", str(gui_c), "-o", str(gui_exe), "-luser32", "-lgdi32"], check=True)
    return console_exe.read_bytes(), gui_exe.read_bytes()


def _u126_before_first_exe_snippet() -> str:
    return """# u126: state of Windows app support BEFORE the first-ever .exe on this fresh install
u126 = {}
u126["wine_in_iso"] = bool(shutil.which("wine") or shutil.which("wine64"))
u126["wine32_in_iso"] = Path("/usr/lib/i386-linux-gnu/wine/i386-windows").is_dir() or Path("/usr/lib/wine/i386-windows").is_dir()
u126["shipped_bases"] = sorted(d.name for d in Path("/usr/lib/sios/wine-base").iterdir()) if Path("/usr/lib/sios/wine-base").is_dir() else []
u126["dpkg_wine"] = subprocess.run(["dpkg-query", "-W", "-f", "${Package}=${Status}|", "wine", "wine64", "wine32:i386"], capture_output=True, text=True, check=False).stdout.strip().splitlines()
try:
    from sios.opener import wine_ready as _wr
    _dh = Path.home() / ".sios"
    u126["default_home_bases"] = sorted(d.name + (":shipped" if _wr._seeded_marker(d) else "") for d in (_dh / "opener" / "wine" / "_bases").iterdir() if d.is_dir()) if (_dh / "opener" / "wine" / "_bases").is_dir() else []
    u126["default_home_state"] = _wr.read_windows_support_state(_dh)
    u126["status_message"] = _wr.windows_support_status(_dh).get("message")
except Exception as _exc:
    u126["default_home_error"] = str(_exc)
u126["fresh_home_bases_before"] = sorted(d.name for d in (base / "opener" / "wine" / "_bases").iterdir()) if (base / "opener" / "wine" / "_bases").is_dir() else []
# u126 add-on design: background fetch/verify/install of the Wine add-on pack from the
# local HTTP server that mimics the GitHub release URL (SIOS_ADDON_BASE_URL set by the host).
try:
    from sios.opener import addon_packs as _ap
    _dh = Path.home() / ".sios"
    u126["login_background"] = {
        "default_home_addon_installed": _ap.addon_installed(_dh),
        "default_home_state": _wr.read_windows_support_state(_dh),
    }
    u126["addon_base_url"] = os.environ.get("SIOS_ADDON_BASE_URL", "")
    if not u126["wine_in_iso"] and u126["addon_base_url"]:
        from sios.modes import set_mode as _set_mode
        u126["mode_before"] = __import__("sios.modes", fromlist=["current_mode"]).current_mode()
        _set_mode("connected")
        _saved_home = os.environ.pop("SIOS_HOME", None)
        _set_mode("connected")
        if _saved_home is not None:
            os.environ["SIOS_HOME"] = _saved_home
        _tb = time.monotonic()
        from sios.comfort.sensors import sample as _sample_comfort
        _initial_reading = _sample_comfort()
        u126["comfort_before_fetch"] = {"reading": _initial_reading.to_dict(), "allowed": list(_wr._comfort_allows(_initial_reading, None, base))}
        _prep = _wr.prepare_windows_support(base, background=True)
        _wr.join_windows_support(base, timeout=1500.0)
        # Preceding desktop probes send input and briefly load the weak VM.
        # Retry only a normal background preparation that was deferred before downloading.
        u126["deferred_prepare_retries"] = 0
        if not _ap.addon_installed(base) and not _wr.read_windows_support_state(base):
            _settle_deadline = time.monotonic() + 120.0
            while time.monotonic() < _settle_deadline and not _ap.addon_installed(base):
                time.sleep(5.0)
                _allowed, _why = _ap.should_fetch_addon(base, permission=_wr._permission_default, installed=lambda: False)
                u126["deferred_prepare_reason"] = _why
                if not _allowed and not _why.startswith("paused"):
                    break
                if _allowed:
                    u126["deferred_prepare_retries"] += 1
                    _prep = _wr.prepare_windows_support(base, background=True)
                    _wr.join_windows_support(base, timeout=1500.0)
                    if _wr.read_windows_support_state(base) or u126["deferred_prepare_retries"] >= 3:
                        break
        u126["background_fetch_s"] = round(time.monotonic() - _tb, 2)
        u126["background_prepare"] = _prep
        u126["state_after_fetch"] = _wr.read_windows_support_state(base)
        u126["addon_installed"] = _ap.addon_installed(base)
        _ar = _ap.addon_dir(base)
        u126["addon_installed_json"] = json.loads((_ar / "installed.json").read_text()) if (_ar / "installed.json").is_file() else {}
        u126["addon_wine32"] = _ap.addon_wine32_available(base)
        u126["bases_after_fetch"] = sorted(d.name for d in (base / "opener" / "wine" / "_bases").iterdir()) if (base / "opener" / "wine" / "_bases").is_dir() else []
        u126["status_after_fetch"] = _wr.windows_support_status(base).get("message")
        try:
            _bd = base / "opener" / "wine" / "_bases" / "win64-wine-10.0"
            u126["base_listing"] = sorted(x.name for x in (_bd / "prefix").iterdir()) if (_bd / "prefix").is_dir() else []
            u126["base_meta_exists"] = (_bd / "meta.json").is_file()
            _bw = _ap._addon_base_bwrap(base, _bd)
            _dg = {}
            for _c in (["/usr/bin/wine", "--version"], ["/bin/ls", "-la", "/usr/bin/wine", "/usr/lib/wine"], ["/usr/bin/wine", "wineboot", "-i"]):
                _pr = subprocess.run(_bw + ["--"] + _c, capture_output=True, text=True, timeout=120, env=dict(os.environ, WINEPREFIX=str(_bd / "prefix"), WINEARCH="win64"))
                _dg[" ".join(_c)] = [_pr.returncode, (_pr.stdout + _pr.stderr)[-400:]]
            _pr = subprocess.run(_bw + ["--", "/usr/lib/wine/wineserver64", "-w"], capture_output=True, text=True, timeout=60, env=dict(os.environ, WINEPREFIX=str(_bd / "prefix")))
            u126["base_listing_after_manual"] = sorted(x.name for x in (_bd / "prefix").iterdir())
            u126["diag"] = _dg
        except Exception as _e:
            u126["diag_error"] = repr(_e)
        _leak = []
        for _bp in (base / "opener" / "wine" / "_bases").glob("*/prefix/drive_c/users/*"):
            _leak.append(_bp.name)
        u126["base_user_dirs"] = sorted(set(_leak))
except Exception as _exc:
    u126["addon_fetch_error"] = repr(_exc)
"""


def _u126_after_snippet() -> str:
    return """# u126: 32-bit Windows program through real wine32, plus base source
try:
    _bases = base / "opener" / "wine" / "_bases"
    u126["bases_after"] = {d.name: (json.loads((d / "meta.json").read_text()) if (d / "meta.json").is_file() else {}) for d in _bases.iterdir() if d.is_dir()} if _bases.is_dir() else {}
    _log = base / "opener" / "logs" / "wine.log"
    if _log.exists():
        _log.write_text("")
    from sios.opener import addon_packs as _ap32
    _w32_before = _ap32.addon_wine32_available(base)
    t0 = time.monotonic()
    r32 = opener.open("/tmp/u124-bins/hello32.exe")
    dt32 = round(time.monotonic() - t0, 2)
    _w32_after = _ap32.addon_wine32_available(base)
    _w32_meta = _ap32.addon_dir(base) / "wine32.json"
    u126["wine32_pack"] = {"available_before_first_32bit_exe": _w32_before, "available_after": _w32_after,
        "wine32_json": json.loads(_w32_meta.read_text()) if _w32_meta.is_file() else {}}
    log32 = _log.read_text(encoding="utf-8", errors="replace") if _log.exists() else ""
    _deadline = time.monotonic() + 30
    while "SIOS_WINE_32BIT_OK 32" not in log32 and time.monotonic() < _deadline:
        time.sleep(0.5)
        log32 = _log.read_text(encoding="utf-8", errors="replace") if _log.exists() else ""
    t0 = time.monotonic()
    r32b = opener.open("/tmp/u124-bins/hello32.exe")
    dt32b = round(time.monotonic() - t0, 2)
    u126["exe32"] = {
        "ok": bool(r32.ok),
        "strategy": r32.strategy,
        "reply": r32.reply,
        "time_s": dt32,
        "second_ok": bool(r32b.ok),
        "second_time_s": dt32b,
        "output_captured": "SIOS_WINE_32BIT_OK 32" in log32,
        "base_id": (r32.details.get("settings") or {}).get("base_id"),
        "space_mode": (r32.details.get("settings") or {}).get("space_mode"),
        "pe_machine": (lambda b: hex(int.from_bytes(b[int.from_bytes(b[0x3c:0x40], "little") + 4:][:2], "little")))(Path("/tmp/u124-bins/hello32.exe").read_bytes()),
    }
except Exception as _exc:
    u126["exe32"] = {"ok": False, "error": str(_exc)}
u126["journal_wine"] = [e.get("description") for e in journal.read_entries() if "wine" in json.dumps(e).lower()]
u126["first_exe_time_s"] = res["console"].get("time_s")
res["u126"] = u126
res["u126_first_windows_app_ok"] = bool(
    not u126.get("wine_in_iso")
    and u126.get("addon_installed")
    and bool((u126.get("addon_installed_json") or {}).get("sha256"))
    and res["console"].get("ok")
    and float(res["console"].get("time_s") or 9999) < 30.0
    and u126.get("exe32", {}).get("ok")
    and u126.get("exe32", {}).get("strategy") == "wine"
    and u126.get("exe32", {}).get("output_captured")
    and u126.get("exe32", {}).get("pe_machine") == "0x14c"
    and not (u126.get("wine32_pack") or {}).get("available_before_first_32bit_exe")
    and bool((u126.get("wine32_pack") or {}).get("available_after"))
    and "Installed wine" not in (u126.get("journal_wine") or [])
)
"""


def _compile_u126_wine32_exe(workdir: Path) -> bytes:
    """Cross-compile a tiny 32-bit (i686) Windows console .exe at test time."""
    cc = shutil.which("i686-w64-mingw32-gcc")
    if not cc:
        raise RuntimeError("i686-w64-mingw32-gcc is required on host to build the u126 32-bit Windows test binary")
    bdir = workdir / "u124_bins"
    bdir.mkdir(parents=True, exist_ok=True)
    src = bdir / "hello32.c"
    exe = bdir / "hello32.exe"
    src.write_text(
        '#include <stdio.h>\n'
        'int main(void) {\n'
        '    printf(\"SIOS_WINE_32BIT_OK 32\\n\");\n'
        '    fflush(stdout);\n'
        '    return 0;\n'
        '}\n',
        encoding="utf-8",
    )
    subprocess.run([cc, "-Os", "-s", str(src), "-o", str(exe)], check=True)
    return exe.read_bytes()


def _u125_wine_spaces_guest_snippet() -> str:
    return """
from sios.opener import wine_spaces as _ws
def _du_kb(p: Path) -> int:
    if not p.exists(): return -1
    out = subprocess.run(["du", "-sk", str(p)], capture_output=True, text=True, check=False).stdout.strip()
    return int(out.split()[0]) if out else -1
wine_root = base / "opener" / "wine"
bases_root = wine_root / "_bases"
base_dirs = [d for d in bases_root.iterdir() if d.is_dir()] if bases_root.is_dir() else []
base_pfx = (base_dirs[0] / "prefix") if base_dirs else None
t_c2 = time.monotonic()
r1_2 = opener.open("/tmp/u124-bins/hello_console.exe")
dt1_2 = round(time.monotonic() - t_c2, 2)
res["console"]["second_ok"] = bool(r1_2.ok)
res["console"]["second_time_s"] = dt1_2
res["console"]["space_mode"] = (r1.details.get("settings") or {}).get("space_mode")
u125_info = {
    "base_count": len(base_dirs),
    "base_ready": bool(base_dirs and _ws.is_base_ready(base_dirs[0])),
    "base_du_kb": _du_kb(bases_root),
    "total_wine_du_kb": _du_kb(wine_root),
    "app_du_kb": {
        "console": _du_kb(wine_root / "hello-console"),
        "gui": _du_kb(wine_root / "hello-gui"),
        "jq": _du_kb(wine_root / "jq-windows-amd64"),
    },
    "app_unique_bytes": {
        "console": _ws.measure_space_unique_bytes(wine_root / "hello-console", base_pfx),
        "gui": _ws.measure_space_unique_bytes(wine_root / "hello-gui", base_pfx),
        "jq": _ws.measure_space_unique_bytes(wine_root / "jq-windows-amd64", base_pfx),
    },
}
_u125_before_undo = journal.read_entries()
u125_info["undo_result"] = journal.undo_last()
u125_info["journal_before_undo"] = [e.get("description") for e in _u125_before_undo if e.get("undo") and not e.get("undone")]
u125_info["undo_removed_last"] = not (wine_root / "jq-windows-amd64").exists() if res["portable"].get("downloaded") else not (wine_root / "hello-gui").exists()
u125_info["base_intact_after_undo"] = bool(base_dirs and _ws.is_base_ready(base_dirs[0]))
res["u125"] = u125_info
modes_ok = all(m in {"overlay", "reflink", "hardlink"} for m in [res["console"].get("space_mode"), res["gui"].get("space_mode")])
small_ok = u125_info["app_unique_bytes"]["console"] < 50 * 1024 * 1024 and u125_info["app_unique_bytes"]["gui"] < 50 * 1024 * 1024
res["u125_wine_spaces_ok"] = bool(u125_info["base_ready"] and modes_ok and small_ok and u125_info["undo_removed_last"] and u125_info["base_intact_after_undo"])
"""


def _u126_start_addon_server() -> tuple[str, Any]:
    """Serve the locally built add-on packs over HTTP, mimicking the GitHub release URL."""
    import functools
    import threading
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    src = Path(os.environ.get("SIOS_ADDON_SERVE_DIR", "/workspace/sios-addons"))
    if not (src / "sios-addons.json").is_file():
        return "", None
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(src))
    httpd = ThreadingHTTPServer(("0.0.0.0", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    return f"SIOS_ADDON_BASE_URL=http://10.0.2.2:{port} ", httpd


def _u124_console_result_snippet() -> str:
    return """# Wine may still be starting when the opener returns. Wait for the first app's
# actual output before launching anything else (same approach as the 32-bit probe).
_console_wait_start = time.monotonic()
log1 = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
while "SIOS_WINE_CONSOLE_OK 42" not in log1 and time.monotonic() - _console_wait_start < 120.0:
    time.sleep(0.5)
    log1 = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
p1 = base / "opener" / "wine" / "hello-console" / "prefix"
res["console"] = {
    "ok": bool(r1.ok),
    "strategy": r1.strategy,
    "reply": r1.reply,
    "time_s": dt1,
    "prefix_exists": p1.exists(),
    "prefix_mb": dir_mb(p1),
    "output_captured": "SIOS_WINE_CONSOLE_OK 42" in log1,
    "output_wait_s": round(time.monotonic() - _console_wait_start, 2),
    "log_tail": log1[-2000:],
    "no_raw_error": "traceback" not in (r1.reply or "").lower(),
}
"""


def _u124_gui_result_snippet() -> str:
    return """if shutil.which("xdotool") and os.environ.get("DISPLAY"):
    _gui_wait_start = time.monotonic()
    while True:
        pr = subprocess.run(["xdotool", "search", "--name", "SiOS Wine Proof Window"], capture_output=True, text=True, check=False)
        ids = [ln.strip() for ln in (pr.stdout or "").splitlines() if ln.strip()]
        if ids:
            win_ids = ids
            break
        if time.monotonic() - _gui_wait_start >= 120.0:
            break
        time.sleep(0.5)
res["gui"] = {
    "ok": bool(r2.ok),
    "strategy": r2.strategy,
    "reply": r2.reply,
    "time_s": dt2,
    "prefix_exists": p2.exists(),
    "prefix_mb": dir_mb(p2),
    "window_appeared": bool(win_ids),
    "window_ids": win_ids,
    "log_tail": log_path.read_text(encoding="utf-8", errors="replace")[-2000:] if log_path.exists() else "",
    "space_mode": (r2.details.get("settings") or {}).get("space_mode"),
    "no_raw_error": "traceback" not in (r2.reply or "").lower(),
}
"""


def _u124_real_wine_and_offline_probe(sc: SerialClient, workdir: Path) -> dict[str, Any]:
    """Upgrade 124 (ADR 0197): real offline detection + real Wine run through SiOS Open Anything in VM."""
    import base64
    import gzip
    import re

    out: dict[str, Any] = {
        "u124_real_offline_ok": False,
        "u124_real_wine_ok": False,
        "u125_wine_spaces_ok": False,
        "u126_first_windows_app_ok": False,
        "u124_wine_details": {},
    }
    try:
        console_bytes, gui_bytes = _compile_u124_wine_exes(workdir)
        u126_32_bytes = _compile_u126_wine32_exe(workdir)
    except Exception as exc:
        out["u124_wine_details"] = {"error": f"host_compile_failed: {exc}"}
        return out

    # Transfer gzipped base64 binaries to guest /tmp/u124-bins
    sc.send("rm -rf /tmp/u124-bins && mkdir -p /tmp/u124-bins && echo '__U124_DIR''_OK__'\n")
    sc.read_until(["__U124_DIR_OK__"], timeout=15)

    for fname, raw in (("hello_console.exe", console_bytes), ("hello_gui.exe", gui_bytes), ("hello32.exe", u126_32_bytes)):
        gz_b64 = base64.b64encode(gzip.compress(raw, compresslevel=9)).decode("ascii")
        sc.send(f": > /tmp/u124-bins/{fname}.gz.b64\n")
        for i in range(0, len(gz_b64), 2048):
            chunk = gz_b64[i : i + 2048]
            sc.send(f"printf '%s' '{chunk}' >> /tmp/u124-bins/{fname}.gz.b64\n")
        sc.send(
            f"base64 -d /tmp/u124-bins/{fname}.gz.b64 | gzip -dc > /tmp/u124-bins/{fname} "
            f"&& rm -f /tmp/u124-bins/{fname}.gz.b64 && echo '__U124_BIN_{fname}''_OK__'\n"
        )
        sc.read_until([f"__U124_BIN_{fname}_OK__"], timeout=30)

    guest_py = f"""
import hashlib, json, os, shutil, subprocess, time, urllib.request
from pathlib import Path
from sios.offline.connectivity import check_connectivity, clear_connectivity_cache, is_offline
from sios.opener.resolve import Opener
from sios.opener.system import RealSystem
from sios.security.priv_helper import run_priv_helper, set_app_install_permission
from sios import journal

res = {{"offline": {{}}, "console": {{}}, "gui": {{}}, "portable": {{}}}}

# 1. Real offline detection inside installed VM
clear_connectivity_cache()
st = check_connectivity(force_refresh=True)
os.environ["SIOS_OFFLINE"] = "1"
off_flag = is_offline(force_refresh=True)
os.environ.pop("SIOS_OFFLINE", None)
res["offline"] = {{
    "online": st.online,
    "source": st.source,
    "detail": st.detail,
    "flag_override_offline": off_flag,
}}
res["u124_real_offline_ok"] = bool(st.online and st.source in {{"nmcli", "local_route"}} and off_flag)

# 2. Discover live XWayland DISPLAY & XAUTHORITY from running desktop
disp = os.environ.get("DISPLAY") or ""
xauth = os.environ.get("XAUTHORITY") or ""
wdisp = os.environ.get("WAYLAND_DISPLAY") or ""
for pid_dir in Path("/proc").iterdir():
    if not pid_dir.name.isdigit():
        continue
    try:
        cmd = (pid_dir / "cmdline").read_text(encoding="utf-8", errors="ignore")
        if "labwc" not in cmd and "sios" not in cmd and "foot" not in cmd:
            continue
        env_raw = (pid_dir / "environ").read_bytes().split(bytes([0]))
        for kv in env_raw:
            if kv.startswith(b"DISPLAY=") and not disp:
                disp = kv.split(b"=", 1)[1].decode("utf-8", "ignore")
            elif kv.startswith(b"XAUTHORITY=") and not xauth:
                xauth = kv.split(b"=", 1)[1].decode("utf-8", "ignore")
            elif kv.startswith(b"WAYLAND_DISPLAY=") and not wdisp:
                wdisp = kv.split(b"=", 1)[1].decode("utf-8", "ignore")
    except OSError:
        continue
if not disp and Path("/tmp/.X11-unix/X0").exists():
    disp = ":0"
if disp:
    os.environ["DISPLAY"] = disp
if xauth and Path(xauth).is_file():
    os.environ["XAUTHORITY"] = xauth
if wdisp:
    os.environ["WAYLAND_DISPLAY"] = wdisp
os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{{os.getuid()}}")
res["display_env"] = {{"DISPLAY": disp, "XAUTHORITY": xauth, "WAYLAND_DISPLAY": wdisp}}

# 3. Real Wine proof through real SiOS Open Anything path (not simulated)
os.environ["SIOS_OPENER_SIMULATE"] = "0"
os.environ["SIOS_PACKAGES"] = "real"
os.environ["SIOS_LLM"] = "mock"
os.environ["SIOS_COMFORT"] = "off"
os.environ["SIOS_EXPLICIT_INSTALL_APPROVED"] = "1"
base = Path.home() / ".local" / "share" / "sios-u124-proof"
shutil.rmtree(base, ignore_errors=True)
base.mkdir(parents=True, exist_ok=True)
os.environ["SIOS_HOME"] = str(base)
set_app_install_permission(True, base)

def dir_mb(p: Path) -> float:
    if not p.exists():
        return 0.0
    pr = subprocess.run(["du", "-sm", str(p)], capture_output=True, text=True, check=False)
    try:
        return float(pr.stdout.strip().split()[0])
    except Exception:
        return 0.0

sys_real = RealSystem()
opener = Opener(system=sys_real, assume_yes=True)

{_u126_before_first_exe_snippet()}

# 3a. Console .exe (triggers real approved Wine install on first run if Wine not yet present)
t0 = time.monotonic()
r1 = opener.open("/tmp/u124-bins/hello_console.exe")
dt1 = round(time.monotonic() - t0, 2)
log_path = base / "opener" / "logs" / "wine.log"
{_u124_console_result_snippet()}

# Ensure xdotool is available via approved allowlist for real GUI window verification
if not shutil.which("xdotool"):
    run_priv_helper("app-install", "xdotool", timeout=180)

# 3b. GUI .exe
t0 = time.monotonic()
r2 = opener.open("/tmp/u124-bins/hello_gui.exe")
dt2 = round(time.monotonic() - t0, 2)
p2 = base / "opener" / "wine" / "hello-gui" / "prefix"
win_ids = []
{_u124_gui_result_snippet()}

# 3c. Well-known open-source portable Windows app (jq 1.7.1) with pinned SHA-256
jq_path = Path("/tmp/u124-bins/jq-windows-amd64.exe")
try:
    urllib.request.urlretrieve("{U124_JQ_URL}", str(jq_path))
    digest = hashlib.sha256(jq_path.read_bytes()).hexdigest()
    sha_ok = digest == "{U124_JQ_SHA256}"
    if sha_ok:
        t0 = time.monotonic()
        r3 = opener.open(str(jq_path))
        dt3 = round(time.monotonic() - t0, 2)
        p3 = base / "opener" / "wine" / "jq-windows-amd64" / "prefix"
        t0_2 = time.monotonic()
        r3_2 = opener.open(str(jq_path))
        dt3_2 = round(time.monotonic() - t0_2, 2)
        res["portable"] = {{
            "downloaded": True,
            "sha256_ok": True,
            "ok": bool(r3.ok),
            "second_ok": bool(r3_2.ok),
            "strategy": r3.strategy,
            "space_mode": (r3.details.get("settings") or {{}}).get("space_mode"),
            "reply": r3.reply,
            "time_s": dt3,
            "second_time_s": dt3_2,
            "prefix_exists": p3.exists(),
            "prefix_mb": dir_mb(p3),
            "no_raw_error": "traceback" not in (r3.reply or "").lower(),
        }}
    else:
        res["portable"] = {{"downloaded": True, "sha256_ok": False, "got": digest}}
except Exception as exc:
    res["portable"] = {{"downloaded": False, "error": str(exc)}}

entries = journal.read_entries()
wine_journal = [e.get("description") for e in entries if "wine" in json.dumps(e).lower() or "prefix" in json.dumps(e).lower() or "windows compatibility" in json.dumps(e).lower()]
res["journal_wine"] = wine_journal

portable_ok = (not res["portable"].get("downloaded")) or bool(
    res["portable"].get("sha256_ok") and res["portable"].get("ok") and res["portable"].get("strategy") == "wine" and res["portable"].get("prefix_exists")
)
{_u125_wine_spaces_guest_snippet()}

{_u126_after_snippet()}
res["u124_real_wine_ok"] = bool(
    res["console"].get("ok")
    and res["console"].get("strategy") == "wine"
    and res["console"].get("prefix_exists")
    and res["console"].get("output_captured")
    and res["console"].get("no_raw_error")
    and res["gui"].get("ok")
    and res["gui"].get("strategy") == "wine"
    and res["gui"].get("prefix_exists")
    and res["gui"].get("window_appeared")
    and res["gui"].get("no_raw_error")
    and len(wine_journal) >= 2
    and portable_ok
)
print("__U124_JSON_" + "START__" + json.dumps(res) + "__U124_JSON_" + "END__")
"""

    b64 = base64.b64encode(guest_py.encode("utf-8")).decode("ascii")
    sc.send(": > /tmp/u124_probe.py.b64\n")
    for i in range(0, len(b64), 1024):
        sc.send(f"printf '%s' '{b64[i : i + 1024]}' >> /tmp/u124_probe.py.b64\n")
    addon_env, httpd = _u126_start_addon_server()
    sc.send("base64 -d /tmp/u124_probe.py.b64 > /tmp/u124_probe.py && rm -f /tmp/u124_probe.py.b64 && " + addon_env + "PYTHONPATH=/opt/sios/src python3 /tmp/u124_probe.py; echo '__U124_PROBE''_DONE__'\n")
    raw_out = sc.read_until(["__U124_PROBE_DONE__"], timeout=2400)
    if httpd is not None:
        httpd.shutdown()
    m = re.search(r"__U124_JSON_START__(.*?)__U124_JSON_END__", raw_out, re.S)
    if not m:
        out["u124_wine_details"] = {"error": "no_json_marker", "tail": raw_out[-800:]}
        return out
    parsed = json.loads(m.group(1))
    out["u124_real_offline_ok"] = bool(parsed.get("u124_real_offline_ok"))
    out["u124_real_wine_ok"] = bool(parsed.get("u124_real_wine_ok"))
    out["u125_wine_spaces_ok"] = bool(parsed.get("u125_wine_spaces_ok"))
    out["u126_first_windows_app_ok"] = bool(parsed.get("u126_first_windows_app_ok"))
    out["u124_wine_details"] = parsed
    return out


def _u100_global_htt_sendkey_and_modes_probe(
    sc: SerialClient, mon: Path, workdir: Path
) -> dict[str, Any]:
    """Prove real QEMU sendkey RightAlt hold-to-talk (press->overlay, release->idle, disabled->no-op) & Talk/Manual UI transitions."""
    mon_cmd(str(mon), "sendkey esc", wait=0.8)
    prep_cmd = (
        _visible_wayland_display_setup()
        + "PYTHONPATH=/opt/sios/src python3 -c \"from sios.voice.config import load_voice_settings, save_voice_settings; "
        "c = load_voice_settings(); c.global_hold_to_talk_enabled = True; c.global_hold_to_talk_key = 'RightAlt'; save_voice_settings(c)\"; "
        "rm -f /run/user/$(id -u)/sios-htt-state.json /run/user/$(id -u)/sios-summon; "
        "nohup foot -T HttBase >/tmp/foot-u100.log 2>&1 & "
        "sleep 2.5; echo '__U100_HTT''_PREP__'\n"
    )
    sc.send(prep_cmd)
    sc.read_until(["__U100_HTT_PREP__"], timeout=30)

    mon_cmd(str(mon), "sendkey alt_r 3500", wait=0.7)
    sc.send("cat /run/user/$(id -u)/sios-htt-state.json 2>/dev/null || echo '{}'; echo '__U100_HELD''_END__'\n")
    held_out = sc.read_until(["__U100_HELD_END__"], timeout=15)
    held_state: dict[str, Any] = {}
    for ln in held_out.splitlines():
        if ln.strip().startswith("{") and ln.strip().endswith("}"):
            try:
                held_state = json.loads(ln.strip())
            except json.JSONDecodeError:
                pass

    held_png = workdir / "u100_htt_held.png"
    _capture_desktop_screenshot(mon, workdir, held_png)
    held_overlay_vis, held_light = _overlay_card_visible(held_png)

    time.sleep(1.0)
    sc.send("cat /run/user/$(id -u)/sios-htt-state.json 2>/dev/null || echo '{}'; echo '__U100_REL''_END__'\n")
    rel_out = sc.read_until(["__U100_REL_END__"], timeout=15)
    rel_state: dict[str, Any] = {}
    for ln in rel_out.splitlines():
        if ln.strip().startswith("{") and ln.strip().endswith("}"):
            try:
                rel_state = json.loads(ln.strip())
            except json.JSONDecodeError:
                pass

    mon_cmd(str(mon), "sendkey esc", wait=1.0)
    dis_cmd = (
        "PYTHONPATH=/opt/sios/src python3 -c \"from sios.voice.config import load_voice_settings, save_voice_settings; "
        "c = load_voice_settings(); c.global_hold_to_talk_enabled = False; save_voice_settings(c)\"; "
        "rm -f /run/user/$(id -u)/sios-htt-state.json /run/user/$(id -u)/sios-summon; "
        "sleep 0.5; echo '__U100_DIS''_READY__'\n"
    )
    sc.send(dis_cmd)
    sc.read_until(["__U100_DIS_READY__"], timeout=20)

    mon_cmd(str(mon), "sendkey alt_r 600", wait=1.6)
    dis_png = workdir / "u100_htt_disabled.png"
    _capture_desktop_screenshot(mon, workdir, dis_png)
    dis_overlay_vis, dis_light = _overlay_card_visible(dis_png)

    sc.send("cat /run/user/$(id -u)/sios-htt-state.json 2>/dev/null || echo '{}'; echo '__U100_DIS''_END__'\n")
    dis_out = sc.read_until(["__U100_DIS_END__"], timeout=15)
    dis_state: dict[str, Any] = {}
    for ln in dis_out.splitlines():
        if ln.strip().startswith("{") and ln.strip().endswith("}"):
            try:
                dis_state = json.loads(ln.strip())
            except json.JSONDecodeError:
                pass

    cleanup_cmd = (
        "PYTHONPATH=/opt/sios/src python3 -c \"from sios.voice.config import load_voice_settings, save_voice_settings; "
        "c = load_voice_settings(); c.global_hold_to_talk_enabled = True; save_voice_settings(c)\"; "
        "pkill -x foot 2>/dev/null || true; "
        "printf 'manual\n' > /tmp/sios-ui-screen; sleep 2; M_DONE=$(cat /tmp/sios-ui-screen-done 2>/dev/null || true); "
        "printf 'home\n' > /tmp/sios-ui-screen; sleep 2; H_DONE=$(cat /tmp/sios-ui-screen-done 2>/dev/null || true); "
        "echo UI_TRANSITIONS=$M_DONE:$H_DONE; echo '__U100_CLEAN''_DONE__'\n"
    )
    sc.send(cleanup_cmd)
    clean_out = sc.read_until(["__U100_CLEAN_DONE__"], timeout=30)
    ui_transitions_ok = "UI_TRANSITIONS=manual:home" in clean_out

    press_ok = bool(
        held_state.get("event") == "htt_press"
        and held_state.get("acted") is True
        and held_state.get("htt_enabled") is True
        and held_state.get("overlay_open") is True
        and held_state.get("listening") is True
        and held_overlay_vis
    )
    release_ok = bool(
        rel_state.get("event") == "htt_release"
        and rel_state.get("acted") is True
        and rel_state.get("listening") is False
        and rel_state.get("htt_state") == "idle"
    )
    disabled_noop_ok = bool(
        (not dis_overlay_vis)
        and (dis_state.get("acted") in (False, None))
        and (dis_state.get("overlay_open") in (False, None))
        and (dis_state.get("htt_enabled") in (False, None))
    )
    print(
        f"u100 global HTT sendkey probe: press_ok={press_ok} (held_vis={held_overlay_vis}, light={held_light}, state={held_state}) "
        f"release_ok={release_ok} (state={rel_state}) disabled_noop_ok={disabled_noop_ok} "
        f"(dis_vis={dis_overlay_vis}, light={dis_light}, state={dis_state}) ui_transitions_ok={ui_transitions_ok}",
        flush=True,
    )
    return {
        "u100_htt_press_ok": press_ok,
        "u100_htt_release_ok": release_ok,
        "u100_htt_disabled_noop_ok": disabled_noop_ok,
        "u100_global_htt_sendkey_ok": bool(press_ok and release_ok and disabled_noop_ok),
        "u100_ui_transitions_ok": ui_transitions_ok,
    }


def run_installed_boot_phase(
    *,
    disk: Path,
    workdir: Path,
    password: str,
    screenshot: Path | None,
    home_screenshot: Path | None = None,
    overlay_screenshot: Path | None = None,
    overlay_over_app_screenshot: Path | None = None,
    manual_1024_screenshot: Path | None = None,
    memory_mb: int,
    cpus: int,
    boot_timeout: int,
) -> dict[str, Any]:
    """Phase 4: boot ONLY from installed disk, verify OS, protected core, Audit 5 security/NLU, desktop."""
    mon = workdir / "installed-mon.sock"
    ser = workdir / "installed-ser.sock"
    for sock in (mon, ser):
        sock.unlink(missing_ok=True)

    cmd = qemu_base_args(mon, ser, memory_mb=memory_mb, cpus=cpus) + [
        "-drive", f"file={disk},format=qcow2,if=virtio",
        "-boot", "c",
    ]
    qemu = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        wait_for_sock(mon)
        wait_for_sock(ser)
        sc = SerialClient(str(ser))
        boot_out = sc.read_until(["sios login:"], timeout=float(boot_timeout))
        if "sios login:" not in boot_out:
            raise RuntimeError("Installed disk did not reach login prompt on ttyS0")

        time.sleep(6)
        send_text_mon(str(mon), f"{password}\n")
        time.sleep(1.5)
        send_text_mon(str(mon), f"{password}\n")
        time.sleep(5)
        login_ttyS0(sc, mon, password)

        desktop_started = False
        for _ in range(9):
            sc.send("ps aux | grep -E 'labwc|sios ui|sios-session' | grep -v grep; echo '__PS''_DONE__'\n")
            ps_out = sc.read_until(["__PS_DONE__"], timeout=15)
            if ("labwc" in ps_out) and ("sios ui" in ps_out or "sios-session" in ps_out):
                desktop_started = True
                time.sleep(5)
                break
            time.sleep(5)

        verify_cmds = (
            "echo '=== HOME_OWNERSHIP ==='; stat -c '%U:%G %a %n' /home/sios; "
            "echo '=== IP_ADDR ==='; ip -4 addr show; "
            "echo '=== NM_STATUS ==='; systemctl is-active NetworkManager; "
            "echo '=== LIVE_MARKER ==='; test ! -f /etc/sios-live-iso && echo LIVE_MARKER_REMOVED || echo LIVE_MARKER_PRESENT; "
            f"echo '=== INSTALL_DISK_REFUSAL ==='; printf '%s\\n' '{password}' | sudo -S /usr/local/libexec/sios-priv-helper install-disk --choice replace --target-disk /dev/vda --dry-run 2>&1; echo INSTALL_DISK_RC=$?; "
            "echo '__VER''IFY_DONE__'\n"
        )
        sc.send(verify_cmds)
        v_out = sc.read_until(["__VERIFY_DONE__"], timeout=45)

        features = _run_installed_feature_checks(sc)

        screenshot_saved = ""
        screenshot_bytes = 0
        if screenshot is not None:
            screenshot_saved, screenshot_bytes = _capture_desktop_screenshot(mon, workdir, screenshot)

        home_screenshot_saved = ""
        home_screenshot_bytes = 0
        if home_screenshot is not None:
            home_screenshot_saved, home_screenshot_bytes = _advance_past_welcome_to_home(
                sc, mon, workdir, home_screenshot
            )

        overlay_summon_ok = False
        overlay_screenshot_saved = ""
        overlay_screenshot_bytes = 0
        if overlay_screenshot is not None or home_screenshot is not None:
            overlay_summon_ok, overlay_screenshot_saved, overlay_screenshot_bytes = _summon_overlay_and_capture(
                sc, mon, workdir, overlay_screenshot
            )
            features["u90_overlay_summon_ok"] = bool(overlay_summon_ok)
            features["u90_overlay_screenshot_bytes"] = int(overlay_screenshot_bytes)
            features["u90_u91_overlay_ok"] = bool(
                features.get("u90_u91_overlay_core_ok")
                and overlay_summon_ok
                and (overlay_screenshot is None or overlay_screenshot_bytes > 8000)
            )
        else:
            features["u90_u91_overlay_ok"] = bool(features.get("u90_u91_overlay_core_ok"))

        over_app_ok = False
        over_app_saved = ""
        over_app_bytes = 0
        if overlay_over_app_screenshot is not None:
            over_app_ok, over_app_saved, over_app_bytes = _summon_overlay_over_app_via_sendkey(
                sc, mon, workdir, overlay_over_app_screenshot
            )
            features["u92_sendkey_over_app_ok"] = bool(over_app_ok)
            features["u92_over_app_screenshot_bytes"] = int(over_app_bytes)
            features["u92_voice_overlay_ok"] = bool(
                features.get("u92_voice_overlay_core_ok") and over_app_ok and over_app_bytes > 8000
            )
            features["u93_floating_overlay_ok"] = bool(over_app_ok and over_app_bytes > 8000)
        else:
            features["u92_voice_overlay_ok"] = bool(features.get("u92_voice_overlay_core_ok"))
            features["u93_floating_overlay_ok"] = False
            features["u93_floating_overlay_skipped"] = True

        u100_htt_res = _u100_global_htt_sendkey_and_modes_probe(sc, mon, workdir)
        features.update(u100_htt_res)

        u124_res = _u124_real_wine_and_offline_probe(sc, workdir)
        features.update(u124_res)

        manual_1024_ok = False
        manual_1024_saved = ""
        manual_1024_bytes = 0
        if manual_1024_screenshot is not None:
            manual_1024_ok, manual_1024_saved, manual_1024_bytes = _capture_manual_1024_in_guest(
                sc, mon, workdir, manual_1024_screenshot
            )
            features["u92_manual_1024_resized"] = bool(manual_1024_ok)
            features["u92_manual_1024_bytes"] = int(manual_1024_bytes)

        sc.close()
        mon_cmd(str(mon), "quit")

        return {
            "home_ownership_ok": "sios:sios 700 /home/sios" in v_out,
            "network_manager_active": any(ln.strip() == "active" for ln in v_out.split("=== NM_STATUS ===")[-1].splitlines()[:3]),
            "live_marker_removed": "LIVE_MARKER_REMOVED" in v_out,
            "install_disk_refused": "INSTALL_DISK_RC=0" not in v_out and "INSTALL_DISK_RC=" in v_out,
            "desktop_started": desktop_started,
            "screenshot": screenshot_saved,
            "screenshot_bytes": screenshot_bytes,
            "home_screenshot": home_screenshot_saved,
            "home_screenshot_bytes": home_screenshot_bytes,
            "overlay_screenshot": overlay_screenshot_saved,
            "overlay_screenshot_bytes": overlay_screenshot_bytes,
            "overlay_over_app_screenshot": over_app_saved,
            "overlay_over_app_screenshot_bytes": over_app_bytes,
            "manual_1024_screenshot": manual_1024_saved,
            "manual_1024_screenshot_bytes": manual_1024_bytes,
            "features": features,
        }
    finally:
        try:
            qemu.wait(timeout=15)
        except subprocess.TimeoutExpired:
            qemu.kill()


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Automated QEMU live-ISO install-to-desktop proof for SiOS.")
    p.add_argument("--iso", required=True, type=Path, help="Path to the built SiOS live ISO")
    p.add_argument("--workdir", type=Path, default=None, help="Working directory (default: unique mkdtemp)")
    p.add_argument("--disk", type=Path, default=None, help="Path for installed qcow2 disk (default: workdir/installed.qcow2)")
    p.add_argument("--disk-size", default="50G", help="Virtual disk size, sparse qcow2 (default: 50G)")
    p.add_argument("--password", default="sios1234", help="Ephemeral VM password for the proof run")
    p.add_argument("--screenshot", type=Path, default=None, help="Optional output path for installed desktop PNG")
    p.add_argument("--home-screenshot", type=Path, default=None, help="Optional output path for post-welcome Breath Home PNG")
    p.add_argument("--overlay-screenshot", type=Path, default=None, help="Optional output path for summoned Ask SiOS overlay PNG")
    p.add_argument("--overlay-over-app-screenshot", type=Path, default=None, help="Optional output path for Super+Space overlay raised over foot PNG")
    p.add_argument("--manual-1024-screenshot", type=Path, default=None, help="Optional output path for in-guest 1024x768 Manual bar PNG")
    p.add_argument("--keep-disk", action="store_true", help="Keep the installed qcow2 disk after proof")
    p.add_argument("--memory", type=int, default=2048, help="QEMU RAM in MiB (default: 2048)")
    p.add_argument("--cpus", type=int, default=2, help="QEMU vCPU count (default: 2)")
    p.add_argument("--boot-timeout", type=int, default=300, help="Boot timeout in seconds (default: 300)")
    p.add_argument("--install-timeout", type=int, default=900, help="Install timeout in seconds (default: 900)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if not args.iso.is_file():
        print(f"ERROR: ISO not found: {args.iso}", file=sys.stderr)
        return 2
    for bin_name in ("qemu-system-x86_64", "qemu-img"):
        if not shutil.which(bin_name):
            print(f"ERROR: Required binary not found in PATH: {bin_name}", file=sys.stderr)
            return 2

    created_temp = args.workdir is None
    workdir = args.workdir or Path(tempfile.mkdtemp(prefix="sios-qemu-proof-"))
    workdir.mkdir(parents=True, exist_ok=True)
    disk = args.disk or (workdir / "installed.qcow2")
    try:
        live_res = run_live_install_phase(
            iso=args.iso,
            disk=disk,
            workdir=workdir,
            disk_size=args.disk_size,
            password=args.password,
            memory_mb=args.memory,
            cpus=args.cpus,
            boot_timeout=args.boot_timeout,
            install_timeout=args.install_timeout,
        )
        boot_res = run_installed_boot_phase(
            disk=disk,
            workdir=workdir,
            password=args.password,
            screenshot=args.screenshot,
            home_screenshot=args.home_screenshot,
            overlay_screenshot=args.overlay_screenshot,
            overlay_over_app_screenshot=args.overlay_over_app_screenshot,
            manual_1024_screenshot=args.manual_1024_screenshot,
            memory_mb=args.memory,
            cpus=args.cpus,
            boot_timeout=args.boot_timeout,
        )
        feat = boot_res.get("features") or {}
        all_ok = all([
            live_res["live_nm_active"],
            live_res["live_firewall_unauth_rejected"],
            live_res["install_ok"],
            boot_res["home_ownership_ok"],
            boot_res["network_manager_active"],
            boot_res["live_marker_removed"],
            boot_res["install_disk_refused"],
            boot_res["desktop_started"],
            bool(feat.get("core_healthy")),
            feat.get("core_mismatches") == 0,
            feat.get("core_missing") == 0,
            int(feat.get("rewind_sources") or 0) >= 14,
            bool(feat.get("rewind_ok")),
            bool(feat.get("chain_ok")),
            bool(feat.get("apps_ready_ok")),
            bool(feat.get("app_plan_vlc_ok")),
            bool(feat.get("checkup_ok")),
            bool(feat.get("ssrf_localtest_blocked")),
            bool(feat.get("secret_passwords_blocked")),
            bool(feat.get("nlu_slow_laptop_ok")),
            bool(feat.get("nlu_deleted_essay_ok")),
            feat.get("web_get_status") == 200,
            bool(feat.get("web_get_no_token_leak")),
            bool(feat.get("web_get_no_session_cookie")),
            bool(feat.get("undo_ok")),
            bool(feat.get("preflight_ok")),
            bool(feat.get("mode_status_ok")),
            bool(feat.get("open_any_vlc_native_ok")),
            bool(feat.get("human_error_ok")),
            bool(feat.get("continuity_ok")),
            bool(feat.get("catchup_ok")),
            bool(feat.get("privacy_receipt_ok")),
            bool(feat.get("app_goal_ok")),
            bool(feat.get("model_fit_ok")),
            bool(feat.get("model_bundle_ok")),
            bool(feat.get("migrate_status_ok")),
            bool(feat.get("sentinel_ok")),
            bool(feat.get("native_chat_resume_ok")),
            bool(feat.get("native_chat_app_goal_ok")),
            bool(feat.get("native_chat_mode_ok")),
            bool(feat.get("u82_opener_safety_ok")),
            bool(feat.get("u83_memory_and_llm_ok")),
            bool(feat.get("u84_helper_flow_ok")),
            bool(feat.get("u85_welcome_voice_ok")),
            bool(feat.get("u86_si_ants_borrow_ok")),
            bool(feat.get("u87_signature_features_ok")),
            bool(feat.get("u88_settings_scroll_ok")),
            bool(feat.get("u90_u91_overlay_ok")),
            bool(feat.get("u92_voice_overlay_ok")),
            bool(feat.get("u93_live_wake_ok")),
            bool(feat.get("u94_u96_dialogue_planner_ok")),
            bool(feat.get("u97_field_kit_ok")),
            bool(feat.get("u100_hybrid_clarify_ok")),
            bool(feat.get("u100_modes_ok")),
            bool(feat.get("u100_open_anything_ok")),
            bool(feat.get("u104_first_run_ok")),
            bool(feat.get("u100_global_htt_sendkey_ok")),
            bool(feat.get("u100_ui_transitions_ok")),
            bool(feat.get("u111_jarvis_act_first_ok")),
            bool(feat.get("u115_real_mic_aec_ok")),
            bool(feat.get("u116_web_conversation_ok")),
            bool(feat.get("u117_turn_taking_ok")),
            bool(feat.get("u118_corrections_context_ok")),
            bool(feat.get("u119_context_hardening_ok")),
            bool(feat.get("u121_send_to_people_ok")),
            bool(feat.get("u122_nearby_transfer_ok")),
            bool(feat.get("u123_open_anything_ok")),
            bool(feat.get("u128_weak_pc_ok")),
            bool(feat.get("u124_real_offline_ok")),
            bool(feat.get("u124_real_wine_ok")),
            bool(feat.get("u125_wine_spaces_ok")),
            bool(feat.get("u126_first_windows_app_ok")),
            bool(live_res.get("live_field_kit_ok")),
            bool(feat.get("u93_floating_overlay_ok")) if args.overlay_over_app_screenshot is not None else bool(feat.get("u93_rc_floating_ok")),
        ])
        report = {"ok": all_ok, "live": live_res, "installed": boot_res}
        print(json.dumps(report, indent=2), flush=True)
        return 0 if all_ok else 1
    finally:
        if not args.keep_disk:
            disk.unlink(missing_ok=True)
            if created_temp:
                shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
