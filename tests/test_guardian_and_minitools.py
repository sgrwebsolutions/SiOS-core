"""Comprehensive tests for Upgrade 37: Download Guardian & Offline Mini-Tool Maker (ADR 0111)."""

from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from sios.core.chat_router import route_chat_message
from sios.core.download_guardian import (
    inspect_download,
    quarantine_download,
    restore_quarantined,
)
from sios.core.mini_tool_forge import (
    create_mini_tool,
    delete_mini_tool,
    get_mini_tool_html,
    list_mini_tools,
    request_delete_mini_tool,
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
    if token:
        headers["X-SiOS-Token"] = token
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return exc.code, payload


def _wait_js(expr: str, ret_expr: str, timeout_ms: int = 8000) -> str:
    return (
        "new Promise((resolve) => {"
        "  const start = Date.now();"
        "  const tick = () => {"
        f"    if ({expr}) return resolve({ret_expr});"
        f"    if (Date.now() - start > {timeout_ms}) return resolve(null);"
        "    setTimeout(tick, 40);"
        "  };"
        "  tick();"
        "})"
    )


class TestDownloadGuardianAndMiniTools(unittest.TestCase):
    def test_download_guardian_verdicts_zip_slip_and_audit4_security(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)
            base.mkdir(parents=True)

            # 1. Normal PDF -> safe_document
            pdf = dl / "report.pdf"
            pdf.write_bytes(b"%PDF-1.7\n%normal document content\n")
            r_pdf = inspect_download(pdf, base_dir=base, home_dir=home)
            self.assertTrue(r_pdf["ok"])
            self.assertEqual(r_pdf["verdict"], "safe_document")
            self.assertEqual(r_pdf["detected_kind"], "pdf")
            self.assertFalse(r_pdf["extension_spoofed"])
            self.assertEqual(len(r_pdf["sha256"]), 64)

            # 2. ELF binary renamed .pdf -> warning_mismatch
            spoofed = dl / "invoice.pdf"
            spoofed.write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 32)
            os.chmod(spoofed, 0o755)
            r_spoof = inspect_download(spoofed, base_dir=base, home_dir=home)
            self.assertTrue(r_spoof["ok"])
            self.assertEqual(r_spoof["verdict"], "warning_mismatch")
            self.assertEqual(r_spoof["detected_kind"], "elf_executable")
            self.assertTrue(r_spoof["extension_spoofed"])
            self.assertTrue(r_spoof["executable_bit"])

            # 3. Double extension invoice.pdf.exe -> warning_mismatch
            dbl = dl / "invoice.pdf.exe"
            dbl.write_bytes(b"MZ\x90\x00" + b"\x00" * 32)
            r_dbl = inspect_download(dbl, base_dir=base, home_dir=home)
            self.assertTrue(r_dbl["ok"])
            self.assertEqual(r_dbl["verdict"], "warning_mismatch")
            self.assertTrue(r_dbl["double_extension"])

            # 4. Zip-slip archive (../evil.sh) flagged WITHOUT extracting
            zpath = dl / "archive.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("../evil.sh", "#!/bin/sh\necho pwn\n")
                zf.writestr("readme.txt", "hello")
            r_zip = inspect_download(zpath, base_dir=base, home_dir=home)
            self.assertTrue(r_zip["ok"])
            self.assertEqual(r_zip["verdict"], "warning_mismatch")
            self.assertIn("../evil.sh", r_zip["zip_report"]["zip_slip_entries"])
            self.assertIn("../evil.sh", r_zip["zip_report"]["nested_executables"])
            self.assertFalse((home / "evil.sh").exists(), "Zip must NEVER be extracted")

            # 5. Audit 4 refusals: ~/.ssh, /etc/passwd, hidden file, symlink escape
            ssh_dir = home / ".ssh"
            ssh_dir.mkdir(mode=0o700)
            ssh_key = ssh_dir / "id_ed25519"
            ssh_key.write_text("PRIVATE", encoding="utf-8")
            hidden_file = dl / ".hidden.pdf"
            hidden_file.write_bytes(b"%PDF-1.7\n")
            outside = root / "outside.txt"
            outside.write_text("secret", encoding="utf-8")
            sym_escape = dl / "escape.pdf"
            sym_escape.symlink_to(outside)

            for bad in (ssh_key, Path("/etc/passwd"), hidden_file, sym_escape, outside):
                res = inspect_download(bad, base_dir=base, home_dir=home)
                self.assertFalse(res["ok"], f"Should refuse {bad}")
                self.assertTrue(res.get("refused"), f"Should mark refused for {bad}")

            # 6. Single-use confirm_token quarantine (strips execute bit to 0o600) & restore
            tok = r_spoof["confirm_token"]
            q1 = quarantine_download(tok, base_dir=base, home_dir=home)
            self.assertTrue(q1["ok"])
            self.assertFalse(spoofed.exists())
            q_file = Path(q1["quarantined_path"])
            self.assertTrue(q_file.exists())
            self.assertEqual(stat.S_IMODE(os.lstat(q_file).st_mode), 0o600)

            # Token reuse must fail
            q_reuse = quarantine_download(tok, base_dir=base, home_dir=home)
            self.assertFalse(q_reuse["ok"])

            # Collision-safe restore: put another file at original path first
            spoofed.write_text("replacement", encoding="utf-8")
            rest = restore_quarantined(q1["batch_id"], base_dir=base, home_dir=home)
            self.assertTrue(rest["ok"])
            restored_p = Path(rest["restored_path"])
            self.assertTrue(restored_p.exists())
            self.assertNotEqual(restored_p, spoofed)
            self.assertEqual(spoofed.read_text(encoding="utf-8"), "replacement")

    def test_mini_tool_maker_all_templates_xss_and_two_step_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            prompts = [
                ("make me a pomodoro timer", "pomodoro"),
                ("unit converter for km and celsius", "unit_converter"),
                ("expense splitter for dinner", "expense_splitter"),
                ("packing checklist for weekend trip", "packing_checklist"),
                ("focus breathing timer", "breathing_timer"),
            ]
            created_ids: list[str] = []
            for req, expected_tpl in prompts:
                res = create_mini_tool(req, base_dir=base)
                self.assertTrue(res["ok"], req)
                self.assertEqual(res["template"], expected_tpl)
                html_doc = res["html"]
                self.assertIn("Content-Security-Policy", html_doc)
                self.assertIn("default-src 'none'", html_doc)
                self.assertNotIn("innerHTML", html_doc)
                self.assertNotIn("http://", html_doc)
                self.assertNotIn("https://", html_doc)
                tid = res["tool"]["tool_id"]
                created_ids.append(tid)
                html_file = base / "mini_tools" / f"{tid}.html"
                self.assertEqual(stat.S_IMODE(os.lstat(html_file).st_mode), 0o600)

            # XSS payload safety
            xss_prompt = 'pomodoro timer </script><script>window.__xss=1</script><img src=x onerror="window.__xss=2">'
            rx = create_mini_tool(xss_prompt, base_dir=base)
            self.assertTrue(rx["ok"])
            self.assertNotIn("</script><script>", rx["html"])
            self.assertNotIn("innerHTML", rx["html"])
            self.assertIn("\\u003c/script\\u003e", rx["html"])

            listed = list_mini_tools(base_dir=base)
            self.assertEqual(listed["count"], 6)
            got = get_mini_tool_html(created_ids[0], base_dir=base)
            self.assertTrue(got["ok"])
            self.assertIn("<!doctype html>", got["html"])

            # Path traversal tool_id rejected
            self.assertFalse(get_mini_tool_html("../index", base_dir=base)["ok"])

            # Two-step confirm_token delete
            target_id = created_ids[0]
            step1 = request_delete_mini_tool(target_id, base_dir=base)
            self.assertTrue(step1["ok"])
            self.assertTrue(step1["needs_confirm"])
            del_tok = step1["confirm_token"]

            # Wrong tool_id fails (and consumes token)
            self.assertFalse(delete_mini_tool(created_ids[1], del_tok, base_dir=base)["ok"])
            # Request fresh token and delete properly
            step1b = request_delete_mini_tool(target_id, base_dir=base)
            step2 = delete_mini_tool(target_id, step1b["confirm_token"], base_dir=base)
            self.assertTrue(step2["ok"])
            self.assertTrue(step2["deleted"])
            # Reusing token fails
            self.assertFalse(delete_mini_tool(target_id, step1b["confirm_token"], base_dir=base)["ok"])
            self.assertEqual(list_mini_tools(base_dir=base)["count"], 5)

    def test_authenticated_http_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)
            base.mkdir(parents=True)

            sample = dl / "notes.pdf"
            sample.write_bytes(b"%PDF-1.7\nhello\n")

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            try:
                url = f"http://{host}:{port}"
                tok = srv.session_token

                # Unauthenticated rejected
                st_unauth, _ = _http_json(f"{url}/api/minitools")
                self.assertIn(st_unauth, (401, 403))
                st_unauth2, _ = _http_json(
                    f"{url}/api/guardian/check", method="POST", body={"path": str(sample)}
                )
                self.assertIn(st_unauth2, (401, 403))

                # Guardian check -> quarantine -> restore
                st_chk, p_chk = _http_json(
                    f"{url}/api/guardian/check",
                    method="POST",
                    token=tok,
                    body={"path": str(sample)},
                )
                self.assertEqual(st_chk, 200)
                self.assertEqual(p_chk["verdict"], "safe_document")

                st_q, p_q = _http_json(
                    f"{url}/api/guardian/quarantine",
                    method="POST",
                    token=tok,
                    body={"confirm_token": p_chk["confirm_token"]},
                )
                self.assertEqual(st_q, 200)
                self.assertFalse(sample.exists())

                st_r, p_r = _http_json(
                    f"{url}/api/guardian/restore",
                    method="POST",
                    token=tok,
                    body={"batch_id": p_q["batch_id"]},
                )
                self.assertEqual(st_r, 200)
                self.assertTrue(sample.exists())

                # Mini-tools create -> list -> get by id -> two-step delete
                st_c, p_c = _http_json(
                    f"{url}/api/minitools/create",
                    method="POST",
                    token=tok,
                    body={"request": "make me a unit converter"},
                )
                self.assertEqual(st_c, 200)
                tid = p_c["tool"]["tool_id"]

                st_l, p_l = _http_json(f"{url}/api/minitools", token=tok)
                self.assertEqual(st_l, 200)
                self.assertEqual(p_l["count"], 1)

                st_d1, p_d1 = _http_json(
                    f"{url}/api/minitools/delete",
                    method="POST",
                    token=tok,
                    body={"tool_id": tid},
                )
                self.assertEqual(st_d1, 200)
                self.assertTrue(p_d1["needs_confirm"])

                st_d2, p_d2 = _http_json(
                    f"{url}/api/minitools/delete",
                    method="POST",
                    token=tok,
                    body={"tool_id": tid, "confirm_token": p_d1["confirm_token"]},
                )
                self.assertEqual(st_d2, 200)
                self.assertTrue(p_d2["deleted"])
            finally:
                srv.stop()

    def test_cli_commands_and_import_speed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)
            base.mkdir(parents=True)
            sample = dl / "doc.pdf"
            sample.write_bytes(b"%PDF-1.7\nok\n")

            env = dict(os.environ)
            env["SIOS_HOME"] = str(base)
            env["HOME"] = str(home)

            p1 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "check-download", str(sample), "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(json.loads(p1.stdout)["verdict"], "safe_document")

            p2 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "check-download", str(sample), "--quarantine", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertTrue(json.loads(p2.stdout)["ok"])
            self.assertFalse(sample.exists())

            p3 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "check-download", "--restore", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertTrue(json.loads(p3.stdout)["ok"])
            self.assertTrue(sample.exists())

            p4 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "minitool", "create", "make", "me", "a", "pomodoro", "timer", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            created = json.loads(p4.stdout)
            self.assertTrue(created["ok"])
            tid = created["tool"]["tool_id"]

            p5 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "minitool", "delete", tid, "--confirm", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertTrue(json.loads(p5.stdout)["deleted"])

        # CLI import speed <= 80 ms
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import time; t0=time.perf_counter(); import sios.cli; print(f'{(time.perf_counter()-t0)*1000:.2f}')",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        ms = float(proc.stdout.strip().splitlines()[-1])
        self.assertLessEqual(ms, 80.0, f"CLI import took {ms:.2f} ms (> 80 ms)")

    def test_chat_router_intents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r1 = route_chat_message("is this download safe", base_dir=base)
            self.assertTrue(r1.handled)
            self.assertEqual(r1.intent, "download_guardian_help")
            self.assertEqual(r1.suggested_tab, "privacy")
            self.assertFalse(r1.data["mutated"])

            for phrase, expected in (
                ("make me a pomodoro timer", "pomodoro"),
                ("make me a unit converter", "unit_converter"),
                ("make a packing checklist", "packing_checklist"),
            ):
                rm = route_chat_message(phrase, base_dir=base)
                self.assertTrue(rm.handled, phrase)
                self.assertEqual(rm.intent, "mini_tool_maker_preview")
                self.assertEqual(rm.suggested_tab, "privacy")
                self.assertEqual(rm.data["template"], expected)
                self.assertFalse(rm.data["mutated"])

    def test_headless_chrome_lazy_card_sandbox_iframe_and_xss_safety(self) -> None:
        from tests.test_hybrid_mode_and_live_setup import (
            _FETCH_LOG,
            _find_chrome,
            _open_cdp_session,
        )

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)
            base.mkdir(parents=True)
            fake_pdf = dl / "suspect.pdf"
            fake_pdf.write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 16)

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
                ready = cdp.eval_js(
                    _wait_js('document.readyState === "complete" && window.__siosControlCenter', "true")
                )
                self.assertTrue(ready)
                time.sleep(0.35)

                # 12 tabs unchanged, 0 eager fetches of /api/minitools or /api/guardian
                init = cdp.eval_js(
                    '(() => ({tabs: document.querySelectorAll(".cc-tab").length, fetches: (window.__ccFetchLog || []).slice()}))()'
                )
                self.assertEqual(init["tabs"], 12)
                eager_bad = [
                    u for u in init["fetches"] if "/api/minitools" in u or "/api/guardian" in u
                ]
                self.assertEqual(eager_bad, [], f"Unexpected eager fetches: {eager_bad}")

                # Open Control Center -> Privacy & Kernel tab
                cdp.eval_js('window.__siosControlCenter.openTab("privacy"); true;')
                loaded = cdp.eval_js(
                    _wait_js('(window.__ccFetchLog || []).some(u => u.includes("/api/minitools"))', "true")
                )
                self.assertTrue(loaded)

                # Create mini-tool with XSS payload and verify sandboxed iframe (NO allow-same-origin)
                xss_req = 'pomodoro timer <img src=x onerror="window.__xss37=1">'
                cdp.eval_js(
                    f'(() => {{ document.getElementById("cc-minitool-request-input").value = {json.dumps(xss_req)}; document.getElementById("cc-minitool-create-btn").click(); return true; }})()'
                )
                iframe_info = cdp.eval_js(
                    _wait_js(
                        'Boolean(document.querySelector("#cc-minitool-preview-host iframe"))',
                        '(() => { const f = document.querySelector("#cc-minitool-preview-host iframe"); return { sandbox: f.getAttribute("sandbox"), hasSrcdoc: Boolean(f.srcdoc), xss: Boolean(window.__xss37) }; })()',
                    )
                )
                self.assertIsNotNone(iframe_info)
                self.assertEqual(iframe_info["sandbox"], "allow-scripts")
                self.assertNotIn("allow-same-origin", iframe_info["sandbox"])
                self.assertTrue(iframe_info["hasSrcdoc"])
                self.assertFalse(iframe_info["xss"])

                # Inspect download in UI -> quarantine -> restore
                cdp.eval_js(
                    f'(() => {{ document.getElementById("cc-guardian-path-input").value = {json.dumps(str(fake_pdf))}; document.getElementById("cc-guardian-check-btn").click(); return true; }})()'
                )
                verdict_shown = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-guardian-result-box").textContent.includes("warning_mismatch")',
                        'document.getElementById("cc-guardian-quarantine-btn").hidden === false',
                    )
                )
                self.assertTrue(verdict_shown)

                errs = cdp.eval_js("window.__pageErrs || []")
                self.assertEqual(errs, [], f"Browser errors: {errs}")
            finally:
                try:
                    proc.terminate()
                except Exception:
                    pass
                srv.stop()

    def test_ast_python310_function_lengths_and_manifest(self) -> None:
        repo = Path(__file__).resolve().parent.parent
        files = [
            repo / "src/sios/core/download_guardian.py",
            repo / "src/sios/core/mini_tool_forge.py",
            repo / "src/sios/ui/guardian_forge_api.py",
            repo / "src/sios/core/chat_router.py",
            repo / "src/sios/cli.py",
            repo / "src/sios/ui/web_shell.py",
        ]
        for path in files:
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(path), feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if node.end_lineno is not None:
                        length = node.end_lineno - node.lineno + 1
                        self.assertLessEqual(
                            length,
                            250,
                            f"{path.name}:{node.name} is {length} lines (> 250)",
                        )

        status = verify_protected_core(root=repo)
        self.assertTrue(status["healthy"], f"Manifest unhealthy: {status}")
        self.assertEqual(len(status.get("mismatched", [])), 0)
        self.assertEqual(len(status.get("missing", [])), 0)


if __name__ == "__main__":
    unittest.main()
