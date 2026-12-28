"""Tests for Upgrade 72 — Optional Old-OS Import & Calm Migration Assistant (ADR 0148)."""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
import urllib.error
import urllib.request

from sios.cli import main as cli_main
from sios.core.chat_router import route_chat_message
from sios.core.command_palette import search_palette
from sios.core.human_orchestrator import run_orchestrated_request
from sios.core.nlu_intent import classify_semantic_intent
from sios.core.old_os_migration import (
    MAX_PLANS,
    MAX_UNDO_RECORDS,
    _is_excluded_migration_file,
    detect_old_os_sources,
    execute_safe_import,
    get_migration_status,
    plan_optional_import,
    skip_migration,
    undo_old_os_migration_action,
)
from sios.core.personal_backup import ALLOWLISTED_PERSONAL_STORES
from sios.ui.perf_recovery_api import verify_protected_core
from sios.core.rewind_hub import SOURCE_LABELS, apply_rewind_undo, list_rewind_timeline, request_rewind_undo
from sios.ui.web_shell import BreathShellServer


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict | None = None,
) -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    if token:
        headers["X-SiOS-Token"] = token
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            return err.code, json.loads(raw)
        except json.JSONDecodeError:
            return err.code, {"raw": raw}


def _wait_js(expr: str, timeout_ms: int = 8000) -> str:
    return (
        "new Promise((resolve, reject) => {"
        f"const deadline = Date.now() + {timeout_ms};"
        "const tick = () => {"
        f"  try {{ if ({expr}) return resolve(true); }} catch (e) {{}}"
        "  if (Date.now() > deadline) return reject(new Error('timeout waiting for condition'));"
        "  setTimeout(tick, 50);"
        "}; tick();})"
    )


def _make_fake_windows_drive(root: Path) -> Path:
    win = root / "win_drive"
    (win / "Windows").mkdir(parents=True)
    user_dir = win / "Users" / "Alex"
    for sub in ("Documents", "Pictures", "Downloads"):
        (user_dir / sub).mkdir(parents=True)
    (user_dir / "Documents" / "project_alpha.txt").write_text("ProjectAlpha notes\n", encoding="utf-8")
    (user_dir / "Pictures" / "tokyo.jpg").write_bytes(b"\xff\xd8\xfffakejpg")
    (user_dir / "Downloads" / "guide.pdf").write_bytes(b"%PDF-1.4 fake")
    # Browser bookmarks (safe) + browser secrets (MUST be excluded)
    chrome_def = user_dir / "AppData" / "Local" / "Google" / "Chrome" / "User Data" / "Default"
    chrome_def.mkdir(parents=True)
    (chrome_def / "Bookmarks").write_text('{"roots":{}}', encoding="utf-8")
    (chrome_def / "Login Data").write_text("SECRET_BROWSER_LOGINS", encoding="utf-8")
    (chrome_def / "Cookies").write_text("SECRET_BROWSER_COOKIES", encoding="utf-8")
    # Secret files planted inside Documents & user root (MUST be excluded)
    (user_dir / "Documents" / ".env").write_text("API_KEY=supersecret\n", encoding="utf-8")
    (user_dir / "Documents" / "id_rsa").write_text("PRIVATE KEY", encoding="utf-8")
    (user_dir / "Documents" / "vault.kdbx").write_text("KEEPASS", encoding="utf-8")
    (user_dir / "Documents" / "my_passwords.txt").write_text("pw123", encoding="utf-8")
    (user_dir / "Documents" / "Login Data").write_text("CHROME_LOGIN", encoding="utf-8")
    (user_dir / "Documents" / "key4.db").write_text("FF_KEY4", encoding="utf-8")
    (user_dir / "Documents" / "logins.json").write_text("FF_LOGINS", encoding="utf-8")
    (user_dir / "Documents" / "Web Data").write_text("CHROME_WEB", encoding="utf-8")
    (user_dir / "Documents" / "Local State").write_text("CHROME_STATE", encoding="utf-8")
    (user_dir / "Documents" / "apple.keychain-db").write_text("KEYCHAIN", encoding="utf-8")
    (user_dir / "Documents" / "cert.pem").write_text("PEM", encoding="utf-8")
    # Symlink escaping outside source root (MUST be excluded)
    outside = root / "outside_secret.txt"
    outside.write_text("OUTSIDE_DATA", encoding="utf-8")
    os.symlink(outside, user_dir / "Documents" / "sneaky_link.txt")
    return win


