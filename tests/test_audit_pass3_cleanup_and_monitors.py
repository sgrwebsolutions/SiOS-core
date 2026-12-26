"""Audit Remediation Pass 3 tests: modularization, zero unused imports, preview-before-doing, kernel network monitor & phone key wipe (ADR 0075)."""

from __future__ import annotations

import ast
import json
import os
import re
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sios.core.preview import PlannedFileOp, apply_preview, build_file_preview
from sios.phone.pairing import PhonePairingManager, b64u_encode
from sios.privacy.kernel_monitor import collect_kernel_network_snapshot, parse_proc_net_table
from sios.privacy.receipt import build_weekly_receipt, export_receipt_html
from sios.security.broker import PermissionBroker

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_SIOS = REPO_ROOT / "src" / "sios"


class TestModularizationAndStaticHygiene(unittest.TestCase):
    def test_ui_app_and_goals_have_no_giant_functions(self) -> None:
        targets = [SRC_SIOS / "ui" / "app.py"] + sorted((SRC_SIOS / "goals").glob("*.py"))
        oversized: list[str] = []
        for path in targets:
            tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    length = (node.end_lineno or node.lineno) - node.lineno + 1
                    if length > 250:
                        oversized.append(f"{path.name}:{node.name} ({length}L)")
        self.assertEqual(oversized, [], f"Giant functions still exceed 250 lines: {oversized}")

    def test_zero_unused_top_level_imports_and_py310_ast(self) -> None:
        unused_found: list[str] = []
        py310_errors: list[str] = []
        for path in sorted(SRC_SIOS.rglob("*.py")):
            src = path.read_text(encoding="utf-8")
            try:
                tree = ast.parse(src, str(path), feature_version=(3, 10))
            except SyntaxError as exc:
                py310_errors.append(f"{path.relative_to(SRC_SIOS)}: {exc}")
                continue
            used: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    used.add(node.id)
                for attr in ("annotation", "returns"):
                    ann = getattr(node, attr, None)
                    if ann is not None:
                        for sub in ast.walk(ann):
                            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                                for tok in re.split(r"[^A-Za-z0-9_]+", sub.value):
                                    if tok:
                                        used.add(tok)
            for node in tree.body:
                if isinstance(node, ast.Assign):
                    for t in node.targets:
                        if isinstance(t, ast.Name) and t.id == "__all__":
                            for elt in ast.walk(node.value):
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                    used.add(elt.value)
            for node in tree.body:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        name = alias.asname or alias.name.split(".")[0]
                        if name not in used:
                            unused_found.append(f"{path.relative_to(SRC_SIOS)}:L{node.lineno}:{name}")
                elif isinstance(node, ast.ImportFrom):
                    if node.module == "__future__" or any(a.name == "*" for a in node.names):
                        continue
                    for alias in node.names:
                        name = alias.asname or alias.name
                        if name not in used:
                            unused_found.append(f"{path.relative_to(SRC_SIOS)}:L{node.lineno}:{name}")
        self.assertEqual(py310_errors, [], f"Python 3.10 syntax incompatibilities: {py310_errors}")
        self.assertEqual(unused_found, [], f"Unused top-level imports remain: {unused_found}")

    def test_hive_shim_marked_deprecated(self) -> None:
        import sios.hive as hive_pkg

        self.assertTrue(getattr(hive_pkg, "DEPRECATED_SHIM", False))


