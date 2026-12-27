"""Tests for Upgrade 56: Plain-English Personal OS Backup & Safe Restore (ADR 0130)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from sios.core.chat_router import route_chat_message
from sios.core.command_palette import search_palette
from sios.core.human_orchestrator import list_capabilities, run_orchestrated_request
from sios.core.personal_backup import (
    ALLOWLISTED_PERSONAL_STORES,
    apply_restore_backup,
    create_backup_bundle,
    list_backups,
    preview_restore_backup,
    undo_restore_backup,
    verify_backup_bundle,
)
from sios.core.rewind_hub import (
    VALID_REWIND_SOURCES,
    apply_rewind_undo,
    list_rewind_timeline,
    request_rewind_undo,
)
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict | None = None,
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    if token is not None:
        headers["X-SiOS-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"raw": raw}
        return exc.code, payload


def _wait_js(expr: str, value_expr: str = "true", timeout_ms: int = 8000) -> str:
    return (
        "new Promise((resolve, reject) => {"
        "  const start = Date.now();"
        "  const tick = () => {"
        f"    try {{ if ({expr}) return resolve({value_expr}); }} catch (e) {{}}"
        f"    if (Date.now() - start > {timeout_ms}) return reject(new Error('timeout waiting for ' + {json.dumps(expr)}));"
        "    setTimeout(tick, 40);"
        "  };"
        "  tick();"
        "})"
    )


class TestPersonalBackup(unittest.TestCase):
    def test_create_list_verify_permissions_exclusions_and_secret_scrubbing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            # Allowlisted store containing secrets that must be scrubbed
            (base / "quick_notes.json").write_text(
                json.dumps(
                    {
                        "notes": [
                            {"id": "n1", "text": "Alex working on ProjectAlpha"},
                            {
                                "id": "n2",
                                "text": "leak ghp_1234567890abcdef and sk-testsecret123456 and Bearer abcdefgh12345 and password=mysecretpass",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            (base / "personal_recipes.json").write_text(
                json.dumps({"recipes": [{"id": "r1", "name": "Morning Brief"}]}),
                encoding="utf-8",
            )
            # Explicitly excluded clipboard vault
            (base / "clipboard_vault.json").write_text(
                json.dumps({"clips": ["super private clipboard secret"]}),
                encoding="utf-8",
            )
            # Symlink store pointing outside SIOS_HOME must be ignored
            outside = Path(td) / "outside.json"
            outside.write_text(json.dumps({"secret": "outside"}), encoding="utf-8")
            (base / "human_habits.json").symlink_to(outside)

            created = create_backup_bundle(label="Before update token=abc123456", sios_home=base)
            self.assertTrue(created["ok"])
            self.assertIn("quick_notes.json", created["stores_included"])
            self.assertIn("personal_recipes.json", created["stores_included"])
            self.assertNotIn("clipboard_vault.json", created["stores_included"])
            self.assertNotIn("human_habits.json", created["stores_included"])
            self.assertGreaterEqual(created["secrets_scrubbed"], 5)

            bpath = Path(created["bundle_path"])
            self.assertEqual(stat.S_IMODE(bpath.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(bpath.parent.stat().st_mode), 0o700)

            raw_text = bpath.read_text(encoding="utf-8")
            for forbidden in (
                "ghp_1234567890abcdef",
                "sk-testsecret123456",
                "abcdefgh12345",
                "mysecretpass",
                "super private clipboard secret",
                "abc123456",
            ):
                self.assertNotIn(forbidden, raw_text)
            self.assertNotIn("clipboard_vault.json", json.loads(raw_text)["stores"])
            self.assertIn("[REDACTED]", raw_text)

            listed = list_backups(sios_home=base)
            self.assertTrue(listed["ok"])
            self.assertEqual(listed["count"], 1)
            self.assertTrue(listed["backups"][0]["verified"])

            ver = verify_backup_bundle(created["bundle_id"], sios_home=base)
            self.assertTrue(ver["ok"])
            self.assertTrue(ver["verified"])
            self.assertEqual(ver["bundle_sha256"], created["bundle_sha256"])

            # Path traversal rejection
            for bad_id in ("../evil", "bak/../../etc/passwd", "foo.json", "", "bak-invalid"):
                bad = verify_backup_bundle(bad_id, sios_home=base)
                self.assertFalse(bad["ok"])
                self.assertFalse(bad["verified"])
                self.assertEqual(bad["error"], "invalid_bundle_id")

            # Tamper detection: modifying 1 byte breaks verification & blocks restore
            tampered = raw_text.replace("ProjectAlpha", "ProjectAlpho", 1)
            self.assertNotEqual(tampered, raw_text)
            bpath.write_text(tampered, encoding="utf-8")

            ver_bad = verify_backup_bundle(created["bundle_id"], sios_home=base)
            self.assertFalse(ver_bad["ok"])
            self.assertFalse(ver_bad["verified"])
            self.assertEqual(ver_bad["error"], "store_checksum_mismatch")

            prev_bad = preview_restore_backup(created["bundle_id"], sios_home=base)
            self.assertFalse(prev_bad["ok"])

    def test_preview_apply_and_undo_restore_exact_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            orig_notes = {"notes": [{"id": "n1", "text": "Original note"}]}
            orig_recipes = {"recipes": [{"id": "r1", "name": "Original recipe"}]}
            (base / "quick_notes.json").write_text(json.dumps(orig_notes), encoding="utf-8")
            (base / "personal_recipes.json").write_text(json.dumps(orig_recipes), encoding="utf-8")

            created = create_backup_bundle(label="Snapshot 1", sios_home=base)
            self.assertTrue(created["ok"])
            bid = created["bundle_id"]

            # Mutate state after backup: edit quick_notes.json and delete personal_recipes.json
            modified_notes = {"notes": [{"id": "n2", "text": "Modified after backup"}]}
            (base / "quick_notes.json").write_text(json.dumps(modified_notes), encoding="utf-8")
            (base / "personal_recipes.json").unlink()

            # Preview issues single-use confirm_token
            prev = preview_restore_backup(bid, sios_home=base)
            self.assertTrue(prev["ok"])
            self.assertIn("quick_notes.json", prev["will_overwrite"])
            self.assertIn("personal_recipes.json", prev["will_create"])
            token = prev["confirm_token"]
            self.assertTrue(bool(token))

            # Missing or wrong confirm_token rejected
            self.assertFalse(apply_restore_backup(bid, confirm_token="", sios_home=base)["ok"])
            self.assertFalse(apply_restore_backup(bid, confirm_token="wrong-token", sios_home=base)["ok"])

            # Valid token succeeds
            applied = apply_restore_backup(bid, confirm_token=token, sios_home=base)
            self.assertTrue(applied["ok"])
            self.assertEqual(json.loads((base / "quick_notes.json").read_text(encoding="utf-8")), orig_notes)
            self.assertEqual(json.loads((base / "personal_recipes.json").read_text(encoding="utf-8")), orig_recipes)
            self.assertEqual(stat.S_IMODE((base / "quick_notes.json").stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE((base / "personal_backup_state.json").stat().st_mode), 0o600)

            # Reused token is rejected
            reused = apply_restore_backup(bid, confirm_token=token, sios_home=base)
            self.assertFalse(reused["ok"])
            self.assertEqual(reused["error"], "invalid_or_expired_token")

            # Undo restores exact pre-restore state (restores modified quick_notes & removes newly recreated personal_recipes)
            undone = undo_restore_backup(applied["undo_id"], sios_home=base)
            self.assertTrue(undone["ok"])
            self.assertIn("quick_notes.json", undone["restored_stores"])
            self.assertIn("personal_recipes.json", undone["removed_stores"])
            self.assertEqual(json.loads((base / "quick_notes.json").read_text(encoding="utf-8")), modified_notes)
            self.assertFalse((base / "personal_recipes.json").exists())

    def test_rewind_hub_18th_subsystem_timeline_and_undo(self) -> None:
        self.assertIn("personal_backup", VALID_REWIND_SOURCES)
        self.assertGreaterEqual(len(VALID_REWIND_SOURCES), 18)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            (base / "quick_notes.json").write_text(json.dumps({"notes": [{"id": "a"}]}), encoding="utf-8")
            bid = create_backup_bundle(label="Rewind test", sios_home=base)["bundle_id"]
            (base / "quick_notes.json").write_text(json.dumps({"notes": [{"id": "b"}]}), encoding="utf-8")
            tok = preview_restore_backup(bid, sios_home=base)["confirm_token"]
            applied = apply_restore_backup(bid, confirm_token=tok, sios_home=base)
            self.assertTrue(applied["ok"])

            tl = list_rewind_timeline(limit=25, base_dir=base)
            entries = [e for e in tl["entries"] if e["source"] == "personal_backup"]
            self.assertEqual(len(entries), 1)
            entry_id = entries[0]["entry_id"]

            req = request_rewind_undo(source="personal_backup", entry_id=entry_id, base_dir=base)
            self.assertTrue(req["ok"])
            done = apply_rewind_undo(req["confirm_token"], base_dir=base)
            self.assertTrue(done["ok"])
            self.assertEqual(json.loads((base / "quick_notes.json").read_text(encoding="utf-8")), {"notes": [{"id": "b"}]})

    def test_authenticated_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            (base / "quick_notes.json").write_text(json.dumps({"notes": [{"id": "api1"}]}), encoding="utf-8")

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            url_base = f"http://{host}:{port}"
            try:
                # Unauthenticated requests rejected
                code, _ = _http_json(f"{url_base}/api/backups")
                self.assertIn(code, (401, 403))
                code, _ = _http_json(f"{url_base}/api/backups/create", method="POST", body={"label": "NoAuth"})
                self.assertIn(code, (401, 403))

                tok = srv.session_token
                code, created = _http_json(
                    f"{url_base}/api/backups/create",
                    method="POST",
                    token=tok,
                    body={"label": "API Backup"},
                )
                self.assertEqual(code, 200)
                self.assertTrue(created["ok"])
                bid = created["bundle_id"]

                code, listed = _http_json(f"{url_base}/api/backups", token=tok)
                self.assertEqual(code, 200)
                self.assertEqual(listed["count"], 1)

                code, ver = _http_json(
                    f"{url_base}/api/backups/verify",
                    method="POST",
                    token=tok,
                    body={"bundle_id": bid},
                )
                self.assertEqual(code, 200)
                self.assertTrue(ver["verified"])

                (base / "quick_notes.json").write_text(json.dumps({"notes": [{"id": "api2"}]}), encoding="utf-8")

                code, prev = _http_json(
                    f"{url_base}/api/backups/restore/preview",
                    method="POST",
                    token=tok,
                    body={"bundle_id": bid},
                )
                self.assertEqual(code, 200)
                self.assertTrue(prev["ok"])

                code, applied = _http_json(
                    f"{url_base}/api/backups/restore/apply",
                    method="POST",
                    token=tok,
                    body={"bundle_id": bid, "confirm_token": prev["confirm_token"]},
                )
                self.assertEqual(code, 200)
                self.assertTrue(applied["ok"])

                code, undone = _http_json(
                    f"{url_base}/api/backups/restore/undo",
                    method="POST",
                    token=tok,
                    body={"undo_id": applied["undo_id"]},
                )
                self.assertEqual(code, 200)
                self.assertTrue(undone["ok"])
                self.assertEqual(json.loads((base / "quick_notes.json").read_text(encoding="utf-8")), {"notes": [{"id": "api2"}]})
            finally:
                srv.stop()

    def test_cli_backup_and_restore_subcommands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            (base / "quick_notes.json").write_text(json.dumps({"notes": [{"id": "cli1"}]}), encoding="utf-8")
            env = {**os.environ, "SIOS_HOME": str(base), "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}

            r_list = subprocess.run(
                [sys.executable, "-m", "sios.cli", "backup", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(r_list.returncode, 0, r_list.stderr)
            self.assertEqual(json.loads(r_list.stdout)["count"], 0)

            r_create = subprocess.run(
                [sys.executable, "-m", "sios.cli", "backup", "--create", "--label", "Before update", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(r_create.returncode, 0, r_create.stderr)
            d_create = json.loads(r_create.stdout)
            self.assertTrue(d_create["ok"])
            bid = d_create["bundle_id"]

            r_prev = subprocess.run(
                [sys.executable, "-m", "sios.cli", "restore-backup", bid, "--preview", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(r_prev.returncode, 0, r_prev.stderr)
            d_prev = json.loads(r_prev.stdout)
            self.assertTrue(d_prev["ok"])
            self.assertTrue(bool(d_prev["confirm_token"]))

    def test_chat_router_orchestrator_and_command_palette(self) -> None:
        caps = list_capabilities()
        cap_ids = [c["id"] for c in caps["capabilities"]]
        self.assertIn("personal_backup", cap_ids)
        self.assertGreaterEqual(len(cap_ids), 27)
        self.assertEqual(len(ALLOWLISTED_PERSONAL_STORES), 11)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            (base / "quick_notes.json").write_text(json.dumps({"notes": []}), encoding="utf-8")
            bid = create_backup_bundle(label="Chat test", sios_home=base)["bundle_id"]

            r1 = route_chat_message("list my backups", base_dir=base)
            self.assertIsNotNone(r1)
            self.assertEqual(r1.intent, "personal_backup_list")
            self.assertFalse(r1.data["mutated"])

            r2 = route_chat_message("show my backups", base_dir=base)
            self.assertIsNotNone(r2)
            self.assertEqual(r2.intent, "personal_backup_list")

            r3 = route_chat_message("back up my sios", base_dir=base)
            self.assertIsNotNone(r3)
            self.assertEqual(r3.intent, "personal_backup_list")

            r4 = route_chat_message(f"verify backup {bid}", base_dir=base)
            self.assertIsNotNone(r4)
            self.assertEqual(r4.intent, "personal_backup_verify")
            self.assertTrue(r4.data["verification"]["verified"])

            orch = run_orchestrated_request("list my backups", sios_home=base)
            self.assertTrue(orch["ok"])
            self.assertEqual(orch["steps"][0]["capability"], "personal_backup")

            for q in ("backup", "take my sios with me", "restore backup"):
                pal = search_palette(query=q, limit=10, sios_home=base)
                ids = [it["id"] for it in pal["items"]]
                self.assertTrue(any("personal_backup" in i for i in ids), (q, ids))

    def test_protected_core_manifest_healthy(self) -> None:
        status = verify_protected_core()
        self.assertTrue(status.get("healthy"), f"Manifest unhealthy: {status}")

    def test_headless_chrome_personal_backup_ui(self) -> None:
        from tests.test_breath_live_panels import _stop_chrome
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            (base / "quick_notes.json").write_text(json.dumps({"notes": [{"id": "ui1"}]}), encoding="utf-8")
            create_backup_bundle(label="UI Proof Backup", sios_home=base)

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, root / "chrome_profile")
            try:
                cdp.call(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {
                        "source": _FETCH_LOG
                        + ";window.__pageErrs=[];window.addEventListener('error',e=>window.__pageErrs.push(String(e.message||e)));window.addEventListener('unhandledrejection',e=>window.__pageErrs.push(String(e.reason||e)));"
                    },
                )
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
                )
                cdp.call("Page.navigate", {"url": f"http://{host}:{port}/"})
                cdp.eval_js(
                    _wait_js(
                        'document.readyState === "complete" && Boolean(window.__siosControlCenter) && Boolean(document.getElementById("cc-personal-backup-card"))'
                    )
                )

                # 12 tabs unchanged, 0 eager /api/backups* fetches on initial load
                init_state = cdp.eval_js(
                    """(() => ({
                      tabCount: document.querySelectorAll(".cc-tab").length,
                      eagerBackups: (window.__ccFetchLog || []).filter(u => u.includes("/api/backups")),
                    }))()"""
                )
                self.assertEqual(init_state["tabCount"], 12)
                self.assertEqual(init_state["eagerBackups"], [])

                # Open Control Center on Rewind & Focus tab -> lazy loads /api/backups and renders row
                cdp.eval_js('window.__siosControlCenter.openTab("rewind")')
                titles = cdp.eval_js(
                    _wait_js(
                        'document.querySelectorAll("#cc-personal-backup-list .cc-row").length === 1',
                        'Array.from(document.querySelectorAll("#cc-personal-backup-list strong")).map(el => el.textContent)',
                    )
                )
                self.assertEqual(titles, ["UI Proof Backup"])

                page_errs = cdp.eval_js("(window.__pageErrs || []).slice()")
                self.assertEqual(page_errs, [])
                self.assertEqual(cdp.console_errors, [])
                self.assertEqual(cdp.page_errors, [])
            finally:
                _stop_chrome(proc)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
