from __future__ import annotations

import ast
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sios.ants.signing import load_or_create
from sios.phone.pairing import render_qr_svg
from sios.phone.qr import _VERSION_SPEC, encode_qr_matrix, rs_verify
from sios.privacy.receipt import build_weekly_receipt
from sios.security.key_sealing import KeySealManager, key_sealing_receipt_section
from sios.ui.web_shell import BreathShellBridge

REPO_ROOT = Path(__file__).resolve().parents[1]


def _build_func_mask(ver: int) -> list[list[bool]]:
    n = 17 + 4 * ver
    fn = [[False] * n for _ in range(n)]
    for rr, cc in ((0, 0), (0, n - 7), (n - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = rr + dr, cc + dc
                if 0 <= r < n and 0 <= c < n:
                    fn[r][c] = True
    for i in range(8, n - 8):
        fn[6][i] = fn[i][6] = True
    fn[4 * ver + 9][8] = True
    centers = _VERSION_SPEC[ver][7]
    for r in centers:
        for c in centers:
            if (r < 9 and c < 9) or (r < 9 and c > n - 10) or (r > n - 10 and c < 9):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    fn[r + dr][c + dc] = True
    for i in range(9):
        fn[8][i] = fn[i][8] = True
    for i in range(8):
        fn[8][n - 1 - i] = fn[n - 1 - i][8] = True
    if ver >= 7:
        for i in range(6):
            for j in range(3):
                fn[i][n - 11 + j] = fn[n - 11 + j][i] = True
    return fn


def _decode_qr_byte_mode(matrix: list[list[bool]]) -> tuple[int, bool, bytes]:
    n = len(matrix)
    ver = (n - 17) // 4
    fmt_bits = 0
    coords = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8), (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
    for i, (r, c) in enumerate(coords):
        if matrix[r][c]:
            fmt_bits |= 1 << (14 - i)
    mask_id = ((fmt_bits ^ 0x5412) >> 10) & 0x7
    def mask_fn(r: int, c: int) -> bool:
        return [(r + c) % 2 == 0, r % 2 == 0, c % 3 == 0, (r + c) % 3 == 0, ((r // 2) + (c // 3)) % 2 == 0, ((r * c) % 2) + ((r * c) % 3) == 0, (((r * c) % 2) + ((r * c) % 3)) % 2 == 0, (((r + c) % 2) + ((r * c) % 3)) % 2 == 0][mask_id]
    fn = _build_func_mask(ver)
    bits: list[int] = []
    col, up = n - 1, True
    while col > 0:
        if col == 6:
            col -= 1
        for r in (range(n - 1, -1, -1) if up else range(n)):
            for c in (col, col - 1):
                if not fn[r][c]:
                    bits.append(1 if (matrix[r][c] ^ mask_fn(r, c)) else 0)
        col -= 2
        up = not up
    cws = [sum(bits[i * 8 + j] << (7 - j) for j in range(8)) for i in range(len(bits) // 8)]
    _, _, ec_len, g1_b, g1_d, g2_b, g2_d, _ = _VERSION_SPEC[ver]
    nb = g1_b + g2_b
    sizes = [g1_d] * g1_b + [g2_d] * g2_b
    blocks_d: list[list[int]] = [[] for _ in range(nb)]
    blocks_e: list[list[int]] = [[] for _ in range(nb)]
    idx = 0
    for col_i in range(max(sizes)):
        for b in range(nb):
            if col_i < sizes[b]:
                blocks_d[b].append(cws[idx]); idx += 1
    for _ in range(ec_len):
        for b in range(nb):
            blocks_e[b].append(cws[idx]); idx += 1
    rs_ok = all(rs_verify(blocks_d[b] + blocks_e[b], ec_len) for b in range(nb))
    data_bits = ''.join(f'{x:08b}' for b in blocks_d for x in b)
    assert data_bits[:4] == '0100'
    count_bits = 8 if ver <= 9 else 16
    length = int(data_bits[4 : 4 + count_bits], 2)
    start = 4 + count_bits
    payload = bytes(int(data_bits[start + i * 8 : start + (i + 1) * 8], 2) for i in range(length))
    return ver, rs_ok, payload


class TestAuditHonestyAndPackaging(unittest.TestCase):
    def test_qr_is_genuine_iso18004_and_decodes_exact_pair_url(self) -> None:
        for url in (
            'http://192.168.1.42:8765/?token=abc123XYZ_pair_token&pc_pub=deadbeef',
            'http://192.168.1.42:8765/pair?p=' + ('A' * 440),
        ):
            mat = encode_qr_matrix(url)
            ver, rs_ok, decoded = _decode_qr_byte_mode(mat)
            self.assertGreaterEqual(ver, 1)
            self.assertTrue(rs_ok)
            self.assertEqual(decoded.decode('utf-8'), url)
            svg = render_qr_svg(url)
            self.assertIn('<svg', svg)
            self.assertIn('<rect', svg)

    def test_key_sealing_receipt_is_honest_on_plaintext_keys(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            ants_dir = home / 'ants'
            ants_dir.mkdir(parents=True, exist_ok=True)
            (ants_dir / 'legacy.key').write_text('PRIVATE-KEY-DATA', encoding='utf-8')
            sec = key_sealing_receipt_section(home)
            self.assertFalse(sec['all_keys_sealed'])
            self.assertEqual(sec['plaintext_keys_remaining'], 1)

            mgr = KeySealManager(home)
            res = mgr.migrate_plaintext_key(ants_dir / 'legacy.key', 'ants_legacy', purpose='ants_node_key')
            self.assertTrue(res['ok'])
            sec2 = key_sealing_receipt_section(home)
            self.assertEqual(sec2['plaintext_keys_remaining'], 0)
            self.assertGreaterEqual(sec2['sealed_keys_count'], 1)
            self.assertTrue(sec2['all_keys_sealed'])

            rec = build_weekly_receipt(home)
            self.assertTrue(rec['payload']['key_sealing']['all_keys_sealed'])
            (home / 'phone').mkdir(exist_ok=True)
            (home / 'phone' / 'relay_token.pem').write_text('RAW', encoding='utf-8')
            rec2 = build_weekly_receipt(home)
            self.assertFalse(rec2['payload']['key_sealing']['all_keys_sealed'])
            self.assertEqual(rec2['payload']['key_sealing']['plaintext_keys_remaining'], 1)

    def test_ants_load_or_create_seals_node_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            key_path = home / 'ants' / 'node_key.json'
            s1 = load_or_create(key_path)
            s2 = load_or_create(key_path)
            self.assertEqual(s1.node_id, s2.node_id)
            self.assertFalse(key_path.exists())
            sec = key_sealing_receipt_section(home)
            self.assertTrue(sec['all_keys_sealed'])
            self.assertEqual(sec['plaintext_keys_remaining'], 0)

    def test_web_shell_has_zero_fake_success_stubs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bridge = BreathShellBridge(base_dir=Path(td))
            st = bridge.toggle_ants(True)
            self.assertEqual(st['peers'], 0)
            self.assertEqual(st['blocks'], 0)
            self.assertNotIn('5 peers', st['status_text'])

            with mock.patch('sios.games.readiness.check_game_readiness', side_effect=RuntimeError('proton missing')):
                gm = bridge.check_game('TestGame')
            self.assertFalse(gm['ok'])
            self.assertFalse(gm['ready'])
            self.assertIn('proton missing', gm['error'])
            self.assertNotIn('Everything is ready', gm['prompt'])

            fake_turn = mock.MagicMock(reply='Real agent response', tools_used=[], backend='mock')
            with mock.patch('sios.agent.Agent.handle', return_value=fake_turn) as m_handle:
                chat_res = bridge.handle_chat('explain quantum tunneling')
            m_handle.assert_called_once()
            self.assertEqual(chat_res['reply'], 'Real agent response')
            self.assertNotIn('Got it', chat_res['reply'])

    def test_cli_path_and_app_first_boot_step_imports(self) -> None:
        import sios.cli as cli_mod
        self.assertTrue(hasattr(cli_mod, 'Path'))
        app_src = (REPO_ROOT / 'src' / 'sios' / 'ui' / 'app.py').read_text(encoding='utf-8')
        idx = app_src.index('def _fb_finish(')
        self.assertIn('from sios.first_boot import FirstBootStep', app_src[idx : idx + 300])

    def test_all_src_files_parse_under_python_3_10(self) -> None:
        errors = []
        for p in sorted((REPO_ROOT / 'src' / 'sios').rglob('*.py')):
            try:
                ast.parse(p.read_text(encoding='utf-8'), filename=str(p), feature_version=(3, 10))
            except SyntaxError as exc:
                errors.append(f'{p}: {exc}')
        self.assertEqual(errors, [])

    def test_portability_license_and_no_tracked_so_binaries(self) -> None:
        self.assertTrue((REPO_ROOT / 'LICENSE').is_file())
        self.assertIn('MIT License', (REPO_ROOT / 'LICENSE').read_text(encoding='utf-8'))
        import re as _re
        pat = _re.compile(r'/workspace' + r'/sios(?:/|["\']|$)')
        bad = []
        for folder in ('src', 'tests'):
            for p in (REPO_ROOT / folder).rglob('*.py'):
                if pat.search(p.read_text(encoding='utf-8', errors='ignore')):
                    bad.append(str(p.relative_to(REPO_ROOT)))
        self.assertEqual(bad, [], f'Hardcoded workspace paths: {bad}')
        tracked = subprocess.check_output(['git', 'ls-files'], cwd=REPO_ROOT, text=True).splitlines()
        self.assertEqual([f for f in tracked if f.endswith('.so')], [])


if __name__ == '__main__':
    unittest.main()
