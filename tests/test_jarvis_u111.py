"""Upgrade 111 (ADR 0187) tests: Jarvis conversation mode, act-first-offer-undo,
inline EN/FR/RU risk confirmation, and scoped one-time app install permission."""

from __future__ import annotations

import math
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sios.core.chat_router import route_chat_message
from sios.core.pending_confirm import classify_confirmation_reply
from sios.first_boot import FirstBootFlow, HardwareScanResult
from sios.opener.system import RealSystem
from sios.security.priv_helper import (
    ALLOWED_OPS,
    PASSWORD_REQUIRED_OPS,
    is_allowlisted_app_package,
    is_app_install_permission_granted,
    set_app_install_permission,
)
from sios.ui.models_voice_api import get_voice_settings_live, update_voice_settings
from sios.ui.native_chat import is_high_risk_confirm_prompt
from sios.voice.config import VoiceSettings
from sios.voice.pipeline import VoicePipeline
from sios.voice.stt import STTResult
from sios.voice.wake import ListeningState
from sios.helper.detector import SuppressionContext
from tests.helpers import isolate_home


def _speech_pcm(duration_s: float = 0.6, freq_hz: float = 340.0, amp: int = 9000) -> bytes:
    sr = 16000
    n = int(sr * duration_s)
    lead = b"\x00\x00" * int(sr * 0.15)
    body = b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * freq_hz * i / sr))) for i in range(n))
    trail = b"\x00\x00" * int(sr * 0.65)
    return lead + body + trail


def _make_pe(subsystem: int = 2, payload: bytes = b"") -> bytes:
    pe_off = 0x80
    buf = bytearray(0x400 + len(payload))
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, pe_off)
    buf[pe_off : pe_off + 4] = b"PE\x00\x00"
    struct.pack_into("<H", buf, pe_off + 4, 0x8664)
    opt_off = pe_off + 24
    struct.pack_into("<H", buf, opt_off, 0x20B)
    struct.pack_into("<H", buf, opt_off + 68, subsystem)
    if payload:
        buf[0x280 : 0x280 + len(payload)] = payload
    return bytes(buf)


class TestJarvisConversationModeU111(unittest.TestCase):
    def setUp(self) -> None:
        isolate_home()

    def test_conversation_lifecycle_all_tiers_multi_turn_and_bye(self) -> None:
        for tier in ("weak", "mid", "strong"):
            now = [100.0]
            transcripts = iter(["turn volume up", "what time is it", "thanks"])
            spoken: list[str] = []

            def fake_stt(_pcm: bytes) -> STTResult:
                txt = next(transcripts)
                return STTResult(ok=True, engine="mock", model="tiny", text=txt, language="en", language_probability=0.95, latency_s=0.01)

            pipe = VoicePipeline(
                VoiceSettings(enabled=True, conversation_mode_enabled=True, conversation_silence_timeout_s=45.0),
                tier=tier,
                clock=lambda: now[0],
                stt_fn=fake_stt,
                agent_fn=lambda q: f"Handled {q}",
                speak_fn=lambda s: (spoken.append(s) or True),
            )
            turns = pipe.run_conversation_session([_speech_pcm(), _speech_pcm(), _speech_pcm()], trigger="mic_tap")
            self.assertEqual(len(turns), 3, f"tier={tier}")
            self.assertTrue(turns[0].session_active, f"tier={tier} turn 0 stays open")
            self.assertTrue(turns[0].mic_indicator_visible)
            self.assertEqual(turns[0].listening_state, ListeningState.CONVERSATION_ACTIVE.value)
            self.assertTrue(turns[1].session_active, f"tier={tier} turn 1 stays open")
            self.assertFalse(turns[2].session_active, f"tier={tier} closes on thanks/bye")
            self.assertEqual(turns[2].session_close_reason, "user_bye")
            self.assertFalse(pipe.is_conversation_active())

    def test_conversation_barge_in_silence_timeout_and_game_suppression(self) -> None:
        now = [10.0]
        pipe = VoicePipeline(
            VoiceSettings(enabled=True, conversation_mode_enabled=True, conversation_silence_timeout_s=45.0, barge_in_enabled=True),
            tier="weak",
            clock=lambda: now[0],
            stt_fn=lambda _b: STTResult(ok=True, engine="mock", model="tiny", text="open downloads", language="en", language_probability=0.95, latency_s=0.01),
            agent_fn=lambda q: f"Done {q}",
            speak_fn=lambda _s: True,
        )
        # Game suppression blocks starting a conversation
        sup = SuppressionContext(game_running=True)
        st_sup = pipe.start_conversation_session(trigger="mic_tap", suppression=sup)
        self.assertFalse(st_sup["active"])
        self.assertEqual(pipe.state, ListeningState.SUPPRESSED)

        # Normal start + barge-in while synthesizer is speaking
        st = pipe.start_conversation_session(trigger="mic_tap")
        self.assertTrue(st["active"])
        self.assertTrue(st["mic_indicator_visible"])
        with mock.patch.object(type(pipe.synthesizer), "is_speaking", new_callable=mock.PropertyMock, return_value=True), \
             mock.patch.object(pipe.synthesizer, "stop_speaking", return_value=True) as m_stop:
            res = pipe.process_conversation_turn(_speech_pcm())
            self.assertTrue(res.barge_in_triggered)
            self.assertGreaterEqual(res.barge_in_latency_ms, 0.0)
            m_stop.assert_called()

        # 45s silence timeout closes session automatically
        now[0] += 46.0
        self.assertFalse(pipe.is_conversation_active())
        self.assertEqual(pipe.conversation_status()["close_reason"], "silence_timeout")

        # Manual mic tap closes session cleanly
        pipe.start_conversation_session(trigger="mic_tap")
        self.assertTrue(pipe.is_conversation_active())
        ended = pipe.end_conversation_session(reason="user_tap")
        self.assertFalse(ended["active"])
        self.assertEqual(ended["close_reason"], "user_tap")

    def test_first_run_mic_consent_and_app_install_permission(self) -> None:
        scan = HardwareScanResult(
            hardware={"cpu_cores": 2, "ram_mb": 2048, "gpus": []},
            adaptive={"tier": "weak"},
            comfort_tier="weak",
            ai_model="mock",
            ai_model_label="Light",
            stt_engine="faster-whisper",
            stt_model="tiny",
            tts_default_voice="male",
            audio_available=True,
            mic_available=True,
        )
        flow = FirstBootFlow(scan=scan)
        ws = flow.welcome_state()
        self.assertTrue(ws["allow_auto_app_installs"])
        self.assertIn("microphone", ws["mic_consent_prompt"].lower())
        flow.set_mic_consent(True)
        flow.set_allow_auto_app_installs(True)
        flow.apply()
        self.assertTrue(is_app_install_permission_granted())


