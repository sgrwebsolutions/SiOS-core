"""Upgrade 77 (ADR 0153) tests: native GTK4 conversation polish, GUI confirmation bridge,
strict mode switching, full-text/speech formatting, honest empty replies, voice continuity,
and band-free Breath glass rendering."""

from __future__ import annotations

import os
import threading
import time
import unittest
from tempfile import TemporaryDirectory

from sios.core.pending_confirm import clear_pending_proposal
from sios.ui.approval_dialog import StaticApprovalVerifier
from sios.ui.native_chat import (
    NativeConfirmBridge,
    detect_mode_switch_intent,
    format_confirm_question,
    handle_native_chat,
    is_high_risk_confirm_prompt,
    prepare_speech_text,
)
from sios.ui.state import UIController, UIScreen


class _FakeTurn:
    def __init__(self, reply: str, tools_used: list[str] | None = None) -> None:
        self.reply = reply
        self.tools_used = tools_used or []
        self.backend = "mock"


class _FakeConfirmAgent:
    def __init__(self, confirm_fn, prompt: str = 'May I write file /tmp/ProjectAlpha.txt?') -> None:
        self._confirm = confirm_fn
        self._prompt = prompt
        self.approved: bool | None = None

    def handle(self, text: str) -> _FakeTurn:
        self.approved = bool(self._confirm(self._prompt))
        if self.approved:
            return _FakeTurn(f"Saved Alex's note for: {text}", tools_used=["write_file"])
        return _FakeTurn("Okay, I will not do that.")


class _EmptyAgent:
    def __init__(self, tools_used: list[str] | None = None) -> None:
        self._tools = tools_used or []

    def handle(self, _text: str) -> _FakeTurn:
        return _FakeTurn("", tools_used=self._tools)


class TestNativeConfirmBridgeU77(unittest.TestCase):
    def test_confirm_bridge_approves_on_yes(self) -> None:
        prompts: list[str] = []
        resolved: list[bool] = []
        bridge = NativeConfirmBridge(
            on_prompt=prompts.append,
            on_resolved=resolved.append,
            timeout_s=5.0,
        )
        outcome: list[bool] = []
        t = threading.Thread(target=lambda: outcome.append(bridge.confirm('May I write file /tmp/note.txt?')))
        t.start()
        deadline = time.monotonic() + 2.0
        while not bridge.has_pending() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(bridge.has_pending())
        self.assertEqual(len(prompts), 1)
        self.assertIn("Yes", prompts[0])
        self.assertTrue(bridge.resolve(True))
        t.join(timeout=2.0)
        self.assertEqual(outcome, [True])
        self.assertEqual(resolved, [True])
        self.assertFalse(bridge.has_pending())

    def test_confirm_bridge_denies_on_no_and_cancel(self) -> None:
        bridge = NativeConfirmBridge(timeout_s=5.0)
        outcome: list[bool] = []
        t = threading.Thread(target=lambda: outcome.append(bridge.confirm('May I write file /tmp/a.txt?')))
        t.start()
        while not bridge.has_pending():
            time.sleep(0.01)
        bridge.cancel_all()
        t.join(timeout=2.0)
        self.assertEqual(outcome, [False])
        self.assertFalse(bridge.has_pending())

    def test_confirm_bridge_fails_closed_on_timeout(self) -> None:
        bridge = NativeConfirmBridge(timeout_s=0.08)
        self.assertFalse(bridge.confirm('May I create /tmp/b.txt?'))
        self.assertFalse(bridge.has_pending())

    def test_high_risk_prompt_uses_out_of_band_approval_verifier(self) -> None:
        prompts: list[str] = []
        verifier_deny = StaticApprovalVerifier(approved=False)
        bridge_deny = NativeConfirmBridge(on_prompt=prompts.append, approval_verifier=verifier_deny)
        self.assertTrue(is_high_risk_confirm_prompt('May I delete /home/alex/important.txt?'))
        self.assertTrue(is_high_risk_confirm_prompt('Warning: untrusted content was read. May I run command?'))
        self.assertFalse(bridge_deny.confirm('May I delete /home/alex/important.txt?'))
        self.assertEqual(len(verifier_deny.calls), 1)
        self.assertEqual(prompts, [])

        verifier_allow = StaticApprovalVerifier(approved=True)
        bridge_allow = NativeConfirmBridge(on_prompt=prompts.append, approval_verifier=verifier_allow)
        self.assertTrue(bridge_allow.confirm('May I delete /home/alex/temp.txt?'))
        self.assertEqual(len(verifier_allow.calls), 1)

    def test_agent_fallback_completes_with_confirm_bridge(self) -> None:
        with TemporaryDirectory(prefix='sios-u77-') as td:
            bridge = NativeConfirmBridge(timeout_s=5.0)
            agent = _FakeConfirmAgent(bridge.confirm)
            res_box: list[dict] = []
            t = threading.Thread(
                target=lambda: res_box.append(
                    handle_native_chat('jot down a unique brainstorm about ProjectAlpha', base_dir=td, agent=agent)
                )
            )
            t.start()
            deadline = time.monotonic() + 2.0
            while not bridge.has_pending() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(bridge.has_pending())
            bridge.resolve(True)
            t.join(timeout=3.0)
            self.assertTrue(res_box[0]['ok'])
            self.assertTrue(agent.approved)
            self.assertIn('ProjectAlpha', res_box[0]['reply'])


