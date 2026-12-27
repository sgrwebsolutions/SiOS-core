"""Comprehensive Audit 5 Complete Remediation & Attack Suite (ADR 0133)."""

from __future__ import annotations

import ast
import http.client
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sios.core.chat_router import route_chat_message
from sios.core.file_recovery import (
    extract_recovery_target,
    restore_deleted_file,
)
from sios.core.human_orchestrator import match_clause, run_orchestrated_request
from sios.memory import AdaptiveMemoryStore
from sios.security.guard import check_user_file_access, is_secret_path, validate_safe_url
from sios.security.priv_helper import ALLOWED_OPS, PASSWORD_REQUIRED_OPS, _build_helper_cmd
from sios.ui.web_shell import BreathShellServer

ROOT = Path(__file__).resolve().parents[1]


def _raw_http(
    host: str,
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection(host, port, timeout=15)
    try:
        hdrs = dict(headers or {})
        payload: bytes | None = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
            hdrs["Content-Length"] = str(len(payload))
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_hdrs, data
    finally:
        conn.close()


class TestAudit5SecurityRemediations(unittest.TestCase):
    def test_01_local_web_confirmation_bypass_attack_blocked(self) -> None:
        """Audit 5 #1: local script scraping GET / cannot obtain token or self-approve memory clear."""
        with tempfile.TemporaryDirectory(prefix="sios-a5-web-") as td:
            base = Path(td)
            store = AdaptiveMemoryStore(base_dir=base)
            store.upsert_item("preference", "workspace_style", "Alex prefers a calm ProjectAlpha workspace")
            self.assertGreaterEqual(len(store.list_items()), 1)

            # Default BreathShellServer — NO test approval_verifier injected!
            srv = BreathShellServer(host="127.0.0.1", port=0, base_dir=base)
            h, p = srv.start()
            try:
                # 1. Attacker fetches GET / and tries to scrape any token or cookie
                st_get, hdrs_get, body_get = _raw_http(h, p, "GET", "/", headers={"Host": f"{h}:{p}"})
                self.assertEqual(st_get, 200)
                text_get = body_get.decode("utf-8", errors="replace")
                self.assertNotIn(srv.session_token, text_get)
                self.assertNotIn("sios-token", text_get)
                self.assertNotIn("sios_session=", hdrs_get.get("set-cookie", ""))

                # 2. Attacker tries to challenge & clear memory without token -> 403
                st_ch_unauth, _, _ = _raw_http(
                    h, p, "POST", "/api/confirm/challenge",
                    {"action": "memory_clear", "target": "all", "summary": "Clear all memory"},
                    headers={"Host": f"{h}:{p}", "Origin": f"http://{h}:{p}"},
                )
                self.assertEqual(st_ch_unauth, 403)

                st_clr_unauth, _, _ = _raw_http(
                    h, p, "POST", "/api/memory/clear",
                    {"confirmed": True},
                    headers={"Host": f"{h}:{p}", "Origin": f"http://{h}:{p}"},
                )
                self.assertEqual(st_clr_unauth, 403)

                # 3. Defense-in-depth: even WITH session token, /api/confirm/approve MUST fail closed
                #    headless without an interactive out-of-band GTK4 dialog or TTY!
                auth_hdrs = {
                    "Host": f"{h}:{p}",
                    "Origin": f"http://{h}:{p}",
                    "X-SiOS-Token": srv.session_token,
                }
                st_ch, _, b_ch = _raw_http(
                    h, p, "POST", "/api/confirm/challenge",
                    {"action": "memory_clear", "target": "all", "summary": "Clear all memory"},
                    headers=auth_hdrs,
                )
                self.assertEqual(st_ch, 200)
                cid = json.loads(b_ch)["challenge_id"]

                with mock.patch.dict(os.environ, {"DISPLAY": "", "WAYLAND_DISPLAY": ""}, clear=False):
                    st_ap, _, b_ap = _raw_http(
                        h, p, "POST", "/api/confirm/approve",
                        {"challenge_id": cid},
                        headers={**auth_hdrs, "X-SiOS-Confirm": "1"},
                    )
                self.assertEqual(st_ap, 403, f"Expected 403 fail-closed, got {st_ap}: {b_ap}")
                ap_json = json.loads(b_ap)
                self.assertEqual(ap_json.get("error"), "out_of_band_approval_denied")

                # 4. Verify adaptive memory is STILL intact!
                self.assertGreaterEqual(len(AdaptiveMemoryStore(base_dir=base).list_items()), 1)

                # 5. Verify one-time launch_url() sets HttpOnly cookie ONCE and cannot be replayed
                launch_path = "/" + srv.launch_url().split("/", 3)[3]
                st_l1, h_l1, _ = _raw_http(h, p, "GET", launch_path, headers={"Host": f"{h}:{p}"})
                self.assertEqual(st_l1, 200)
                self.assertIn("sios_session=", h_l1.get("set-cookie", ""))
                self.assertIn("httponly", h_l1.get("set-cookie", "").lower())

                st_l2, h_l2, _ = _raw_http(h, p, "GET", launch_path, headers={"Host": f"{h}:{p}"})
                self.assertEqual(st_l2, 200)
                self.assertNotIn("sios_session=", h_l2.get("set-cookie", ""))

                # 6. Runtime token file must be 0o600
                rt_tok = base / "runtime" / f"web_session_{p}.token"
                self.assertTrue(rt_tok.is_file())
                self.assertEqual(stat.S_IMODE(os.lstat(rt_tok).st_mode), 0o600)
            finally:
                srv.stop()

    def test_02_native_gtk4_approval_dialog_structure_and_headless_fail_closed(self) -> None:
        """Audit 5 #1: approval_dialog.py defines GTK4 modal dialog and fail-closes headless."""
        dlg_path = ROOT / "src/sios/ui/approval_dialog.py"
        src = dlg_path.read_text(encoding="utf-8")
        ast.parse(src, filename=str(dlg_path), feature_version=(3, 10))
        self.assertIn('gi.require_version("Gtk", "4.0")', src)
        self.assertIn("Gtk.ApplicationWindow", src)
        self.assertIn("set_modal(True)", src)

        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        env["DISPLAY"] = ""
        env["WAYLAND_DISPLAY"] = ""
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "sios.ui.approval_dialog",
                "--action",
                "memory_clear",
                "--target",
                "all",
                "--summary",
                "Clear all memory",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 1, "Headless GTK4 dialog must fail closed with exit 1")

    def test_03_firewall_mutations_require_admin_password(self) -> None:
        """Audit 5 #2: kidnet-clear and kidnet-apply require password auth (never NOPASSWD / sudo -n)."""
        for op in ("kidnet-clear", "kidnet-apply"):
            self.assertIn(op, ALLOWED_OPS)
            self.assertIn(op, PASSWORD_REQUIRED_OPS)
            with mock.patch("os.geteuid", return_value=1000):
                cmd = _build_helper_cmd(op)
            self.assertNotIn("-n", cmd, f"{op} must never use passwordless sudo -n: {cmd}")
            self.assertIn(cmd[0], ("pkexec", "sudo"))

        script = (ROOT / "scripts/build_iso.sh").read_text(encoding="utf-8")
        self.assertIn("<allow_active>auth_admin</allow_active>", script)
        nopasswd_lines = [ln for ln in script.splitlines() if "NOPASSWD:" in ln]
        for ln in nopasswd_lines:
            self.assertNotIn("kidnet-clear", ln)
            self.assertNotIn("kidnet-apply", ln)
        pw_lines = [ln for ln in script.splitlines() if "sios ALL=(root) /usr/local/libexec/sios-priv-helper" in ln]
        self.assertTrue(any("kidnet-clear" in ln and "kidnet-apply" in ln for ln in pw_lines))

    def test_04_build_iso_safe_unmount_before_rm(self) -> None:
        """Audit 5 #3: build_iso.sh unmounts reverse-depth via /proc/mounts and refuses rm -rf if mounted."""
        iso_script = ROOT / "scripts/build_iso.sh"
        proc = subprocess.run(["bash", "-n", str(iso_script)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

        src = iso_script.read_text(encoding="utf-8")
        self.assertIn("safe_unmount_tree()", src)
        self.assertIn("/proc/mounts", src)
        self.assertIn("trap cleanup_mounts EXIT INT TERM", src)
        idx_safe = src.index('if ! safe_unmount_tree "$WORK_DIR"; then')
        idx_rm = src.index('rm -rf "$WORK_DIR"')
        self.assertLess(idx_safe, idx_rm, "safe_unmount_tree must run BEFORE rm -rf $WORK_DIR")

    def test_05_ssrf_dns_rebinding_and_cgnat_blocked(self) -> None:
        """Audit 5 #4: localtest.me, loopback/private/link-local/CGNAT IPs, and DNS failures blocked."""
        for bad_url in (
            "http://localtest.me/",
            "https://sub.localtest.me/admin",
            "http://lvh.me:8080/",
            "http://127.0.0.1/",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
            "http://10.0.0.1/",
            "http://192.168.1.1/",
            "http://172.16.0.1/",
            "http://169.254.169.254/latest/meta-data/",
            "http://100.64.0.1/",
        ):
            ok, why = validate_safe_url(bad_url)
            self.assertFalse(ok, f"Expected blocked for {bad_url}, got ok ({why})")

        # DNS resolving to loopback IPv4 or IPv6 must be blocked
        fake_v4 = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]
        with mock.patch("socket.getaddrinfo", return_value=fake_v4):
            ok, _ = validate_safe_url("https://rebind-test.example/")
            self.assertFalse(ok)

        fake_v6 = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 0, 0, 0))]
        with mock.patch("socket.getaddrinfo", return_value=fake_v6):
            ok, _ = validate_safe_url("https://rebind-v6.example/")
            self.assertFalse(ok)

        # DNS resolution failure must fail closed
        with mock.patch("socket.getaddrinfo", side_effect=socket.gaierror("NXDOMAIN")):
            ok, _ = validate_safe_url("https://unresolvable.example/")
            self.assertFalse(ok)

        # Public DNS resolution passes
        fake_pub = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        with mock.patch("socket.getaddrinfo", return_value=fake_pub):
            ok, _ = validate_safe_url("https://example.org/")
            self.assertTrue(ok)

    def test_06_sensitive_filenames_inside_allowed_folders_blocked(self) -> None:
        """Audit 5 #5: ~/Documents/passwords.txt and similar credential files are hard-blocked."""
        with tempfile.TemporaryDirectory(prefix="sios-a5-home-") as td:
            home = Path(td)
            docs = home / "Documents"
            desktop = home / "Desktop"
            docs.mkdir()
            desktop.mkdir()

            sensitive_paths = [
                docs / "passwords.txt",
                docs / "my_password_list.md",
                docs / ".env",
                docs / ".env.local",
                docs / "api_secret.json",
                docs / "recovery_codes.txt",
                docs / "seed_phrase.txt",
                docs / "vault.kdbx",
                docs / "wallet.dat",
                docs / "credentials.csv",
                desktop / "private.pem",
                desktop / "id_ed25519",
            ]
            for sp in sensitive_paths:
                sp.write_text("placeholder", encoding="utf-8")
                blocked, _ = is_secret_path(sp)
                self.assertTrue(blocked, f"is_secret_path must block {sp}")
                allowed, req_conf, _ = check_user_file_access(sp, home_dir=home)
                self.assertFalse(allowed, f"check_user_file_access must block {sp}")
                self.assertFalse(req_conf, f"{sp} must be hard-blocked, not merely prompted")

            normal = docs / "essay.txt"
            normal.write_text("Alex essay for ProjectAlpha", encoding="utf-8")
            allowed, req_conf, _ = check_user_file_access(normal, home_dir=home)
            self.assertTrue(allowed)
            self.assertFalse(req_conf)


