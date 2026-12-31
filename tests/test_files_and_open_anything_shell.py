"""Live HTTP, security-boundary, and headless Chrome tests for Smart Files & Open Anything (ADR 0080)."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import signal
import time
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any

from sios.files.index import LocalFileIndex
from sios.security.broker import PermissionBroker
from sios.ui.approval_dialog import StaticApprovalVerifier
from sios.ui.web_shell import BreathShellServer
from tests.test_breath_live_panels import _find_chrome, _open_cdp_session


def _http_json(
    host: str,
    port: int,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection(host, port, timeout=15)
    try:
        from tests.helpers import fetch_session_token
        headers: dict[str, str] = {"Host": f"{host}:{port}", "Origin": f"http://{host}:{port}", "X-SiOS-Token": fetch_session_token(host, port)}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Origin"] = f"http://{host}:{port}"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw.decode("utf-8"))
    finally:
        conn.close()


def _wait_until_js(condition: str, value: str, timeout_ms: int = 10000) -> str:
    """Poll a DOM condition instead of sleeping a fixed time; return value either way.

    On timeout the current value is returned, so the unchanged assertion that
    follows reports the real page content instead of a timeout exception.
    """
    return f"""(async () => {{
        const start = Date.now();
        const ready = () => {{ try {{ return Boolean({condition}); }} catch (_e) {{ return false; }} }};
        while (!ready() && Date.now() - start < {timeout_ms}) {{
            await new Promise((r) => setTimeout(r, 25));
        }}
        return {value};
    }})()"""


class TestSmartFilesAndOpenAnythingShell(unittest.TestCase):
    def test_fts5_search_and_secret_path_hard_deny(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            docs = root / "docs"
            docs.mkdir(parents=True)
            (docs / "project_alpha_notes.txt").write_text(
                "ProjectAlpha quarterly engineering roadmap and budget notes.",
                encoding="utf-8",
            )
            (docs / "invoice_2026.md").write_text(
                "Invoice #404 for Alex hardware parts.",
                encoding="utf-8",
            )

            # Secret folder + symlink pointing into secret folder
            ssh_dir = root / ".ssh"
            ssh_dir.mkdir(parents=True)
            secret_key = ssh_dir / "id_rsa"
            secret_key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n", encoding="utf-8")
            symlink_to_secret = docs / "innocent_link.txt"
            os.symlink(secret_key, symlink_to_secret)

            # Sealed keys dir inside base_dir
            sealed_dir = base / "sealed_keys"
            sealed_dir.mkdir(parents=True)
            sealed_file = sealed_dir / "master.bin"
            sealed_file.write_bytes(b"sealed-bytes")

            idx = LocalFileIndex(base_dir=base)
            idx_res = idx.index_directory(docs)
            self.assertGreaterEqual(idx_res["indexed"], 2)

            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                status, data = _http_json(host, port, "GET", "/api/files/search?q=ProjectAlpha&limit=10")
                self.assertEqual(status, 200)
                self.assertTrue(data["ok"])
                self.assertTrue(data["index_local_only"])
                names = [h["name"] for h in data["hits"]]
                self.assertIn("project_alpha_notes.txt", names)
                self.assertNotIn("id_rsa", names)
                self.assertNotIn("innocent_link.txt", names)

                # Hard-deny direct .ssh/id_rsa
                st_ssh, d_ssh = _http_json(host, port, "POST", "/api/files/open-inspect", {"path": str(secret_key)})
                self.assertEqual(st_ssh, 403)
                self.assertFalse(d_ssh["ok"])
                self.assertEqual(d_ssh["error"], "forbidden_secret_path")

                # Hard-deny symlink pointing into .ssh/id_rsa
                st_sym, d_sym = _http_json(host, port, "POST", "/api/files/open-inspect", {"path": str(symlink_to_secret)})
                self.assertEqual(st_sym, 403)
                self.assertFalse(d_sym["ok"])
                self.assertEqual(d_sym["error"], "forbidden_secret_path")

                # Hard-deny sealed_keys inside base_dir
                st_seal, d_seal = _http_json(host, port, "POST", "/api/files/open-inspect", {"path": str(sealed_file)})
                self.assertEqual(st_seal, 403)
                self.assertEqual(d_seal["error"], "forbidden_secret_path")

                # Hard-deny cleanup-preview on .ssh folder
                st_cp, d_cp = _http_json(host, port, "POST", "/api/files/cleanup-preview", {"dir": str(ssh_dir)})
                self.assertEqual(st_cp, 403)
                self.assertEqual(d_cp["error"], "forbidden_secret_path")
            finally:
                srv.stop()

    def test_open_inspect_magic_bytes_and_archive_bomb_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            samples = root / "samples"
            samples.mkdir(parents=True)

            # 1. Synthetic Windows PE .exe (MZ header + PE signature)
            exe_path = samples / "tool_setup.exe"
            pe_blob = bytearray(0x100)
            pe_blob[0:2] = b"MZ"
            pe_blob[0x3C:0x40] = (0x80).to_bytes(4, "little")
            pe_blob[0x80:0x84] = b"PE\x00\x00"
            pe_blob[0x84:0x86] = (0x8664).to_bytes(2, "little")  # x86_64
            exe_path.write_bytes(bytes(pe_blob))

            # 2. Synthetic AppImage (ELF + AI\x02)
            appimage_path = samples / "Studio.AppImage"
            ai_blob = bytearray(64)
            ai_blob[0:4] = b"\x7fELF"
            ai_blob[8:11] = b"AI\x02"
            appimage_path.write_bytes(bytes(ai_blob))

            # 3. Plain Linux ELF
            elf_path = samples / "helper_bin"
            elf_path.write_bytes(b"\x7fELF" + b"\x00" * 60)

            # 4. Synthetic zip bomb (12 MB zeros streamed in 64 KB chunks => >1000x ratio, tiny RAM)
            bomb_path = samples / "bomb.zip"
            chunk = b"\x00" * 65536
            with zipfile.ZipFile(bomb_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                with zf.open("zeros.bin", "w") as zentry:
                    for _ in range(192):
                        zentry.write(chunk)

            # 5. Plain text file
            txt_path = samples / "readme.txt"
            txt_path.write_text("Hello from ProjectAlpha local notes.\n", encoding="utf-8")

            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                st, d_exe = _http_json(host, port, "POST", "/api/files/open-inspect", {"path": str(exe_path)})
                self.assertEqual(st, 200)
                self.assertEqual(d_exe["detected_kind"], "windows_exe")
                self.assertEqual(d_exe["strategy"], "proton_or_wine_sandbox")

                st, d_ai = _http_json(host, port, "POST", "/api/files/open-inspect", {"path": str(appimage_path)})
                self.assertEqual(st, 200)
                self.assertEqual(d_ai["detected_kind"], "appimage")
                self.assertTrue(d_ai["recommended_action"])

                st, d_elf = _http_json(host, port, "POST", "/api/files/open-inspect", {"path": str(elf_path)})
                self.assertEqual(st, 200)
                self.assertEqual(d_elf["detected_kind"], "linux_elf")
                self.assertEqual(d_elf["strategy"], "native_elf_sandbox")

                st, d_bomb = _http_json(host, port, "POST", "/api/files/open-inspect", {"path": str(bomb_path)})
                self.assertEqual(st, 200)
                self.assertEqual(d_bomb["detected_kind"], "archive")
                self.assertEqual(d_bomb["safety"]["action"], "refuse")
                self.assertFalse(d_bomb["safety"]["archive_safe"])
                self.assertEqual(d_bomb["strategy"], "refuse")

                st, d_txt = _http_json(host, port, "POST", "/api/files/open-inspect", {"path": str(txt_path)})
                self.assertEqual(st, 200)
                self.assertEqual(d_txt["detected_kind"], "text")
                self.assertEqual(d_txt["safety"]["action"], "allow")
                self.assertTrue(d_txt["safety"]["archive_safe"])
            finally:
                srv.stop()

    def test_cleanup_preview_readonly_broker_gate_apply_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            dl = root / "Downloads"
            dl.mkdir(parents=True)
            (dl / "report.txt").write_text("Quarterly summary for ProjectAlpha", encoding="utf-8")
            (dl / "report_copy.txt").write_text("Quarterly summary for ProjectAlpha", encoding="utf-8")
            (dl / "photo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            (dl / "archive.zip").write_bytes(b"PK\x03\x04" + b"\x00" * 24)

            original_files = sorted(p.relative_to(dl).as_posix() for p in dl.rglob("*") if p.is_file())

            # 1. Fail-closed server (no approving PermissionBroker)
            srv_closed = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv_closed.start()
            try:
                st, prev = _http_json(host, port, "POST", "/api/files/cleanup-preview", {"dir": str(dl)})
                self.assertEqual(st, 200)
                self.assertTrue(prev["ok"])
                self.assertTrue(prev["dry_run"])
                self.assertEqual(prev["move_count"], 4)
                self.assertEqual(prev["duplicate_count"], 1)
                self.assertGreater(prev["byte_savings"], 0)
                self.assertTrue(prev["rewind_ready"])
                self.assertIn("preview", prev)

                # Verify ZERO files moved on disk during preview
                after_preview = sorted(p.relative_to(dl).as_posix() for p in dl.rglob("*") if p.is_file())
                self.assertEqual(after_preview, original_files)

                # Apply denied when confirmed=false
                st_nc, d_nc = _http_json(host, port, "POST", "/api/files/cleanup-apply", {"dir": str(dl), "confirmed": False})
                self.assertEqual(st_nc, 403)
                self.assertEqual(d_nc["error"], "confirmation_required")

                # Apply denied by fail-closed PermissionBroker even with confirmed=true
                st_deny, d_deny = _http_json(host, port, "POST", "/api/files/cleanup-apply", {"dir": str(dl), "confirmed": True})
                self.assertEqual(st_deny, 403)
                self.assertEqual(d_deny["error"], "permission_denied")

                after_denied = sorted(p.relative_to(dl).as_posix() for p in dl.rglob("*") if p.is_file())
                self.assertEqual(after_denied, original_files)
            finally:
                srv_closed.stop()

            # 2. Approved PermissionBroker server -> Apply + Undo restores exact original layout
            approving_broker = PermissionBroker(confirm=lambda _prompt: True, base_dir=base)
            srv_open = BreathShellServer(base_dir=base, permission_broker=approving_broker, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv_open.start()
            try:
                st_app, d_app = _http_json(host, port, "POST", "/api/files/cleanup-apply", {"dir": str(dl), "confirmed": True})
                self.assertEqual(st_app, 200)
                self.assertTrue(d_app["ok"])
                self.assertEqual(d_app["moved"], 4)
                self.assertTrue(d_app["rewind_snapshot_id"])
                undo_token = d_app["undo_token"]
                self.assertTrue(undo_token)

                organized_files = sorted(p.relative_to(dl).as_posix() for p in dl.rglob("*") if p.is_file())
                self.assertNotEqual(organized_files, original_files)
                self.assertTrue(any("/" in p for p in organized_files))

                # Undo denied without confirmed=true
                st_u_nc, _ = _http_json(host, port, "POST", "/api/files/cleanup-undo", {"undo_token": undo_token, "confirmed": False})
                self.assertEqual(st_u_nc, 403)

                # Undo approved -> restores exact original layout
                st_undo, d_undo = _http_json(host, port, "POST", "/api/files/cleanup-undo", {"undo_token": undo_token, "confirmed": True})
                self.assertEqual(st_undo, 200)
                self.assertTrue(d_undo["ok"])
                self.assertGreaterEqual(d_undo["files_restored"], 4)

                restored_files = sorted(p.relative_to(dl).as_posix() for p in dl.rglob("*") if p.is_file())
                self.assertEqual(restored_files, original_files)
            finally:
                srv_open.stop()

    def test_headless_chrome_files_tab_across_viewports(self) -> None:
        chrome_bin = _find_chrome()
        if not chrome_bin:
            self.skipTest("Chrome/Chromium binary not installed in this environment")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)
            base = root / "sios_home"
            docs = root / "docs"
            docs.mkdir(parents=True)
            note_file = docs / "alpha_design.txt"
            note_file.write_text("ProjectAlpha glass shell specification.", encoding="utf-8")

            dl = root / "Downloads"
            dl.mkdir(parents=True)
            (dl / "draft.txt").write_text("Draft notes", encoding="utf-8")
            (dl / "draft_dup.txt").write_text("Draft notes", encoding="utf-8")

            LocalFileIndex(base_dir=base).index_directory(docs)
            approving_broker = PermissionBroker(confirm=lambda _prompt: True, base_dir=base)
            srv = BreathShellServer(base_dir=base, permission_broker=approving_broker, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            url = srv.launch_url()

            proc, cdp = _open_cdp_session(chrome_bin, root / "chrome-profile")
            try:
                viewports = [
                    ("desktop", 1440, 900),
                    ("tablet", 1024, 768),
                    ("mobile", 390, 844),
                ]
                for label, vw, vh in viewports:
                    cdp.console_errors.clear()
                    cdp.page_errors.clear()
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": vw, "height": vh, "deviceScaleFactor": 1, "mobile": label == "mobile"},
                    )
                    cdp.call("Page.navigate", {"url": url})
                    cdp.eval_js(
                        """new Promise((resolve) => {
                            const check = () => {
                                if (document.readyState === "complete" && window.__siosControlCenter) return resolve(true);
                                setTimeout(check, 50);
                            };
                            check();
                        })"""
                    )

                    # Default landing view untouched (drawer hidden) & zero horizontal overflow
                    default_state = cdp.eval_js(
                        """(() => ({
                            drawerHidden: document.getElementById("control-center-drawer").hidden,
                            overflow: document.documentElement.scrollWidth > window.innerWidth + 2,
                        }))()"""
                    )
                    self.assertTrue(default_state["drawerHidden"], f"{label}: drawer should be hidden on load")
                    self.assertFalse(default_state["overflow"], f"{label}: unexpected horizontal overflow")

                    # Open Control Center and switch to Files tab
                    cdp.eval_js(
                        """(() => {
                            document.getElementById("btn-control-center").click();
                            document.querySelector('[data-cc-tab="files"]').click();
                            return true;
                        })()"""
                    )
                    tab_state = cdp.eval_js(
                        """(() => ({
                            panelHidden: document.querySelector('[data-cc-panel="files"]').hidden,
                            tabSelected: document.querySelector('[data-cc-tab="files"]').getAttribute("aria-selected"),
                        }))()"""
                    )
                    self.assertFalse(tab_state["panelHidden"], f"{label}: Files panel should be visible")
                    self.assertEqual(tab_state["tabSelected"], "true")

                    if label == "desktop":
                        # Drive FTS5 search, Open Anything inspect, and Cleanup preview/apply/undo
                        cdp.eval_js(
                            """(() => {
                                const inp = document.getElementById("cc-files-search-input");
                                inp.value = "ProjectAlpha";
                                document.getElementById("cc-files-search-form").dispatchEvent(new Event("submit", { cancelable: true }));
                                return true;
                            })()"""
                        )
                        search_results = 'document.getElementById("cc-files-search-results").textContent'
                        search_text = cdp.eval_js(
                            _wait_until_js(
                                f'{search_results}.includes("alpha_design.txt") || /No indexed|failed/i.test({search_results})',
                                search_results,
                            )
                        )
                        self.assertIn("alpha_design.txt", search_text)

                        cdp.eval_js(
                            f"""(() => {{
                                const inp = document.getElementById("cc-open-inspect-input");
                                inp.value = {json.dumps(str(note_file))};
                                document.getElementById("cc-open-inspect-form").dispatchEvent(new Event("submit", {{ cancelable: true }}));
                                return true;
                            }})()"""
                        )
                        inspect_result = 'document.getElementById("cc-open-inspect-result").textContent'
                        inspect_text = cdp.eval_js(
                            _wait_until_js(
                                f'{inspect_result}.trim() !== "" && !{inspect_result}.includes("Inspecting magic bytes")',
                                inspect_result,
                            )
                        )
                        self.assertIn("Detected: text", inspect_text)

                        cleanup_res = cdp.eval_js(
                            f"""(async () => {{
                                const pause = () => new Promise((r) => setTimeout(r, 25));
                                const waitFor = async (cond) => {{
                                    const start = Date.now();
                                    const ready = () => {{ try {{ return Boolean(cond()); }} catch (_e) {{ return false; }} }};
                                    while (!ready() && Date.now() - start < 10000) await pause();
                                }};
                                const shown = (elm) => elm && !elm.hidden && elm.getClientRects().length > 0;
                                const approve = document.getElementById("cc-confirm-approve-btn");
                                const status = document.getElementById("cc-cleanup-status");
                                document.getElementById("cc-cleanup-dir-input").value = {json.dumps(str(dl))};
                                document.getElementById("cc-cleanup-preview-btn").click();
                                await waitFor(() => {{
                                    const t = document.getElementById("cc-cleanup-result").textContent;
                                    return t.includes("Planned Moves") || t.includes("already organized") || t.includes("failed");
                                }});
                                const prevText = document.getElementById("cc-cleanup-result").textContent;
                                const applyDisabled = document.getElementById("cc-cleanup-apply-btn").disabled;
                                document.getElementById("cc-cleanup-apply-btn").click();
                                await waitFor(() => shown(approve));
                                document.getElementById("cc-confirm-approve-btn").click();
                                await waitFor(() => !shown(approve) && status.textContent.trim() !== "" && !status.hidden);
                                const applyStatus = status.textContent;
                                const undoDisabled = document.getElementById("cc-cleanup-undo-btn").disabled;
                                document.getElementById("cc-cleanup-undo-btn").click();
                                await waitFor(() => shown(approve));
                                document.getElementById("cc-confirm-approve-btn").click();
                                await waitFor(() => !shown(approve) && status.textContent !== applyStatus);
                                const undoStatus = status.textContent;
                                return {{ prevText, applyDisabled, applyStatus, undoDisabled, undoStatus }};
                            }})()"""
                        )
                        self.assertIn("2", cleanup_res["prevText"])
                        self.assertFalse(cleanup_res["applyDisabled"])
                        self.assertIn("Organized 2 file(s)", cleanup_res["applyStatus"])
                        self.assertFalse(cleanup_res["undoDisabled"])
                        self.assertIn("Restored", cleanup_res["undoStatus"])

                    self.assertEqual(cdp.console_errors, [], f"{label} console errors: {cdp.console_errors}")
                    self.assertEqual(cdp.page_errors, [], f"{label} page errors: {cdp.page_errors}")
            finally:
                cdp.close()
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except Exception:
                    proc.kill()
                    try:
                        proc.wait(timeout=10)
                    except Exception:
                        pass
                # Chrome starts its own session; make sure helper processes that still
                # write into the profile directory are gone before it is removed.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    pass
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        os.killpg(proc.pid, 0)
                    except Exception:
                        break
                    time.sleep(0.05)
                shutil.rmtree(root / "chrome-profile", ignore_errors=True)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
