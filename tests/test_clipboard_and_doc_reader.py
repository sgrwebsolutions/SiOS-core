"""Tests for Privacy-First Clipboard Helper and Offline Everyday Document & PDF Reader (ADR 0116)."""

from __future__ import annotations

import ast
import json
import os
import signal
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
from unittest import mock

from sios.core.chat_router import route_chat_message
from sios.core.clipboard_vault import (
    MAX_CLIPBOARD_ITEMS,
    MAX_ITEM_BYTES,
    add_clipboard_item,
    clean_paste_text,
    delete_clipboard_item,
    execute_clear_clipboard,
    list_clipboard_items,
    looks_sensitive,
    preview_clear_clipboard,
    set_clipboard_paused,
    toggle_pin_item,
)
from sios.core.doc_reader import (
    execute_export_text,
    inspect_document,
    preview_export_text,
)
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_minimal_docx(path: Path, paragraphs: list[str]) -> None:
    body = "".join(
        f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    with zipfile.ZipFile(str(path), "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", xml.encode("utf-8"))


def _make_minimal_odt(path: Path, paragraphs: list[str]) -> None:
    body = "".join(f"<text:p>{p}</text:p>" for p in paragraphs)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
        f"<office:body><office:text>{body}</office:text></office:body>"
        "</office:document-content>"
    )
    with zipfile.ZipFile(str(path), "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("content.xml", xml.encode("utf-8"))


def _make_minimal_pdf(path: Path, text: str) -> None:
    safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET".encode("latin-1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        b"4 0 obj\n<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(bytes(out))


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict | None = None,
) -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["X-SiOS-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return err.code, payload


def _wait_js(expr: str, expected: str = "true", timeout_ms: int = 5000) -> str:
    return (
        f"new Promise((resolve) => {{"
        f"const t0 = Date.now();"
        f"(function tick() {{"
        f"  try {{ if (String({expr}) === {json.dumps(expected)}) {{ resolve(true); return; }} }} catch (e) {{}}"
        f"  if (Date.now() - t0 > {timeout_ms}) {{ resolve(false); return; }}"
        f"  setTimeout(tick, 40);"
        f"}})();"
        f"}})"
    )


class TestClipboardVault(unittest.TestCase):
    def test_add_dedup_search_pin_delete_and_0600_perms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r1 = add_clipboard_item("ProjectAlpha meeting notes", base_dir=base)
            self.assertTrue(r1["ok"] and r1["saved"])
            id1 = r1["item"]["id"]

            r2 = add_clipboard_item("Grocery list: apples, bread", base_dir=base)
            self.assertTrue(r2["ok"] and r2["saved"])
            id2 = r2["item"]["id"]

            # Deduplicate moves item to top
            r1_dup = add_clipboard_item("ProjectAlpha meeting notes", base_dir=base)
            self.assertTrue(r1_dup["ok"] and r1_dup["deduplicated"])
            listed = list_clipboard_items(base_dir=base)
            self.assertEqual(listed["total_count"], 2)
            self.assertEqual(listed["items"][0]["id"], id1)

            # Pin item 2 -> pinned items sort first
            pin_res = toggle_pin_item(id2, base_dir=base)
            self.assertTrue(pin_res["ok"] and pin_res["pinned"])
            listed2 = list_clipboard_items(base_dir=base)
            self.assertEqual(listed2["items"][0]["id"], id2)
            self.assertEqual(list_clipboard_items(pinned_only=True, base_dir=base)["count"], 1)

            # Search
            found = list_clipboard_items(query="ProjectAlpha", base_dir=base)
            self.assertEqual(found["count"], 1)
            self.assertEqual(found["items"][0]["id"], id1)

            # Delete
            del_res = delete_clipboard_item(id1, base_dir=base)
            self.assertTrue(del_res["ok"])
            self.assertEqual(del_res["remaining_count"], 1)

            # File permissions 0o600
            hist_file = base / "clipboard_history.json"
            mode = stat.S_IMODE(os.stat(hist_file).st_mode)
            self.assertEqual(mode, 0o600)

    def test_sensitive_auto_skip_pause_cleaner_and_limits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            samples = [
                "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA...",
                "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.aaaaaaaaaaaa.bbbbbbbbbbbb",
                "sk-proj-1234567890abcdefghijklmnopqrstuvwxyz",
                "password=SuperSecretValue123!",
                "passphrase: my-vault-secret",
            ]
            for s in samples:
                self.assertTrue(looks_sensitive(s), f"Should detect sensitive: {s[:30]}")
                res = add_clipboard_item(s, base_dir=base)
                self.assertTrue(res["ok"])
                self.assertFalse(res["saved"])
                self.assertTrue(res["skipped_sensitive"])
            self.assertEqual(list_clipboard_items(base_dir=base)["total_count"], 0)

            # Pause toggle
            p_on = set_clipboard_paused(True, base_dir=base)
            self.assertTrue(p_on["paused"])
            skipped = add_clipboard_item("Normal text while paused", base_dir=base)
            self.assertFalse(skipped["saved"])
            self.assertTrue(skipped["paused"])
            set_clipboard_paused(False, base_dir=base)

            # URL tracking-parameter cleaner
            dirty = (
                "Check this out: https://example.com/article?id=42&utm_source=news&utm_medium=email&fbclid=abc&gclid=xyz&mc_cid=1&mc_eid=2#top   \n"
                "\n\n\nSecond line with trailing spaces   "
            )
            cleaned = clean_paste_text(dirty)
            self.assertIn("https://example.com/article?id=42#top", cleaned)
            self.assertNotIn("utm_source", cleaned)
            self.assertNotIn("fbclid", cleaned)
            self.assertNotIn("gclid", cleaned)
            self.assertNotIn("mc_cid", cleaned)
            self.assertNotIn("mc_eid", cleaned)
            self.assertNotIn("\n\n\n", cleaned)

            added_clean = add_clipboard_item(dirty, clean=True, base_dir=base)
            self.assertTrue(added_clean["saved"])
            self.assertEqual(added_clean["item"]["text"], cleaned)

            # 64 KiB cap
            huge = "a" * (MAX_ITEM_BYTES + 10)
            res_huge = add_clipboard_item(huge, base_dir=base)
            self.assertFalse(res_huge["ok"])

            # 50 items cap
            for idx in range(MAX_CLIPBOARD_ITEMS + 5):
                add_clipboard_item(f"Clip item #{idx}", base_dir=base)
            self.assertEqual(list_clipboard_items(base_dir=base)["total_count"], MAX_CLIPBOARD_ITEMS)

    def test_two_step_clear_clipboard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r1 = add_clipboard_item("Keep pinned", base_dir=base)
            toggle_pin_item(r1["item"]["id"], base_dir=base)
            add_clipboard_item("Unpinned 1", base_dir=base)
            add_clipboard_item("Unpinned 2", base_dir=base)

            prev = preview_clear_clipboard(include_pinned=False, base_dir=base)
            self.assertTrue(prev["ok"])
            self.assertEqual(prev["count"], 2)
            tok = prev["confirm_token"]

            exec_res = execute_clear_clipboard(tok, base_dir=base)
            self.assertTrue(exec_res["ok"])
            self.assertEqual(exec_res["cleared_count"], 2)
            self.assertEqual(exec_res["remaining_count"], 1)

            # Replay rejected (single-use)
            replay = execute_clear_clipboard(tok, base_dir=base)
            self.assertFalse(replay["ok"])
            self.assertTrue(replay["refused"])

            # Clear including pinned
            prev_all = preview_clear_clipboard(include_pinned=True, base_dir=base)
            self.assertEqual(prev_all["count"], 1)
            exec_all = execute_clear_clipboard(prev_all["confirm_token"], base_dir=base)
            self.assertTrue(exec_all["ok"])
            self.assertEqual(exec_all["remaining_count"], 0)


class TestDocReader(unittest.TestCase):
    def test_allowlist_refuses_sensitive_symlinks_traversal_and_hidden(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            base = root / "sios_home"
            docs = home / "Documents"
            docs.mkdir(parents=True)
            base.mkdir(parents=True)

            # /etc/passwd refused
            r_etc = inspect_document("/etc/passwd", base_dir=base, home_dir=home)
            self.assertFalse(r_etc["ok"])
            self.assertTrue(r_etc["refused"])

            # Hidden file refused
            hidden = docs / ".secret.txt"
            hidden.write_text("hidden", encoding="utf-8")
            r_hid = inspect_document(str(hidden), base_dir=base, home_dir=home)
            self.assertFalse(r_hid["ok"])

            # Symlink refused
            real_f = docs / "real.txt"
            real_f.write_text("hello", encoding="utf-8")
            sym = docs / "link.txt"
            sym.symlink_to(real_f)
            r_sym = inspect_document(str(sym), base_dir=base, home_dir=home)
            self.assertFalse(r_sym["ok"])

            # Traversal refused
            r_trav = inspect_document(str(docs / ".." / "Documents" / "real.txt"), base_dir=base, home_dir=home)
            self.assertFalse(r_trav["ok"])

            # Outside allowlisted user folders refused
            outside = home / "OtherFolder"
            outside.mkdir()
            of = outside / "note.txt"
            of.write_text("nope", encoding="utf-8")
            r_out = inspect_document(str(of), base_dir=base, home_dir=home)
            self.assertFalse(r_out["ok"])

    def test_text_markdown_html_docx_odt_zipbomb_and_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            base = root / "sios_home"
            docs = home / "Documents"
            docs.mkdir(parents=True)
            base.mkdir(parents=True)

            # Markdown / text
            md = docs / "plan.md"
            md.write_text("# ProjectAlpha\n\nAlex plans offline reading.", encoding="utf-8")
            r_md = inspect_document(str(md), base_dir=base, home_dir=home)
            self.assertTrue(r_md["ok"])
            self.assertEqual(r_md["format"], "md")
            self.assertIn("ProjectAlpha", r_md["extracted_text"])
            self.assertGreaterEqual(r_md["word_count"], 5)

            # HTML strips script/style
            html_f = docs / "page.html"
            html_f.write_text(
                "<html><head><style>body{color:red}</style><script>alert(1)</script></head>"
                "<body><h1>Hello</h1><p>Clean paragraph.</p></body></html>",
                encoding="utf-8",
            )
            r_html = inspect_document(str(html_f), base_dir=base, home_dir=home)
            self.assertTrue(r_html["ok"])
            self.assertIn("Clean paragraph.", r_html["extracted_text"])
            self.assertNotIn("alert(1)", r_html["extracted_text"])
            self.assertNotIn("color:red", r_html["extracted_text"])

            # Minimal valid .docx
            docx_f = docs / "brief.docx"
            _make_minimal_docx(docx_f, ["ProjectAlpha Summary", "All local and offline."])
            r_docx = inspect_document(str(docx_f), base_dir=base, home_dir=home)
            self.assertTrue(r_docx["ok"])
            self.assertIn("ProjectAlpha Summary", r_docx["extracted_text"])
            self.assertIn("All local and offline.", r_docx["extracted_text"])

            # Minimal valid .odt
            odt_f = docs / "memo.odt"
            _make_minimal_odt(odt_f, ["OpenDocument memo text"])
            r_odt = inspect_document(str(odt_f), base_dir=base, home_dir=home)
            self.assertTrue(r_odt["ok"])
            self.assertIn("OpenDocument memo text", r_odt["extracted_text"])

            # Zip-bomb cap (> 10 MiB uncompressed XML refused)
            bomb = docs / "bomb.docx"
            big_xml = "<w:document>" + ("A" * (11 * 1024 * 1024)) + "</w:document>"
            with zipfile.ZipFile(str(bomb), "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("word/document.xml", big_xml.encode("utf-8"))
            r_bomb = inspect_document(str(bomb), base_dir=base, home_dir=home)
            self.assertFalse(r_bomb["ok"])
            self.assertIn("safety limit", r_bomb["error"].lower())

            # PDF extraction (real pdftotext if installed, plus graceful missing fallback)
            pdf_f = docs / "sample.pdf"
            _make_minimal_pdf(pdf_f, "Hello ProjectAlpha PDF")
            r_pdf = inspect_document(str(pdf_f), base_dir=base, home_dir=home)
            self.assertTrue(r_pdf["ok"])
            self.assertEqual(r_pdf["format"], "pdf")
            self.assertEqual(r_pdf["pages"], 1)
            self.assertIn("Hello ProjectAlpha PDF", r_pdf["extracted_text"])

            with mock.patch("sios.core.doc_reader.shutil.which", return_value=None):
                r_fallback = inspect_document(str(pdf_f), base_dir=base, home_dir=home)
                self.assertTrue(r_fallback["ok"])
                self.assertIn("poppler-utils", str(r_fallback.get("warning") or ""))

    def test_two_step_collision_safe_txt_export(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            base = root / "sios_home"
            docs = home / "Documents"
            docs.mkdir(parents=True)
            base.mkdir(parents=True)

            docx_f = docs / "report.docx"
            _make_minimal_docx(docx_f, ["Line one", "Line two"])

            prev1 = preview_export_text(str(docx_f), base_dir=base, home_dir=home)
            self.assertTrue(prev1["ok"])
            self.assertFalse(prev1["overwrites_original"])
            tok1 = prev1["confirm_token"]

            res1 = execute_export_text(tok1, base_dir=base, home_dir=home)
            self.assertTrue(res1["ok"])
            out1 = Path(res1["output_path"])
            self.assertTrue(out1.is_file())
            self.assertEqual(stat.S_IMODE(os.stat(out1).st_mode), 0o600)
            self.assertIn("Line one", out1.read_text(encoding="utf-8"))

            # Single-use replay rejected
            self.assertFalse(execute_export_text(tok1, base_dir=base, home_dir=home)["ok"])

            # Second export chooses collision-safe name
            prev2 = preview_export_text(str(docx_f), base_dir=base, home_dir=home)
            res2 = execute_export_text(prev2["confirm_token"], base_dir=base, home_dir=home)
            self.assertTrue(res2["ok"])
            self.assertNotEqual(res1["output_path"], res2["output_path"])
            self.assertTrue(Path(res2["output_path"]).is_file())


class TestApiCliChatAndUi(unittest.TestCase):
    def test_authenticated_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            docs = home / "Documents"
            base.mkdir()
            docs.mkdir(parents=True)
            sample = docs / "notes.txt"
            sample.write_text("Alpha beta gamma delta", encoding="utf-8")

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            url_base = f"http://{host}:{port}"
            tok = srv.session_token
            try:
                # Unauthenticated rejected
                st_unauth, _ = _http_json(f"{url_base}/api/clipboard", method="GET", token=None)
                self.assertEqual(st_unauth, 403)
                st_unauth2, _ = _http_json(
                    f"{url_base}/api/doc/inspect",
                    method="POST",
                    token=None,
                    body={"path": str(sample)},
                )
                self.assertEqual(st_unauth2, 403)

                # Clipboard add / list / search / pin / pause / delete / two-step clear
                st, add_r = _http_json(
                    f"{url_base}/api/clipboard/add",
                    method="POST",
                    token=tok,
                    body={"text": "https://example.com/?a=1&utm_source=x", "clean": True},
                )
                self.assertEqual(st, 200)
                self.assertTrue(add_r["saved"])
                clip_id = add_r["item"]["id"]
                self.assertEqual(add_r["item"]["text"], "https://example.com/?a=1")

                st, list_r = _http_json(f"{url_base}/api/clipboard?q=example", method="GET", token=tok)
                self.assertEqual(st, 200)
                self.assertEqual(list_r["count"], 1)

                st, pin_r = _http_json(
                    f"{url_base}/api/clipboard/pin", method="POST", token=tok, body={"item_id": clip_id}
                )
                self.assertEqual(st, 200)
                self.assertTrue(pin_r["pinned"])

                st, pause_r = _http_json(
                    f"{url_base}/api/clipboard/pause", method="POST", token=tok, body={"paused": True}
                )
                self.assertEqual(st, 200)
                self.assertTrue(pause_r["paused"])
                _http_json(f"{url_base}/api/clipboard/pause", method="POST", token=tok, body={"paused": False})

                st, prev_clr = _http_json(
                    f"{url_base}/api/clipboard/clear/preview",
                    method="POST",
                    token=tok,
                    body={"include_pinned": True},
                )
                self.assertEqual(st, 200)
                st, run_clr = _http_json(
                    f"{url_base}/api/clipboard/clear/run",
                    method="POST",
                    token=tok,
                    body={"confirm_token": prev_clr["confirm_token"]},
                )
                self.assertEqual(st, 200)
                self.assertEqual(run_clr["cleared_count"], 1)

                st, add2 = _http_json(
                    f"{url_base}/api/clipboard/add", method="POST", token=tok, body={"text": "Temp clip"}
                )
                st, del_r = _http_json(
                    f"{url_base}/api/clipboard/delete",
                    method="POST",
                    token=tok,
                    body={"item_id": add2["item"]["id"]},
                )
                self.assertEqual(st, 200)
                self.assertEqual(del_r["remaining_count"], 0)

                # Document inspect & two-step export
                st, doc_r = _http_json(
                    f"{url_base}/api/doc/inspect",
                    method="POST",
                    token=tok,
                    body={"path": str(sample)},
                )
                self.assertEqual(st, 200)
                self.assertEqual(doc_r["word_count"], 4)

                st, exp_prev = _http_json(
                    f"{url_base}/api/doc/export/preview",
                    method="POST",
                    token=tok,
                    body={"source_path": str(sample)},
                )
                self.assertEqual(st, 200)
                st, exp_run = _http_json(
                    f"{url_base}/api/doc/export/run",
                    method="POST",
                    token=tok,
                    body={"confirm_token": exp_prev["confirm_token"]},
                )
                self.assertEqual(st, 200)
                self.assertTrue(Path(exp_run["output_path"]).is_file())
            finally:
                srv.stop()

    def test_cli_clip_and_read_doc_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            doc = base / "hello.md"
            doc.write_text("# Hello\nOffline CLI check.", encoding="utf-8")

            env = dict(os.environ)
            env["SIOS_HOME"] = str(base)
            env["PYTHONPATH"] = str(REPO_ROOT / "src")

            p_add = subprocess.run(
                [sys.executable, "-m", "sios.cli", "clip", "add", "--text", "CLI clip one", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_add.returncode, 0, p_add.stderr)
            self.assertTrue(json.loads(p_add.stdout)["saved"])

            p_list = subprocess.run(
                [sys.executable, "-m", "sios.cli", "clip", "list", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_list.returncode, 0, p_list.stderr)
            self.assertEqual(json.loads(p_list.stdout)["total_count"], 1)

            p_doc = subprocess.run(
                [sys.executable, "-m", "sios.cli", "read-doc", str(doc), "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_doc.returncode, 0, p_doc.stderr)
            parsed_doc = json.loads(p_doc.stdout)
            self.assertTrue(parsed_doc["ok"])
            self.assertIn("Offline CLI check.", parsed_doc["extracted_text"])

    def test_chat_router_intents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            add_clipboard_item("ProjectAlpha launch checklist", base_dir=base)
            doc = base / "readme.txt"
            doc.write_text("Plain English offline doc content.", encoding="utf-8")

            r_hist = route_chat_message("show my clipboard history", base_dir=base)
            self.assertIsNotNone(r_hist)
            self.assertEqual(r_hist.intent, "clipboard_history")
            self.assertFalse(r_hist.data["mutated"])

            r_search = route_chat_message("search clipboard for ProjectAlpha", base_dir=base)
            self.assertIsNotNone(r_search)
            self.assertEqual(r_search.intent, "clipboard_search")
            self.assertIn("ProjectAlpha", r_search.reply)

            r_clear = route_chat_message("clear my clipboard", base_dir=base)
            self.assertIsNotNone(r_clear)
            self.assertEqual(r_clear.intent, "clipboard_clear_preview")

            r_doc = route_chat_message(f"what's inside {doc}", base_dir=base)
            self.assertIsNotNone(r_doc)
            self.assertEqual(r_doc.intent, "doc_reader_inspect")
            self.assertIn("Plain English offline doc content.", r_doc.reply)

            r_help = route_chat_message("read document", base_dir=base)
            self.assertIsNotNone(r_help)
            self.assertEqual(r_help.intent, "doc_reader_help")

    def test_headless_chrome_lazy_cards_and_dom_safety(self) -> None:
        from tests.test_hybrid_mode_and_live_setup import (
            _FETCH_LOG,
            _find_chrome,
            _open_cdp_session,
        )

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()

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
                cdp.call("Page.navigate", {"url": srv.launch_url()})
                ready = cdp.eval_js(
                    _wait_js('Boolean(document.readyState === "complete" && window.__siosControlCenter)', "true")
                )
                self.assertTrue(ready)
                time.sleep(0.35)

                init = cdp.eval_js(
                    '(() => ({tabs: document.querySelectorAll(".cc-tab").length, fetches: (window.__ccFetchLog || []).slice()}))()'
                )
                self.assertEqual(init["tabs"], 12)
                eager = [u for u in init["fetches"] if "/api/clipboard" in u or "/api/doc" in u]
                self.assertEqual(eager, [], f"Unexpected eager fetches on initial load: {eager}")

                # Open Rewind & Focus tab -> triggers lazy /api/clipboard
                cdp.eval_js('window.__siosControlCenter.openTab("rewind")')
                clip_ok = cdp.eval_js(
                    _wait_js(
                        '(document.getElementById("cc-clip-vault-box").textContent || "").includes("clipboard")',
                        "true",
                    )
                )
                self.assertTrue(clip_ok)

                # Open Files tab -> doc reader card present cleanly
                cdp.eval_js('window.__siosControlCenter.openTab("files")')
                doc_ok = cdp.eval_js(
                    _wait_js(
                        'Boolean(document.getElementById("cc-doc-reader-card") && document.getElementById("cc-doc-inspect-btn"))',
                        "true",
                    )
                )
                self.assertTrue(doc_ok)

                errs = cdp.eval_js("window.__pageErrs || []")
                self.assertEqual(errs, [], f"Unexpected console/page errors: {errs}")
            finally:
                try:
                    cdp.close()
                except Exception:
                    pass
                try:
                    proc.terminate()
                    proc.wait(timeout=10)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=10)
                    except Exception:
                        pass
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    pass
                srv.stop()

    def test_ast_python310_compat_function_length_and_manifest(self) -> None:
        targets = (
            REPO_ROOT / "src/sios/core/clipboard_vault.py",
            REPO_ROOT / "src/sios/core/doc_reader.py",
            REPO_ROOT / "src/sios/ui/clip_doc_api.py",
        )
        for path in targets:
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(path), feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    length = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(
                        length,
                        250,
                        f"{path.name}:{node.name} is {length} lines (> 250)",
                    )

        js_src = (REPO_ROOT / "src/sios/ui/web/control_center.js").read_text(encoding="utf-8")
        marker = js_src.index("Upgrade 42: Privacy-First Clipboard Helper")
        self.assertNotIn("innerHTML", js_src[marker:])

        report = verify_protected_core(root=REPO_ROOT)
        self.assertTrue(report["healthy"], f"Manifest unhealthy: {report}")
        self.assertEqual(report.get("mismatches", []), [])
        self.assertEqual(report.get("extras", []), [])
        self.assertEqual(report.get("missing_from_disk", []), [])


if __name__ == "__main__":
    unittest.main()
