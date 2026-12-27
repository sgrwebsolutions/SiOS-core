"""Comprehensive tests for Upgrade 39: Safe Share Privacy Scrubber & Offline Text Helper (ADR 0113)."""

from __future__ import annotations

import ast
import http.client
import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
import zlib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from sios.core.chat_router import route_chat_message
from sios.core.safe_share import (
    apply_bundle,
    create_clean_copy,
    inspect_share_privacy,
    request_bundle,
    undo_last_share,
)
from sios.core.text_helper import transform_text
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


def _make_synthetic_jpeg(*, with_exif: bool = True, with_com: bool = True) -> bytes:
    """Build a minimal valid JPEG byte stream with optional APP1 (EXIF+GPS) and COM."""
    parts = [b"\xff\xd8"]
    # APP0 JFIF
    jfif = b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    parts.append(b"\xff\xe0" + struct.pack(">H", len(jfif) + 2) + jfif)
    if with_exif:
        exif_body = b"Exif\x00\x00MM\x00*\x00\x00\x00\x08GPS\x88\x25LATLON"
        parts.append(b"\xff\xe1" + struct.pack(">H", len(exif_body) + 2) + exif_body)
    if with_com:
        com_body = b"Camera comment by Alex"
        parts.append(b"\xff\xfe" + struct.pack(">H", len(com_body) + 2) + com_body)
    # Minimal SOS + scan payload + EOI
    sos_hdr = b"\x01\x01\x00\x00\x3f\x00"
    parts.append(b"\xff\xda" + struct.pack(">H", len(sos_hdr) + 2) + sos_hdr)
    parts.append(b"\x11\x22\x33\x44\xff\xd9")
    return b"".join(parts)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_synthetic_png(*, with_meta: bool = True) -> bytes:
    """Build a minimal valid 1x1 PNG byte stream with optional tEXt and eXIf chunks."""
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    raw_scanline = b"\x00\xff\x00\x00"
    idat = _png_chunk(b"IDAT", zlib.compress(raw_scanline))
    iend = _png_chunk(b"IEND", b"")
    chunks = [sig, ihdr]
    if with_meta:
        chunks.append(_png_chunk(b"tEXt", b"Author\x00Alex"))
        chunks.append(_png_chunk(b"eXIf", b"MM\x00*GPS"))
    chunks.extend([idat, iend])
    return b"".join(chunks)


def _wait_js(cond_js: str, result_js: str, timeout_s: float = 8.0) -> str:
    return (
        "new Promise((resolve, reject) => {"
        f"  const deadline = Date.now() + {int(timeout_s * 1000)};"
        "  const tick = () => {"
        f"    try {{ if ({cond_js}) return resolve({result_js}); }} catch (e) {{}}"
        "    if (Date.now() > deadline) return reject(new Error('timeout'));"
        "    setTimeout(tick, 40);"
        "  };"
        "  tick();"
        "})"
    )