class TestModeSwitchingAndFormattingU77(unittest.TestCase):
    def test_strict_mode_switching_allows_file_requests(self) -> None:
        for phrase in (
            'manual mode',
            'switch to manual mode',
            'I wanna use the PC manually',
            'open desktop',
            'mode manuel',
            'ручной режим',
        ):
            self.assertEqual(detect_mode_switch_intent(phrase), 'manual', phrase)
        self.assertEqual(detect_mode_switch_intent('switch to hybrid mode'), 'hybrid')
        self.assertEqual(detect_mode_switch_intent('hybrid mode'), 'hybrid')
        self.assertEqual(detect_mode_switch_intent('back to breath'), 'talk')
        self.assertEqual(detect_mode_switch_intent('talk mode'), 'talk')

        for phrase in (
            'organize my files',
            'find my files about taxes',
            'back up my files right now',
            'show files in Downloads',
            'what is manual mode?',
            'manual mode helper',
            'open desktop.ini',
        ):
            self.assertIsNone(detect_mode_switch_intent(phrase), phrase)

        ctrl = UIController()
        self.assertEqual(ctrl.submit_prompt('organize my files'), 'chat')
        self.assertNotEqual(ctrl.screen, UIScreen.MANUAL)

    def test_organize_my_files_reaches_router(self) -> None:
        with TemporaryDirectory(prefix='sios-u77-files-') as td:
            res = handle_native_chat('organize my files', base_dir=td)
            self.assertNotEqual(res.get('action'), 'switch_manual')
            self.assertNotEqual(res.get('intent'), 'interface_mode_switch')

    def test_empty_agent_reply_is_honest(self) -> None:
        with TemporaryDirectory(prefix='sios-u77-empty-') as td:
            r1 = handle_native_chat('tell me a completely unique riddle about ProjectAlpha', base_dir=td, agent=_EmptyAgent())
            self.assertNotEqual(r1['reply'], 'Done.')
            self.assertIn('nothing was changed', r1['reply'].lower())

            r2 = handle_native_chat(
                'tell me another unique riddle about ProjectAlpha',
                base_dir=td,
                agent=_EmptyAgent(tools_used=['write_file']),
            )
            self.assertNotEqual(r2['reply'], 'Done.')
            self.assertIn('write_file', r2['reply'])

    def test_prepare_speech_text_never_chops_mid_word(self) -> None:
        short = 'Everything is ready for Alex and ProjectAlpha.'
        self.assertEqual(prepare_speech_text(short, max_chars=600), short)

        long_sentences = (
            'First sentence explains the local setup clearly for Alex. '
            'Second sentence gives the exact status of ProjectAlpha without jargon. '
            'Third sentence continues with extra details that go beyond the speech limit easily.'
        )
        spoken = prepare_speech_text(long_sentences, max_chars=140)
        self.assertLessEqual(len(spoken), 140)
        self.assertTrue(spoken.endswith('.'))
        self.assertIn('Second sentence', spoken)

        one_long = ' '.join(['comfortable'] * 40)
        spoken_words = prepare_speech_text(one_long, max_chars=100)
        self.assertLessEqual(len(spoken_words), 100)
        self.assertTrue(spoken_words.endswith('comfortable'))

    def test_voice_input_style_recorded_in_continuity(self) -> None:
        with TemporaryDirectory(prefix='sios-u77-voice-') as td:
            clear_pending_proposal(td)
            res = handle_native_chat(
                'weekly privacy receipt',
                base_dir=td,
                input_style='voice',
            )
            self.assertTrue(res['ok'])
            import json
            from pathlib import Path
            raw_state = json.loads((Path(td) / 'continuity_state.json').read_text(encoding='utf-8'))
            styles = raw_state.get('adaptation', {}).get('input_style', {})
            self.assertGreaterEqual(int(styles.get('voice', 0)), 1, raw_state)

    def test_glass_lite_uses_full_rgba_still_sprite(self) -> None:
        from sios.ui import glasswidget

        still = glasswidget.still_sprite_path('home')
        self.assertIsNotNone(still)
        self.assertEqual(still.name, 'home.png')
        old = os.environ.get('SIOS_GLASS_LITE')
        os.environ['SIOS_GLASS_LITE'] = '1'
        try:
            glasswidget.release_frame_cache()
            loaded = glasswidget._cached_pixbufs('home', glasswidget.frame_files('home'))
            self.assertEqual(len(loaded), 1)
            self.assertTrue(loaded[0].get_has_alpha())
        finally:
            if old is None:
                os.environ.pop('SIOS_GLASS_LITE', None)
            else:
                os.environ['SIOS_GLASS_LITE'] = old
            glasswidget.release_frame_cache()

    def test_format_confirm_question(self) -> None:
        q = format_confirm_question('May I write file /tmp/ProjectAlpha.txt?\n+hello')
        self.assertIn('May I write file /tmp/ProjectAlpha.txt?', q)
        self.assertIn('Yes', q)


if __name__ == '__main__':
    unittest.main()