class TestOldOsMigration(unittest.TestCase):
    def test_detect_windows_macos_linux_external_via_extra_roots(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u72-det-") as td:
            root = Path(td)
            win = _make_fake_windows_drive(root)

            mac = root / "mac_drive"
            (mac / "Applications").mkdir(parents=True)
            (mac / "Users" / "Alex" / "Documents").mkdir(parents=True)
            (mac / "Users" / "Alex" / "Movies").mkdir(parents=True)

            lin = root / "linux_drive"
            (lin / "etc").mkdir(parents=True)
            (lin / "home" / "alex" / "Documents").mkdir(parents=True)
            (lin / "home" / "alex" / "Music").mkdir(parents=True)

            ext = root / "usb_drive"
            (ext / "Pictures").mkdir(parents=True)

            scan = detect_old_os_sources(extra_roots=[win, mac, lin, ext])
            self.assertTrue(scan["ok"])
            self.assertTrue(scan["optional"])
            self.assertTrue(scan["skippable"])
            self.assertTrue(scan["source_readonly"])
            by_root = {s["source_root"]: s for s in scan["sources"]}
            self.assertEqual(by_root[str(win.resolve())]["os_type"], "Windows")
            self.assertIn("Bookmarks", by_root[str(win.resolve())]["available_categories"])
            self.assertEqual(by_root[str(mac.resolve())]["os_type"], "macOS")
            self.assertIn("Videos", by_root[str(mac.resolve())]["available_categories"])
            self.assertEqual(by_root[str(lin.resolve())]["os_type"], "Linux")
            self.assertEqual(by_root[str(ext.resolve())]["os_type"], "External Drive")

    def test_secret_credential_and_symlink_hard_exclusion(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u72-sec-") as td:
            root = Path(td)
            win = _make_fake_windows_drive(root)
            docs = win / "Users" / "Alex" / "Documents"
            for bad in (
                ".env",
                "id_rsa",
                "vault.kdbx",
                "my_passwords.txt",
                "Login Data",
                "key4.db",
                "logins.json",
                "Web Data",
                "Local State",
                "apple.keychain-db",
                "cert.pem",
                "sneaky_link.txt",
            ):
                blocked, _ = _is_excluded_migration_file(docs / bad, win)
                self.assertTrue(blocked, f"Expected {bad} to be excluded")

            blocked_ok, _ = _is_excluded_migration_file(docs / "project_alpha.txt", win)
            self.assertFalse(blocked_ok)

    def test_plan_fail_closed_collision_safe_copy_and_one_click_undo(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u72-exec-") as td:
            root = Path(td)
            sios_dir = root / "sios_home"
            dest_root = root / "user_home"
            sios_dir.mkdir()
            dest_root.mkdir()
            win = _make_fake_windows_drive(root)

            # Pre-create a colliding file in destination to verify collision-safe copy
            existing = dest_root / "Imported from Windows" / "Documents" / "project_alpha.txt"
            existing.parent.mkdir(parents=True)
            existing.write_text("KEEP_ORIGINAL_SIOS_FILE\n", encoding="utf-8")

            plan = plan_optional_import(win, dest_root=dest_root, sios_home=sios_dir)
            self.assertTrue(plan["ok"])
            self.assertTrue(plan["preview_only"])
            self.assertTrue(plan["optional"])
            self.assertTrue(plan["skippable"])
            self.assertTrue(plan["source_readonly"])
            self.assertEqual(plan["os_type"], "Windows")
            self.assertEqual(plan["total_safe_files"], 4)  # project_alpha, tokyo, guide, Bookmarks
            self.assertGreaterEqual(plan["excluded_secret_count"], 12)
            self.assertTrue(plan["disk_ok"])

            # Fail-closed without confirm=True
            denied = execute_safe_import(plan["plan_id"], confirm=False, sios_home=sios_dir)
            self.assertFalse(denied["ok"])
            self.assertFalse(denied["executed"])
            self.assertTrue(denied["requires_confirm"])

            # Execute with confirm=True
            exec_res = execute_safe_import(plan["plan_id"], confirm=True, sios_home=sios_dir)
            self.assertTrue(exec_res["ok"])
            self.assertTrue(exec_res["executed"])
            self.assertEqual(exec_res["copied_count"], 4)
            self.assertEqual(existing.read_text(encoding="utf-8"), "KEEP_ORIGINAL_SIOS_FILE\n")
            renamed = dest_root / "Imported from Windows" / "Documents" / "project_alpha (2).txt"
            self.assertTrue(renamed.is_file())

            # Confirm ZERO secrets were copied anywhere under destination
            copied_names = {Path(p).name for p in exec_res["copied_files"]}
            for forbidden in (".env", "id_rsa", "vault.kdbx", "Login Data", "Cookies", "key4.db", "logins.json", "sneaky_link.txt"):
                self.assertNotIn(forbidden, copied_names)

            # Store permissions 0o600
            store_file = sios_dir / "old_os_migration.json"
            mode = stat.S_IMODE(store_file.stat().st_mode)
            self.assertEqual(mode, 0o600)

            # 1-click undo removes ONLY copied files, leaves existing SiOS file & source untouched
            undo_res = undo_old_os_migration_action(exec_res["undo_id"], sios_home=sios_dir)
            self.assertTrue(undo_res["ok"])
            self.assertEqual(undo_res["removed_count"], 4)
            self.assertFalse(renamed.exists())
            self.assertTrue(existing.is_file())
            self.assertTrue((win / "Users" / "Alex" / "Documents" / "project_alpha.txt").is_file())

    def test_skip_migration_bounds_rewind_hub_and_personal_backup(self) -> None:
        self.assertIn("old_os_migration", SOURCE_LABELS)
        self.assertGreaterEqual(len(SOURCE_LABELS), 27)
        self.assertIn("old_os_migration.json", ALLOWLISTED_PERSONAL_STORES)
        self.assertGreaterEqual(len(ALLOWLISTED_PERSONAL_STORES), 17)

        with tempfile.TemporaryDirectory(prefix="sios-u72-skip-") as td:
            root = Path(td)
            sios_dir = root / "sios_home"
            sios_dir.mkdir()
            win = _make_fake_windows_drive(root)

            # Record cap check (25 plans -> capped at 20)
            for _ in range(25):
                plan_optional_import(win, dest_root=root, sios_home=sios_dir)
            status = get_migration_status(extra_roots=[win], sios_home=sios_dir)
            self.assertEqual(status["plan_count"], MAX_PLANS)

            # Skip migration and undo via Rewind Hub two-step confirm
            skip_res = skip_migration(sios_home=sios_dir)
            self.assertTrue(skip_res["ok"])
            self.assertTrue(skip_res["skipped"])
            self.assertTrue(get_migration_status(sios_home=sios_dir)["skipped"])

            timeline = list_rewind_timeline(limit=10, base_dir=sios_dir)
            entries = [e for e in timeline["entries"] if e["source"] == "old_os_migration"]
            self.assertGreaterEqual(len(entries), 1)
            prev = request_rewind_undo("old_os_migration", entries[0]["entry_id"], base_dir=sios_dir)
            self.assertTrue(prev["ok"])
            applied = apply_rewind_undo(prev["confirm_token"], base_dir=sios_dir)
            self.assertTrue(applied["ok"])
            self.assertFalse(get_migration_status(sios_home=sios_dir)["skipped"])

            # Undo record cap check (25 skips -> capped at 20)
            for _ in range(25):
                skip_migration(sios_home=sios_dir)
            self.assertEqual(get_migration_status(sios_home=sios_dir)["undo_count"], MAX_UNDO_RECORDS)

    def test_nlu_chat_router_palette_orchestrator_and_cli(self) -> None:
        intent = classify_semantic_intent("import files from my old os")
        self.assertIsNotNone(intent)
        self.assertEqual(intent[0], "old_os_migration")

        pal = search_palette("import files from my old os")["items"]
        self.assertTrue(any(c.get("id") == "old_os_migration" or c.get("action_id") == "old_os_migration" or "old OS" in str(c.get("title", "")) for c in pal))

        with tempfile.TemporaryDirectory(prefix="sios-u72-cli-") as td:
            root = Path(td)
            sios_dir = root / "sios_home"
            sios_dir.mkdir()
            win = _make_fake_windows_drive(root)

            r1 = route_chat_message("bring my windows files over", base_dir=sios_dir)
            self.assertEqual(r1.intent, "old_os_migration_status")
            r2 = route_chat_message("skip old os import", base_dir=sios_dir)
            self.assertEqual(r2.intent, "old_os_migration_skip")

            orch = run_orchestrated_request("import files from my old os", sios_home=sios_dir)
            self.assertTrue(orch["ok"])

            old_env = os.environ.get('SIOS_HOME')
            os.environ["SIOS_HOME"] = str(sios_dir)
            try:
                for argv in (["migrate", "status", "--json"], ["migrate", "scan", "--json"], ["migrate", "plan", str(win), "--json"], ["migrate", "skip", "--json"]):
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        rc = cli_main(argv)
                    self.assertEqual(rc, 0, f'CLI {argv} failed: {buf.getvalue()}')
                    parsed = json.loads(buf.getvalue())
                    self.assertTrue(parsed.get("ok"), parsed)
            finally:
                if old_env is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old_env

    def test_authenticated_web_api(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u72-api-") as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            win = _make_fake_windows_drive(root)
            srv = BreathShellServer(base_dir=base, user_root=home)
            srv.start()
            try:
                url_base = f"http://127.0.0.1:{srv.port}"
                tok = srv.session_token

                st_unauth, _ = _http_json(f"{url_base}/api/migration/status")
                self.assertEqual(st_unauth, 403)

                st_get, get_res = _http_json(f"{url_base}/api/migration/status", token=tok)
                self.assertEqual(st_get, 200, get_res)
                self.assertTrue(get_res["optional"])
                self.assertTrue(get_res["skippable"])

                st_plan, plan_res = _http_json(
                    f"{url_base}/api/migration/plan",
                    method="POST",
                    token=tok,
                    body={"source_root": str(win), "dest_root": str(home), "save": True},
                )
                self.assertEqual(st_plan, 200, plan_res)
                self.assertTrue(plan_res["preview_only"])
                self.assertEqual(plan_res["total_safe_files"], 4)
                self.assertGreaterEqual(plan_res["excluded_secret_count"], 12)

                st_skip, skip_res = _http_json(
                    f"{url_base}/api/migration/skip",
                    method="POST",
                    token=tok,
                    body={},
                )
                self.assertEqual(st_skip, 200, skip_res)
                self.assertTrue(skip_res["skipped"])
            finally:
                srv.stop()

    def test_code_hygiene_ast_and_protected_manifest(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        src_path = repo / "src/sios/core/old_os_migration.py"
        src = src_path.read_text(encoding="utf-8")
        tree = ast.parse(src, feature_version=(3, 10))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                span = (node.end_lineno or node.lineno) - node.lineno + 1
                self.assertLessEqual(span, 250, f"{node.name} is {span} lines")
        self.assertNotIn("shell=True", src)
        self.assertNotIn('"sudo"', src)
        self.assertNotIn("'sudo'", src)
        self.assertNotIn("eval(", src)
        self.assertNotIn("exec(", src)

        status = verify_protected_core(root=repo)
        self.assertTrue(status.get("healthy"), f"Manifest unhealthy: {status}")

    def test_headless_chrome_migration_card_two_viewports(self) -> None:
        from tests.test_breath_live_panels import _stop_chrome
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory(prefix="sios-u72-chrome-") as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            win = _make_fake_windows_drive(root)

            srv = BreathShellServer(base_dir=base, user_root=home)
            srv.start()
            proc, cdp = _open_cdp_session(chrome, root / "chrome_profile")
            try:
                cdp.call(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {
                        "source": _FETCH_LOG
                        + ";window.__pageErrs=[];window.addEventListener('error',e=>window.__pageErrs.push(String(e.message||e)));window.addEventListener('unhandledrejection',e=>window.__pageErrs.push(String(e.reason||e)));"
                    },
                )
                for width, height in ((1280, 800), (1024, 768)):
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
                    )
                    cdp.call("Page.navigate", {"url": srv.launch_url()})
                    cdp.eval_js(
                        _wait_js(
                            'document.readyState === "complete" && Boolean(window.__siosControlCenter) && Boolean(document.getElementById("cc-old-os-migration-card"))'
                        )
                    )
                    init_state = cdp.eval_js(
                        """(() => ({
                          tabCount: document.querySelectorAll(".cc-tab").length,
                          overflow: document.documentElement.scrollWidth > window.innerWidth,
                          eagerFetches: (window.__ccFetchLog || []).filter(u => u.includes("/api/migration/")),
                          errs: window.__pageErrs || [],
                        }))()"""
                    )
                    self.assertEqual(init_state["tabCount"], 12)
                    self.assertFalse(init_state["overflow"], f"Horizontal overflow at {width}x{height}")
                    self.assertEqual(init_state["eagerFetches"], [], f"Eager fetches: {init_state['eagerFetches']}")
                    self.assertEqual(init_state["errs"], [])

                # Open Control Center -> Backup & Phone tab -> preview import & skip for now
                cdp.eval_js(
                    """(() => {
                      window.__siosControlCenter.open();
                      window.__siosControlCenter.setTab("backup");
                    })()"""
                )
                cdp.eval_js(
                    _wait_js(
                        '!document.querySelector("[data-cc-panel=backup]").hidden && (document.getElementById("cc-mig-optional-badge")?.textContent || "").includes("Optional")'
                    )
                )
                cdp.eval_js(
                    f'document.getElementById("cc-mig-source-input").value = {json.dumps(str(win))}; document.getElementById("cc-mig-preview-btn").click();'
                )
                cdp.eval_js(
                    _wait_js(
                        '(document.getElementById("cc-mig-preview-box")?.textContent || "").includes("secrets excluded")'
                    )
                )
                cdp.eval_js('document.getElementById("cc-mig-skip-btn").click()')
                cdp.eval_js(
                    _wait_js(
                        '(document.getElementById("cc-mig-optional-badge")?.textContent || "").includes("Skipped")'
                    )
                )
                live_state = cdp.eval_js(
                    """(() => ({
                      previewText: (document.getElementById("cc-mig-preview-box")?.textContent || "").trim(),
                      badgeText: (document.getElementById("cc-mig-optional-badge")?.textContent || "").trim(),
                      overflow: document.documentElement.scrollWidth > window.innerWidth,
                      errs: window.__pageErrs || [],
                    }))()"""
                )
                self.assertIn("secrets excluded", live_state["previewText"])
                self.assertIn("Skipped", live_state["badgeText"])
                self.assertFalse(live_state["overflow"])
                self.assertEqual(live_state["errs"], [])
            finally:
                _stop_chrome(proc)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