class TestAudit5NLUAndDeletedFileUndo(unittest.TestCase):
    def test_07_twenty_plus_everyday_natural_sentences_understood(self) -> None:
        """Audit 5 #6: 20+ everyday phrasings (including exact Audit 5 sentences) route accurately."""
        cases = [
            ("why is my laptop so slow lately", {"live_explainer", "system_health", "os_checkup"}),
            ("I deleted my essay by accident, get it back", {"file_recovery", "file_recovery_preview"}),
            ("oops I accidentally erased my report.pdf, restore it", {"file_recovery", "file_recovery_preview"}),
            ("can you bring back my vacation photos I trashed", {"file_recovery", "file_recovery_preview"}),
            ("undo deleting budget.xlsx please", {"file_recovery", "file_recovery_preview"}),
            ("my computer is lagging and freezing today", {"live_explainer", "system_health"}),
            ("my battery is draining super fast and the fan is loud", {"power_startup"}),
            ("my hard drive is almost full, free up space", {"storage_cleanup", "files_cleanup_preview"}),
            ("is anything spying on me or tracking my data?", {"privacy_receipt"}),
            ("help me focus and block distractions", {"focus_start", "focus_status"}),
            ("back up my files right now", {"personal_backup", "backup_status"}),
            ("something is broken, fix my laptop", {"self_repair"}),
            ("the font is too small and hard to read", {"voice_comfort"}),
            ("can I play Elden Ring on this machine?", {"app_concierge"}),
            ("check my connected usb drive and bluetooth headphones", {"device_helper"}),
            ("find duplicate files taking up space", {"duplicate_scan"}),
            ("go offline and lock down the network", {"trust_center"}),
            ("wifi is broken and there is no internet", {"os_checkup"}),
            ("what did I change recently, undo my last action", {"rewind_timeline", "rewind_restore_preview"}),
            ("read my morning daily brief aloud", {"voice_comfort"}),
        ]
        with tempfile.TemporaryDirectory(prefix="sios-a5-nlu-") as td:
            base = Path(td)
            for sentence, expected in cases:
                cap = match_clause(sentence)
                self.assertIn(cap, expected, f"match_clause({sentence!r}) returned {cap!r}, expected one of {expected}")
                routed = route_chat_message(sentence, base_dir=base)
                self.assertTrue(routed.handled, f"route_chat_message({sentence!r}) was not handled")

    def test_08_end_to_end_delete_to_trash_and_natural_language_recover(self) -> None:
        """Audit 5 #6: end-to-end delete essay -> XDG Trash -> natural-language ask -> confirmed restore."""
        with tempfile.TemporaryDirectory(prefix="sios-a5-undo-") as td:
            home = Path(td) / "home"
            base = Path(td) / "sios_home"
            docs = home / "Documents"
            trash_files = home / ".local" / "share" / "Trash" / "files"
            trash_info = home / ".local" / "share" / "Trash" / "info"
            docs.mkdir(parents=True)
            trash_files.mkdir(parents=True)
            trash_info.mkdir(parents=True)
            base.mkdir(parents=True)

            # Simulate user deleting ~/Documents/my_essay.docx into XDG Trash
            orig_path = docs / "my_essay.docx"
            trashed_file = trash_files / "my_essay.docx"
            trashed_file.write_text("Final ProjectAlpha essay by Alex.", encoding="utf-8")
            (trash_info / "my_essay.docx.trashinfo").write_text(
                f"[Trash Info]\nPath={orig_path}\nDeletionDate=2026-12-27T20:00:00\n",
                encoding="utf-8",
            )
            self.assertFalse(orig_path.exists())

            # Target extraction works on varied phrasing
            self.assertEqual(extract_recovery_target("I deleted my essay by accident, get it back"), "essay")

            # Natural-language orchestrator finds and previews WITHOUT mutating
            orch = run_orchestrated_request(
                "I deleted my essay by accident, get it back",
                execute_readonly=True,
                sios_home=base,
                home_dir=home,
            )
            self.assertTrue(orch["ok"])
            self.assertEqual(orch["steps"][0]["capability"], "file_recovery")
            step_data = orch["steps"][0]["data"]
            self.assertEqual(step_data["top_match"]["filename"], "my_essay.docx")
            self.assertTrue(step_data["confirm_token"].startswith("frec-"))
            self.assertFalse(orig_path.exists(), "Preview must not mutate filesystem")

            # Confirmed restore brings the file back cleanly
            restored = restore_deleted_file(
                step_data["confirm_token"],
                home_dir=home,
                base_dir=base,
            )
            self.assertTrue(restored["ok"], restored)
            self.assertTrue(orig_path.is_file())
            self.assertEqual(orig_path.read_text(encoding="utf-8"), "Final ProjectAlpha essay by Alex.")

            # Single-use token cannot be replayed
            replay = restore_deleted_file(step_data["confirm_token"], home_dir=home, base_dir=base)
            self.assertFalse(replay["ok"])

    def test_09_linux_app_installer_and_uninstaller(self) -> None:
        """Audit 5 #8: zero-root reversible Linux app installer & uninstaller."""
        inst = ROOT / "scripts/install_linux_app.sh"
        uninst = ROOT / "scripts/uninstall_linux_app.sh"
        for sc in (inst, uninst):
            p = subprocess.run(["bash", "-n", str(sc)], capture_output=True, text=True, check=False)
            self.assertEqual(p.returncode, 0, p.stderr)

        with tempfile.TemporaryDirectory(prefix="sios-a5-app-") as td:
            prefix = Path(td) / "prefix"
            dry = subprocess.run(
                ["bash", str(inst), "--dry-run", "--prefix", str(prefix)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertFalse((prefix / "bin/sios-app").exists())

            real = subprocess.run(
                ["bash", str(inst), "--prefix", str(prefix)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(real.returncode, 0, real.stderr)
            launcher = prefix / "bin/sios-app"
            desktop = prefix / "share/applications/sios.desktop"
            self.assertTrue(launcher.is_file())
            self.assertTrue(os.access(launcher, os.X_OK))
            self.assertTrue(desktop.is_file())
            self.assertIn("Name=SiOS", desktop.read_text(encoding="utf-8"))

            rem = subprocess.run(
                ["bash", str(uninst), "--prefix", str(prefix)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(rem.returncode, 0, rem.stderr)
            self.assertFalse(launcher.exists())
            self.assertFalse(desktop.exists())

    def test_10_python310_ast_and_function_size_invariants(self) -> None:
        """All new/modified Audit 5 Python modules parse under Python 3.10 with functions <= 250 lines."""
        files = [
            ROOT / "src/sios/ui/approval_dialog.py",
            ROOT / "src/sios/core/file_recovery.py",
            ROOT / "src/sios/core/nlu_intent.py",
            ROOT / "src/sios/security/guard.py",
            ROOT / "src/sios/security/priv_helper.py",
            ROOT / "src/sios/security/web_confirm.py",
        ]
        for fp in files:
            src = fp.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(fp), feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    span = node.end_lineno - node.lineno + 1
                    self.assertLessEqual(span, 250, f"{fp.name}:{node.name} is {span} lines (> 250)")


if __name__ == "__main__":
    unittest.main()