class TestActFirstAndScopedInstallU111(unittest.TestCase):
    def setUp(self) -> None:
        isolate_home()
        os.environ["SIOS_OPEN"] = "simulate"
        self._tmp = tempfile.TemporaryDirectory(prefix="sios-u111-")
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.base = self.root / "sios_home"
        for sub in ("Downloads", "Documents", "Desktop", "Pictures", "Music", "Videos"):
            (self.home / sub).mkdir(parents=True, exist_ok=True)
        self.base.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        os.environ.pop("SIOS_OPEN", None)
        self._tmp.cleanup()

    def test_reversible_actions_act_first_no_popup(self) -> None:
        # 1. Open Downloads -> no confirmation popup
        r_dl = route_chat_message("open Downloads", base_dir=self.base, home_dir=self.home)
        self.assertTrue(r_dl.handled)
        self.assertFalse(r_dl.data.get("needs_confirmation", False))

        # 2. Volume -> acts immediately and offers undo (fake audio, works without a sound server)
        def audio_runner(cmd: list[str], timeout: float = 1.5) -> tuple[int, str]:
            if cmd[:2] == ["wpctl", "get-volume"]:
                return 0, "Volume: 0.40"
            return 0, ""

        with mock.patch("sios.core.everyday_controls._INJECTED_RUNNER", audio_runner):
            r_vol = route_chat_message("set volume to 60%", base_dir=self.base, home_dir=self.home)
        self.assertTrue(r_vol.handled)
        self.assertFalse(r_vol.data.get("proposed", False))
        self.assertIn("undo", r_vol.reply.lower())

        with mock.patch("sios.core.everyday_controls._INJECTED_RUNNER", lambda cmd, timeout=1.5: (1, "unavailable")):
            r_no_audio = route_chat_message("set volume to 60%", base_dir=self.base, home_dir=self.home)
        self.assertFalse(r_no_audio.data.get("mutated"))
        self.assertNotIn("undo", r_no_audio.reply.lower())

        # 3. Focus shield -> starts immediately without confirmation popup
        r_fs = route_chat_message("turn on focus shield for 15 minutes", base_dir=self.base, home_dir=self.home)
        self.assertTrue(r_fs.handled)
        self.assertEqual(r_fs.intent, "focus_shield_started")
        self.assertTrue(r_fs.data.get("act_first"))
        self.assertIn("undo", r_fs.reply.lower())

        # 4. Open portable-clock.exe -> runs in sandbox with zero confirmation popup
        exe = self.home / "Downloads" / "portable-clock.exe"
        exe.write_bytes(_make_pe(payload=b"portable clock"))
        r_exe = route_chat_message("open portable-clock.exe", base_dir=self.base, home_dir=self.home)
        self.assertTrue(r_exe.handled)
        self.assertEqual(r_exe.intent, "open_anything")
        self.assertFalse(r_exe.data.get("needs_confirmation", False))
        self.assertTrue(r_exe.data.get("ok"))

        # 5. Anti-cheat .exe honesty message still stays
        ac = self.home / "Downloads" / "vanguard-game.exe"
        ac.write_bytes(_make_pe(payload=b"requires vgk.sys Riot Vanguard"))
        r_ac = route_chat_message("open vanguard-game.exe", base_dir=self.base, home_dir=self.home)
        self.assertEqual(r_ac.data.get("strategy"), "unsupported_windows")
        self.assertIn("Next step:", r_ac.reply)

        # 6. Rewind itself -> executes immediately without asking confirmation
        r_rw = route_chat_message("rewind my last change", base_dir=self.base, home_dir=self.home)
        self.assertTrue(r_rw.handled)
        self.assertFalse(r_rw.data.get("proposed", False))

    def test_inline_en_fr_ru_confirm_and_high_risk_filter(self) -> None:
        for yes_phrase in ("yes", "go ahead", "oui", "d'accord", "vas-y", "да", "давай", "подтверждаю"):
            self.assertEqual(classify_confirmation_reply(yes_phrase), "yes", yes_phrase)
        for no_phrase in ("no", "cancel", "non", "annule", "нет", "отмена"):
            self.assertEqual(classify_confirmation_reply(no_phrase), "no", no_phrase)

        # Sandboxed .exe / rewind are NOT modal high-risk prompts
        self.assertFalse(is_high_risk_confirm_prompt("Open portable-clock.exe in Wine sandbox"))
        self.assertFalse(is_high_risk_confirm_prompt("Rewind your last volume change"))
        # Real risks stay high-risk
        self.assertTrue(is_high_risk_confirm_prompt("Permanently delete all files in Documents"))
        self.assertTrue(is_high_risk_confirm_prompt("Format disk partition /dev/sda"))
        self.assertTrue(is_high_risk_confirm_prompt("Reboot the computer now"))

    def test_app_install_permission_granted_revoked_and_polkit_scope(self) -> None:
        self.assertIn("app-install", ALLOWED_OPS)
        for pw_op in ("install-disk", "set-sios-password", "apt-install", "kidnet-clear", "kidnet-apply"):
            self.assertIn(pw_op, PASSWORD_REQUIRED_OPS)
        self.assertTrue(is_allowlisted_app_package("wine"))
        self.assertFalse(is_allowlisted_app_package("evil-arbitrary-pkg"))

        # Granted (default): RealSystem.install("wine") uses narrowly scoped app-install
        set_app_install_permission(True)
        rs = RealSystem()
        with mock.patch.object(rs, "package_installed", return_value=False), \
             mock.patch("os.geteuid", return_value=1000), \
             mock.patch("sios.security.priv_helper.has_priv_helper", return_value=True), \
             mock.patch("sios.security.priv_helper.run_priv_helper") as m_helper:
            m_helper.return_value = mock.Mock(returncode=0, stdout="ok", stderr="")
            ok, msg = rs.install("wine")
            self.assertTrue(ok)
            self.assertEqual(msg, "installed")
            m_helper.assert_called_once_with("app-install", "wine", timeout=1800)

        # Non-allowlisted package falls back to password-required apt-install
        with mock.patch.object(rs, "package_installed", return_value=False), \
             mock.patch("os.geteuid", return_value=1000), \
             mock.patch("sios.security.priv_helper.has_priv_helper", return_value=True), \
             mock.patch("sios.security.priv_helper.run_priv_helper") as m_helper:
            m_helper.return_value = mock.Mock(returncode=0, stdout="ok", stderr="")
            ok, _ = rs.install("some-custom-tool")
            self.assertTrue(ok)
            m_helper.assert_called_once_with("apt-install", "some-custom-tool", timeout=1800)

        # Revoked in Control Center -> fails closed and chat asks inline before installing Wine
        code, res = update_voice_settings(self.base, {"allow_auto_app_installs": False})
        self.assertEqual(code, 200)
        self.assertFalse(res["allow_auto_app_installs"])
        _, live = get_voice_settings_live(self.base)
        self.assertFalse(live["allow_auto_app_installs"])

        set_app_install_permission(False)
        with mock.patch.object(rs, "package_installed", return_value=False), \
             mock.patch("os.geteuid", return_value=1000), \
             mock.patch("sios.security.priv_helper.has_priv_helper", return_value=True):
            ok, msg = rs.install("wine")
            self.assertFalse(ok)
            self.assertIn("Control Center", msg)

        exe = self.home / "Downloads" / "needs-wine.exe"
        exe.write_bytes(_make_pe(payload=b"portable"))
        with mock.patch("shutil.which", return_value=None):
            r_revoked = route_chat_message("open needs-wine.exe", base_dir=self.base, home_dir=self.home)
            self.assertEqual(r_revoked.intent, "open_anything_confirm")
            self.assertTrue(r_revoked.data.get("needs_confirmation"))

        # Verify build_iso.sh has scoped polkit rule & allowlist
        iso_script = (Path(__file__).resolve().parents[1] / "scripts/build_iso.sh").read_text(encoding="utf-8")
        self.assertIn("49-sios-app-install.rules", iso_script)
        self.assertIn("org.sios.priv-helper.app-install", iso_script)
        self.assertIn("app_install_permission_revoked", iso_script)


if __name__ == "__main__":
    unittest.main()