class TestSafeShareAndTextHelper(unittest.TestCase):
    def test_jpeg_and_png_metadata_inspect_clean_copy_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            pics = home / "Pictures"
            pics.mkdir(parents=True)

            # JPEG with EXIF/GPS + Comment
            jpg = pics / "holiday.jpg"
            orig_jpg = _make_synthetic_jpeg(with_exif=True, with_com=True)
            jpg.write_bytes(orig_jpg)

            rep = inspect_share_privacy(str(jpg), base_dir=base, home_dir=home)
            self.assertTrue(rep["ok"])
            self.assertTrue(rep["has_metadata"])
            self.assertIn("EXIF", rep["metadata_types"])
            self.assertIn("GPS/Location", rep["metadata_types"])
            self.assertIn("Comment", rep["metadata_types"])
            self.assertTrue(rep["confirm_token"])

            clean = create_clean_copy(rep["confirm_token"], base_dir=base, home_dir=home)
            self.assertTrue(clean["ok"])
            self.assertTrue(clean["original_untouched"])
            out_jpg = Path(clean["output_path"])
            self.assertTrue(out_jpg.exists())
            self.assertEqual(out_jpg.name, "holiday-clean.jpg")
            # Original completely untouched
            self.assertEqual(jpg.read_bytes(), orig_jpg)
            # Clean copy is valid JPEG without metadata
            clean_bytes = out_jpg.read_bytes()
            self.assertTrue(clean_bytes.startswith(b"\xff\xd8"))
            self.assertTrue(clean_bytes.endswith(b"\xff\xd9"))
            self.assertNotIn(b"Exif", clean_bytes)
            self.assertNotIn(b"Camera comment", clean_bytes)

            recheck = inspect_share_privacy(str(out_jpg), base_dir=base, home_dir=home)
            self.assertTrue(recheck["ok"])
            self.assertFalse(recheck["has_metadata"])
            self.assertEqual(recheck["metadata_types"], [])

            # Single-use token cannot be reused
            reuse = create_clean_copy(rep["confirm_token"], base_dir=base, home_dir=home)
            self.assertFalse(reuse["ok"])

            # Undo removes ONLY clean copy
            undone = undo_last_share(base_dir=base, home_dir=home)
            self.assertTrue(undone["ok"])
            self.assertFalse(out_jpg.exists())
            self.assertTrue(jpg.exists())
            self.assertEqual(jpg.read_bytes(), orig_jpg)

            # PNG with tEXt + eXIf
            png = pics / "diagram.png"
            orig_png = _make_synthetic_png(with_meta=True)
            png.write_bytes(orig_png)

            prep = inspect_share_privacy(str(png), base_dir=base, home_dir=home)
            self.assertTrue(prep["ok"])
            self.assertTrue(prep["has_metadata"])
            self.assertIn("PNG Text (tEXt)", prep["metadata_types"])
            self.assertIn("PNG EXIF", prep["metadata_types"])

            pclean = create_clean_copy(prep["confirm_token"], base_dir=base, home_dir=home)
            self.assertTrue(pclean["ok"])
            out_png = Path(pclean["output_path"])
            self.assertTrue(out_png.exists())
            self.assertEqual(png.read_bytes(), orig_png)
            self.assertTrue(out_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))

            precheck = inspect_share_privacy(str(out_png), base_dir=base, home_dir=home)
            self.assertTrue(precheck["ok"])
            self.assertFalse(precheck["has_metadata"])

            # Non-photo allowlisted file
            note = pics / "notes.txt"
            note.write_text("hello world", encoding="utf-8")
            nrep = inspect_share_privacy(str(note), base_dir=base, home_dir=home)
            self.assertTrue(nrep["ok"])
            self.assertEqual(nrep["kind"], "other")
            self.assertFalse(nrep["has_metadata"])
            self.assertIsNone(nrep["confirm_token"])

    def test_safe_zip_bundler_security_refusals_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            docs = home / "Documents"
            dl = home / "Downloads"
            ssh_dir = home / ".ssh"
            docs.mkdir(parents=True)
            dl.mkdir(parents=True)
            ssh_dir.mkdir(parents=True)

            f1 = docs / "report.txt"
            f2 = dl / "budget.csv"
            f1.write_text("ProjectAlpha report", encoding="utf-8")
            f2.write_text("item,cost\ncoffee,4", encoding="utf-8")

            secret = ssh_dir / "id_rsa"
            secret.write_text("PRIVATE KEY", encoding="utf-8")
            hidden = docs / ".hidden_note.txt"
            hidden.write_text("secret", encoding="utf-8")
            outside = root / "outside.txt"
            outside.write_text("outside", encoding="utf-8")
            sym = dl / "escape.txt"
            sym.symlink_to(outside)

            # Security refusals
            for bad in (str(secret), "/etc/passwd", str(hidden), str(sym), str(docs / ".." / ".ssh" / "id_rsa")):
                r_ins = inspect_share_privacy(bad, base_dir=base, home_dir=home)
                self.assertFalse(r_ins["ok"], f"Should refuse inspect on {bad}")
                r_bun = request_bundle([str(f1), bad], base_dir=base, home_dir=home)
                self.assertFalse(r_bun["ok"], f"Should refuse bundle containing {bad}")

            # Valid 2-file bundle
            prev = request_bundle([str(f1), str(f2)], bundle_name="ProjectAlpha", base_dir=base, home_dir=home)
            self.assertTrue(prev["ok"])
            self.assertTrue(prev["needs_confirm"])
            self.assertEqual(prev["file_count"], 2)
            tok = prev["confirm_token"]

            applied = apply_bundle(tok, base_dir=base, home_dir=home)
            self.assertTrue(applied["ok"])
            zip_path = Path(applied["output_path"])
            self.assertTrue(zip_path.exists())
            self.assertEqual(zip_path.parent, docs.resolve())
            self.assertTrue(zip_path.name.startswith("SiOS-Shared-ProjectAlpha"))

            with zipfile.ZipFile(zip_path, "r") as zf:
                names = zf.namelist()
                self.assertEqual(sorted(names), ["budget.csv", "report.txt"])
                for nm in names:
                    self.assertNotIn("..", nm)
                    self.assertNotIn("/", nm)

            # Token is single-use
            again = apply_bundle(tok, base_dir=base, home_dir=home)
            self.assertFalse(again["ok"])

            # Undo removes zip only, originals untouched
            undone = undo_last_share(base_dir=base, home_dir=home)
            self.assertTrue(undone["ok"])
            self.assertFalse(zip_path.exists())
            self.assertTrue(f1.exists())
            self.assertTrue(f2.exists())

    def test_offline_text_helper_all_four_modes(self) -> None:
        # 1. clean_text
        c = transform_text(
            "clean_text",
            "  “Hello” — Alex’s notes   \r\n\r\n\r\nLine two…  \r\n",
        )
        self.assertTrue(c["ok"])
        self.assertEqual(c["output"], '"Hello" - Alex\'s notes\n\nLine two...')

        # 2. extract_checklist
        ck = transform_text(
            "extract_checklist",
            "1. Buy milk\n- Pack charger\n* buy milk\n• Call Sam\n",
        )
        self.assertTrue(ck["ok"])
        self.assertEqual(ck["item_count"], 3)
        self.assertEqual(
            ck["output"],
            "- [ ] Buy milk\n- [ ] Pack charger\n- [ ] Call Sam",
        )

        # 3. summarize_stats
        st = transform_text("summarize_stats", "Alpha beta\n\nGamma delta epsilon\nZeta\nEta")
        self.assertTrue(st["ok"])
        self.assertEqual(st["word_count"], 7)
        self.assertEqual(st["line_count"], 5)
        self.assertEqual(st["reading_time_minutes"], 1)
        self.assertEqual(st["preview_lines"], ["Alpha beta", "Gamma delta epsilon", "Zeta"])

        # 4. redact_secrets
        raw_secret = (
            "Contact alex.smith@example.com or +1 (555) 234-5678. "
            "Token: ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234 and sk-proj_1234567890abcdef1234 "
            "with Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig and card 4532-1234-5678-9010."
        )
        rd = transform_text("redact_secrets", raw_secret)
        self.assertTrue(rd["ok"])
        self.assertEqual(rd["redactions"]["email"], 1)
        self.assertEqual(rd["redactions"]["phone"], 1)
        self.assertEqual(rd["redactions"]["token"], 3)
        self.assertEqual(rd["redactions"]["card"], 1)
        self.assertNotIn("alex.smith@example.com", rd["output"])
        self.assertNotIn("234-5678", rd["output"])
        self.assertNotIn("ghp_ABCD", rd["output"])
        self.assertNotIn("4532-1234", rd["output"])
        self.assertIn("[REDACTED_EMAIL]", rd["output"])
        self.assertIn("[REDACTED_PHONE]", rd["output"])
        self.assertIn("[REDACTED_TOKEN]", rd["output"])
        self.assertIn("[REDACTED_CARD]", rd["output"])

        # Invalid mode refused
        bad = transform_text("unknown_mode", "hi")
        self.assertFalse(bad["ok"])

    def test_http_auth_and_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            pics = home / "Pictures"
            docs = home / "Documents"
            pics.mkdir(parents=True)
            docs.mkdir(parents=True)

            jpg = pics / "pic.jpg"
            jpg.write_bytes(_make_synthetic_jpeg(with_exif=True, with_com=True))
            doc = docs / "memo.txt"
            doc.write_text("ProjectAlpha memo", encoding="utf-8")

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            token = srv.session_token
            try:
                def post(path: str, body: dict, auth: bool = True) -> tuple[int, dict]:
                    conn = http.client.HTTPConnection(host, port, timeout=5)
                    headers = {"Content-Type": "application/json", "Host": f"{host}:{port}"}
                    if auth:
                        headers["X-SiOS-Token"] = token
                    conn.request("POST", path, json.dumps(body).encode("utf-8"), headers)
                    resp = conn.getresponse()
                    raw = resp.read().decode("utf-8")
                    conn.close()
                    return resp.status, json.loads(raw)

                # Unauthenticated rejected
                st0, _ = post("/api/text/transform", {"mode": "clean_text", "text": "hi"}, auth=False)
                self.assertIn(st0, (401, 403))

                # Inspect -> Clean Copy -> Undo
                st1, r1 = post("/api/share/inspect", {"path": str(jpg)})
                self.assertEqual(st1, 200)
                self.assertTrue(r1["has_metadata"])

                st2, r2 = post("/api/share/clean-copy", {"confirm_token": r1["confirm_token"]})
                self.assertEqual(st2, 200)
                self.assertTrue(Path(r2["output_path"]).exists())

                st3, r3 = post("/api/share/undo", {})
                self.assertEqual(st3, 200)
                self.assertFalse(Path(r2["output_path"]).exists())

                # Bundle preview -> confirm -> undo
                st4, r4 = post("/api/share/bundle", {"paths": [str(jpg), str(doc)], "bundle_name": "Demo"})
                self.assertEqual(st4, 200)
                self.assertTrue(r4["needs_confirm"])

                st5, r5 = post("/api/share/bundle", {"confirm_token": r4["confirm_token"]})
                self.assertEqual(st5, 200)
                self.assertTrue(Path(r5["output_path"]).exists())

                st6, _ = post("/api/share/undo", {"batch_id": r5["batch_id"]})
                self.assertEqual(st6, 200)
                self.assertFalse(Path(r5["output_path"]).exists())

                # Text transform
                st7, r7 = post("/api/text/transform", {"mode": "redact_secrets", "text": "mail a@b.co"})
                self.assertEqual(st7, 200)
                self.assertIn("[REDACTED_EMAIL]", r7["output"])
            finally:
                srv.stop()

    def test_cli_commands_and_import_speed(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC_DIR)

        # Warm __pycache__ after edit, then measure CLI import speed <= 80 ms
        subprocess.run([sys.executable, "-c", "import sios.cli"], env=env, check=True)
        t_cmd = [
            sys.executable,
            "-c",
            "import time; t0=time.perf_counter(); import sios.cli; print((time.perf_counter()-t0)*1000)",
        ]
        out = subprocess.check_output(t_cmd, env=env, text=True).strip()
        ms = float(out)
        self.assertLessEqual(ms, 80.0, f"CLI import too slow: {ms:.2f} ms")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            pics = home / "Pictures"
            pics.mkdir(parents=True)
            jpg = pics / "snap.jpg"
            jpg.write_bytes(_make_synthetic_jpeg(with_exif=True, with_com=True))

            cli_env = dict(env)
            cli_env["SIOS_HOME"] = str(base)
            cli_env["HOME"] = str(home)

            p1 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "safe-share", str(jpg), "--clean-copy", "--json"],
                env=cli_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            d1 = json.loads(p1.stdout)
            self.assertTrue(d1["ok"])
            out_path = Path(d1["clean_copy"]["output_path"])
            self.assertTrue(out_path.exists())

            p2 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "safe-share", "--undo", "--json"],
                env=cli_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            self.assertFalse(out_path.exists())

            p3 = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "sios.cli",
                    "text-helper",
                    "extract_checklist",
                    "--text",
                    "1. First\n- Second",
                    "--json",
                ],
                env=cli_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p3.returncode, 0, p3.stderr)
            d3 = json.loads(p3.stdout)
            self.assertTrue(d3["ok"])
            self.assertEqual(d3["item_count"], 2)

    def test_chat_router_intents_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for phrase in ("check photo privacy", "strip metadata from photo"):
                r = route_chat_message(phrase, base_dir=base)
                self.assertTrue(r.handled, phrase)
                self.assertEqual(r.intent, "safe_share_privacy")
                self.assertEqual(r.suggested_tab, "privacy")
                self.assertFalse(r.data["mutated"])

            r_red = route_chat_message("redact sensitive info: email test@example.org", base_dir=base)
            self.assertTrue(r_red.handled)
            self.assertEqual(r_red.intent, "offline_text_helper")
            self.assertIn("[REDACTED_EMAIL]", r_red.reply)
            self.assertFalse(r_red.data["mutated"])

            r_chk = route_chat_message("turn this into a checklist: - Buy bread\n- Walk dog", base_dir=base)
            self.assertTrue(r_chk.handled)
            self.assertEqual(r_chk.intent, "offline_text_helper")
            self.assertIn("- [ ] Buy bread", r_chk.reply)
            self.assertFalse(r_chk.data["mutated"])

    def test_headless_chrome_lazy_card_and_xss_safety(self) -> None:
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
            pics = home / "Pictures"
            base.mkdir()
            pics.mkdir(parents=True)
            jpg = pics / "vacation.jpg"
            jpg.write_bytes(_make_synthetic_jpeg(with_exif=True, with_com=True))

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

                init = cdp.eval_js(
                    '(() => ({tabs: document.querySelectorAll(".cc-tab").length, fetches: (window.__ccFetchLog || []).slice()}))()'
                )
                self.assertEqual(init["tabs"], 12)
                eager_bad = [
                    u for u in init["fetches"] if "/api/share/" in u or "/api/text/" in u
                ]
                self.assertEqual(eager_bad, [], f"Unexpected eager fetches: {eager_bad}")

                # Open privacy tab and run Safe Share inspect -> clean copy -> undo
                cdp.eval_js('window.__siosControlCenter.openTab("privacy")')
                cdp.eval_js(
                    f'(() => {{ const i = document.getElementById("cc-share-path-input"); i.value = {json.dumps(str(jpg))}; document.getElementById("cc-share-inspect-btn").click(); }})()'
                )
                inspected = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-share-clean-btn") && !document.getElementById("cc-share-clean-btn").hidden',
                        'document.getElementById("cc-share-result-box").textContent',
                    )
                )
                self.assertIn("EXIF", inspected)

                cdp.eval_js('document.getElementById("cc-share-clean-btn").click()')
                cleaned_txt = cdp.eval_js(
                    _wait_js(
                        '(document.getElementById("cc-share-status-msg").textContent || "").includes("vacation-clean.jpg")',
                        'document.getElementById("cc-share-status-msg").textContent',
                    )
                )
                self.assertIn("vacation-clean.jpg", cleaned_txt)

                # Test Offline Text Helper with XSS payload
                cdp.eval_js(
                    '(() => {'
                    '  document.getElementById("cc-text-mode-select").value = "redact_secrets";'
                    '  document.getElementById("cc-text-helper-input").value = "<img src=x onerror=window.__xss=1> alex@example.com";'
                    '  document.getElementById("cc-text-helper-run-btn").click();'
                    '})()'
                )
                out_txt = cdp.eval_js(
                    _wait_js(
                        '(document.getElementById("cc-text-helper-output").textContent || "").includes("[REDACTED_EMAIL]")',
                        'document.getElementById("cc-text-helper-output").textContent',
                    )
                )
                self.assertIn("[REDACTED_EMAIL]", out_txt)
                self.assertNotIn("alex@example.com", out_txt)

                xss_check = cdp.eval_js(
                    '(() => ({xss: Boolean(window.__xss), errs: (window.__pageErrs || []).slice()}))()'
                )
                self.assertFalse(xss_check["xss"])
                self.assertEqual(xss_check["errs"], [])
            finally:
                try:
                    cdp.close()
                except Exception:
                    pass
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    pass
                srv.stop()

    def test_ast_python310_compat_function_length_and_manifest_integrity(self) -> None:
        targets = (
            REPO_ROOT / "src/sios/core/safe_share.py",
            REPO_ROOT / "src/sios/core/text_helper.py",
            REPO_ROOT / "src/sios/ui/share_text_api.py",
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

        cc_src = (REPO_ROOT / "src/sios/ui/web/control_center.js").read_text(encoding="utf-8")
        marker = "Safe Share & Offline Text Helper (ADR 0113"
        idx = cc_src.find(marker)
        self.assertGreater(idx, 0)
        self.assertNotIn("innerHTML", cc_src[idx:])

        res = verify_protected_core(root=REPO_ROOT)
        self.assertTrue(res["healthy"], f"Manifest unhealthy: {res}")
        self.assertEqual(res["mismatches"], [])
        self.assertEqual(res["missing_files"], [])


if __name__ == "__main__":
    unittest.main()