class TestPreviewBeforeDoing(unittest.TestCase):
    def test_preview_computes_exact_diff_without_mutating_disk(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            existing = root / "notes.txt"
            existing.write_text("line1\nline2\n", encoding="utf-8")
            to_del = root / "old.txt"
            to_del.write_text("obsolete\n", encoding="utf-8")
            new_file = root / "created.txt"

            ops = [
                PlannedFileOp("create", str(new_file), new_content="hello Alex\n", reason="Create draft"),
                PlannedFileOp("modify", str(existing), new_content="line1\nline2 updated\n", reason="Edit notes"),
                PlannedFileOp("delete", str(to_del), reason="Remove old file"),
            ]
            prev = build_file_preview(ops, title="ProjectAlpha cleanup", rewind_base_dir=root)

            # Dry-run MUST NOT touch disk
            self.assertFalse(new_file.exists())
            self.assertEqual(existing.read_text(encoding="utf-8"), "line1\nline2\n")
            self.assertTrue(to_del.exists())

            self.assertEqual(prev.files_to_create, [str(new_file)])
            self.assertEqual(prev.files_to_modify, [str(existing)])
            self.assertEqual(prev.files_to_delete, [str(to_del)])
            self.assertEqual(prev.risk_level, "high")
            self.assertTrue(prev.requires_confirmation)
            self.assertIn("-line2", prev.entries[1].unified_diff)
            self.assertIn("+line2 updated", prev.entries[1].unified_diff)
            self.assertIn("Preview: ProjectAlpha cleanup", prev.format_text())

            # Fail-closed: no confirm & no broker -> denied, zero mutation
            denied_no_cb = apply_preview(prev, ops, create_rewind_point=False)
            self.assertFalse(denied_no_cb.ok)
            self.assertFalse(denied_no_cb.confirmed)
            self.assertFalse(new_file.exists())

            # Declined via PermissionBroker -> denied, zero mutation
            broker_deny = PermissionBroker(confirm=lambda _p: False)
            denied_broker = apply_preview(prev, ops, broker=broker_deny, create_rewind_point=False)
            self.assertFalse(denied_broker.ok)
            self.assertFalse(denied_broker.confirmed)
            self.assertTrue(to_del.exists())

            # Approved via PermissionBroker -> applies atomically
            broker_allow = PermissionBroker(confirm=lambda _p: True)
            applied = apply_preview(
                prev,
                ops,
                broker=broker_allow,
                create_rewind_point=True,
                rewind_base_dir=root,
            )
            self.assertTrue(applied.ok, applied.errors)
            self.assertTrue(applied.confirmed)
            self.assertEqual(applied.applied_count, 3)
            self.assertEqual(new_file.read_text(encoding="utf-8"), "hello Alex\n")
            self.assertEqual(existing.read_text(encoding="utf-8"), "line1\nline2 updated\n")
            self.assertFalse(to_del.exists())


class TestKernelNetworkPrivacyMonitor(unittest.TestCase):
    def test_detects_live_loopback_listener_in_real_proc_net_tcp(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            port = srv.getsockname()[1]
            snap = collect_kernel_network_snapshot()
            self.assertTrue(snap.proc_readable)
            self.assertIn("tcp", snap.tables_read)
            matched = [
                row
                for row in snap.listening_sockets
                if row["proto"] == "tcp" and row["local_ip"] == "127.0.0.1" and row["local_port"] == port
            ]
            self.assertEqual(len(matched), 1, f"Expected live listener on 127.0.0.1:{port}")
            self.assertEqual(matched[0]["pid"], os.getpid())
        finally:
            srv.close()

    def test_synthetic_proc_tables_loopback_clean_vs_non_loopback_outbound(self) -> None:
        header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        # 127.0.0.1:8080 (0100007F:1F90) LISTEN (0A)
        listen_row = "   0: 0100007F:1F90 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 12345 1 0 100 0 0 10 0\n"
        # 10.0.0.5:50000 -> 93.184.216.34:443 (22D8B85D:01BB) ESTABLISHED (01)
        remote_row = "   1: 0500000A:C350 22D8B85D:01BB 01 00000000:00000000 00:00000000 00000000  1000        0 67890 1 0 100 0 0 10 0\n"

        with tempfile.TemporaryDirectory() as td:
            proc_root = Path(td)
            net_dir = proc_root / "net"
            net_dir.mkdir(parents=True)
            (net_dir / "tcp").write_text(header + listen_row, encoding="utf-8")
            (net_dir / "udp").write_text(header, encoding="utf-8")

            clean = collect_kernel_network_snapshot(proc_root=proc_root, attribute_pids=False)
            self.assertTrue(clean.proc_readable)
            self.assertFalse(clean.has_non_loopback_outbound)
            self.assertTrue(clean.local_mode_clean)
            self.assertEqual(clean.loopback_listeners_count, 1)

            # Now add an active non-loopback outbound TCP connection
            (net_dir / "tcp").write_text(header + listen_row + remote_row, encoding="utf-8")
            dirty = collect_kernel_network_snapshot(proc_root=proc_root, attribute_pids=False)
            self.assertTrue(dirty.has_non_loopback_outbound)
            self.assertFalse(dirty.local_mode_clean)
            self.assertEqual(len(dirty.active_outbound_remote), 1)
            self.assertEqual(dirty.active_outbound_remote[0]["remote_ip"], "93.184.216.34")
            self.assertEqual(dirty.active_outbound_remote[0]["remote_port"], 443)

            # Verify Weekly Privacy Receipt embeds the live kernel_network section & HTML
            rec_dir = proc_root / "sios_home"
            receipt = build_weekly_receipt(base_dir=rec_dir, kernel_proc_root=proc_root)
            kn = receipt["payload"]["kernel_network"]
            self.assertTrue(kn["proc_readable"])
            self.assertTrue(kn["has_non_loopback_outbound"])
            self.assertFalse(kn["local_mode_clean"])
            html_out = export_receipt_html(receipt)
            self.assertIn("Kernel Network Monitor", html_out)
            self.assertIn("93.184.216.34:443", html_out)

    def test_ipv6_loopback_parsing(self) -> None:
        header = "  sl  local_address                         remote_address                        st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        # ::1 port 8765 (223D) LISTEN
        v6_listen = "   0: 00000000000000000000000001000000:223D 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000 1000 0 99999\n"
        rows = parse_proc_net_table(header + v6_listen, proto="tcp6", ipv6=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].local_ip, "::1")
        self.assertEqual(rows[0].local_port, 8765)
        self.assertEqual(rows[0].state, "LISTEN")


class TestLegacyPhoneKeyZeroOverwrite(unittest.TestCase):
    def test_migrated_legacy_plaintext_phone_keys_are_zero_overwritten_before_unlink(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "phone"
            base.mkdir(parents=True)
            legacy_x25519 = base / "pc_x25519.json"
            raw_priv = os.urandom(32)
            legacy_x25519.write_text(
                json.dumps({"priv_b64": b64u_encode(raw_priv), "pub_b64": b64u_encode(raw_priv)}),
                encoding="utf-8",
            )
            wiped_paths: list[Path] = []
            orig_unlink = Path.unlink

            def spy_unlink(self_path: Path, *args, **kwargs):
                if self_path == legacy_x25519 and self_path.is_file():
                    content = self_path.read_bytes()
                    # Verify file was zero-overwritten BEFORE unlink
                    self.assertTrue(all(b == 0 for b in content), "Legacy phone key was not zero-overwritten before unlink!")
                    wiped_paths.append(self_path)
                return orig_unlink(self_path, *args, **kwargs)

            with mock.patch.object(Path, "unlink", spy_unlink):
                mgr = PhonePairingManager(base_dir=base)
            self.assertEqual(mgr.pc_x25519_pub_b64, b64u_encode(mgr._pc_pub_raw))
            self.assertFalse(legacy_x25519.exists())
            self.assertIn(legacy_x25519, wiped_paths)


if __name__ == "__main__":
    unittest.main()
