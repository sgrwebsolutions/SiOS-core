"""Tests for Plain-English Safe Batch File Renamer & Photo Quick-Fixer (ADR 0119)."""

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
from pathlib import Path

from sios.core.batch_renamer import (
    execute_batch_rename,
    get_rename_history,
    preview_batch_rename,
    undo_batch_rename,
)
from sios.core.chat_router import route_chat_message
from sios.core.image_helper import (
    execute_image_fix,
    inspect_image,
    preview_image_fix,
    undo_image_fix,
)
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_minimal_png(path: Path, width: int = 32, height: int = 24) -> None:
    try:
        from PIL import Image

        img = Image.new("RGBA", (width, height), (40, 120, 220, 200))
        img.save(str(path), format="PNG")
        return
    except Exception:
        pass
    # Minimal PNG header with IHDR chunk for pure-Python header test
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    path.write_bytes(sig + ihdr)


def _make_minimal_jpeg(path: Path, width: int = 64, height: int = 40) -> None:
    try:
        from PIL import Image

        img = Image.new("RGB", (width, height), (210, 90, 45))
        img.save(str(path), format="JPEG", quality=95)
        return
    except Exception:
        pass
    # Minimal JPEG SOI + SOF0 + EOI
    sof0_body = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof0_body) + 2) + sof0_body
    path.write_bytes(b"\xff\xd8" + sof0 + b"\xff\xd9")


def _make_minimal_gif(path: Path, width: int = 18, height: int = 14) -> None:
    path.write_bytes(b"GIF89a" + struct.pack("<HH", width, height) + b"\x00\x00\x00")


def _make_minimal_bmp(path: Path, width: int = 28, height: int = 20) -> None:
    header = b"BM" + struct.pack("<IHHI", 54, 0, 0, 54)
    dib = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, 0, 0, 0, 0, 0)
    path.write_bytes(header + dib)


def _http_req(
    host: str,
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    token: str | None = None,
) -> tuple[int, dict]:
    conn = http.client.HTTPConnection(host, port, timeout=10)
    headers: dict[str, str] = {"Content-Type": "application/json", "Origin": f"http://{host}:{port}"}
    if token is not None:
        headers["X-SiOS-Token"] = token
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    conn.request(method, path, body=raw if method == "POST" else None, headers=headers)
    resp = conn.getresponse()
    data = json.loads(resp.read().decode("utf-8") or "{}")
    conn.close()
    return resp.status, data


class TestBatchRenamerAndImageHelper(unittest.TestCase):
    def test_batch_renamer_allowlist_and_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            docs = home / "Documents"
            hidden = docs / ".secret_dir"
            base.mkdir()
            docs.mkdir(parents=True)
            hidden.mkdir()

            # Outside allowlist (/etc)
            r_etc = preview_batch_rename("/etc", "clean_names", sios_home=base, home_dir=home)
            self.assertFalse(r_etc["ok"])

            # Path traversal
            r_trav = preview_batch_rename(
                str(docs / ".." / "Documents"), "clean_names", sios_home=base, home_dir=home
            )
            self.assertFalse(r_trav["ok"])

            # Hidden folder
            r_hid = preview_batch_rename(hidden, "clean_names", sios_home=base, home_dir=home)
            self.assertFalse(r_hid["ok"])

            # Symlinked folder
            sym_dir = docs / "sym_folder"
            sym_dir.symlink_to(docs)
            r_sym = preview_batch_rename(sym_dir, "clean_names", sios_home=base, home_dir=home)
            self.assertFalse(r_sym["ok"])

            # Hidden files and symlink files inside an allowlisted folder are skipped
            (docs / ".hidden.txt").write_text("x", encoding="utf-8")
            (docs / "Real File!.txt").write_text("ok", encoding="utf-8")
            (docs / "link.txt").symlink_to(docs / "Real File!.txt")
            r_ok = preview_batch_rename(docs, "clean_names", sios_home=base, home_dir=home)
            self.assertTrue(r_ok["ok"])
            self.assertEqual(r_ok["changed_count"], 1)
            self.assertEqual(r_ok["changes"][0]["new_name"], "real-file.txt")

    def test_batch_renamer_all_rules_collisions_swap_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            pics = home / "Pictures" / "vacation"
            base.mkdir()
            pics.mkdir(parents=True)

            # 1. clean_names + collision safety (two files sanitize to same stem + existing clean file)
            (pics / "beach.txt").write_text("orig-clean", encoding="utf-8")
            (pics / "Beach!!.txt").write_text("messy-1", encoding="utf-8")
            (pics / "BEACH___.txt").write_text("messy-2", encoding="utf-8")

            prev = preview_batch_rename(pics, "clean_names", sios_home=base, home_dir=home)
            self.assertTrue(prev["ok"])
            self.assertEqual(prev["changed_count"], 2)
            new_names = sorted(c["new_name"] for c in prev["changes"])
            self.assertEqual(new_names, ["beach-2.txt", "beach-3.txt"])

            tok = prev["confirm_token"]
            run = execute_batch_rename(tok, sios_home=base, home_dir=home)
            self.assertTrue(run["ok"])
            self.assertEqual(run["renamed_count"], 2)
            self.assertEqual((pics / "beach.txt").read_text(encoding="utf-8"), "orig-clean")

            # Single-use token cannot be replayed
            replay = execute_batch_rename(tok, sios_home=base, home_dir=home)
            self.assertFalse(replay["ok"])

            # Undo restores exact original names
            undone = undo_batch_rename(run["batch_id"], sios_home=base, home_dir=home)
            self.assertTrue(undone["ok"])
            self.assertTrue((pics / "Beach!!.txt").exists())
            self.assertTrue((pics / "BEACH___.txt").exists())

            # 2. find_replace, prefix, suffix, number_sequence
            f2 = home / "Documents" / "proj"
            f2.mkdir(parents=True)
            (f2 / "alpha_draft.md").write_text("a", encoding="utf-8")
            (f2 / "beta_draft.md").write_text("b", encoding="utf-8")

            p_fr = preview_batch_rename(
                f2, "find_replace", find="draft", replace="final", sios_home=base, home_dir=home
            )
            self.assertTrue(p_fr["ok"])
            self.assertEqual(sorted(c["new_name"] for c in p_fr["changes"]), ["alpha_final.md", "beta_final.md"])

            p_pre = preview_batch_rename(f2, "prefix", prefix="2026-", sios_home=base, home_dir=home)
            self.assertTrue(p_pre["ok"])
            self.assertEqual(sorted(c["new_name"] for c in p_pre["changes"]), ["2026-alpha_draft.md", "2026-beta_draft.md"])

            p_suf = preview_batch_rename(f2, "suffix", suffix="-v2", sios_home=base, home_dir=home)
            self.assertTrue(p_suf["ok"])
            self.assertEqual(sorted(c["new_name"] for c in p_suf["changes"]), ["alpha_draft-v2.md", "beta_draft-v2.md"])

            p_num = preview_batch_rename(
                f2, "number_sequence", base="trip", start=1, pad=2, sios_home=base, home_dir=home
            )
            self.assertTrue(p_num["ok"])
            self.assertEqual(sorted(c["new_name"] for c in p_num["changes"]), ["trip-01.md", "trip-02.md"])

            # 3. Swap-safe two-phase rename (item-02 -> item-01, item-01 -> item-02 via clean shift)
            f3 = home / "Documents" / "swap"
            f3.mkdir(parents=True)
            (f3 / "item-02.txt").write_text("second", encoding="utf-8")
            (f3 / "item-03.txt").write_text("third", encoding="utf-8")
            p_sw = preview_batch_rename(
                f3, "number_sequence", base="item", start=1, pad=2, sios_home=base, home_dir=home
            )
            self.assertTrue(p_sw["ok"])
            r_sw = execute_batch_rename(p_sw["confirm_token"], sios_home=base, home_dir=home)
            self.assertTrue(r_sw["ok"])
            self.assertEqual((f3 / "item-01.txt").read_text(encoding="utf-8"), "second")
            self.assertEqual((f3 / "item-02.txt").read_text(encoding="utf-8"), "third")
            u_sw = undo_batch_rename(r_sw["batch_id"], sios_home=base, home_dir=home)
            self.assertTrue(u_sw["ok"])
            self.assertEqual((f3 / "item-02.txt").read_text(encoding="utf-8"), "second")
            self.assertEqual((f3 / "item-03.txt").read_text(encoding="utf-8"), "third")

            hist = get_rename_history(sios_home=base)
            self.assertTrue(hist["ok"])
            self.assertGreaterEqual(hist["count"], 2)

    def test_image_helper_headers_allowlist_transforms_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            pics = home / "Pictures"
            base.mkdir()
            pics.mkdir(parents=True)

            # Allowlist refusal
            self.assertFalse(inspect_image("/etc/hosts", sios_home=base, home_dir=home)["ok"])

            png = pics / "sample.png"
            jpg = pics / "photo.jpg"
            gif = pics / "anim.gif"
            bmp = pics / "icon.bmp"
            _make_minimal_png(png, 80, 40)
            _make_minimal_jpeg(jpg, 120, 60)
            _make_minimal_gif(gif, 18, 14)
            _make_minimal_bmp(bmp, 28, 20)

            for fpath, exp_fmt, exp_w, exp_h in (
                (png, "PNG", 80, 40),
                (jpg, "JPEG", 120, 60),
                (gif, "GIF", 18, 14),
                (bmp, "BMP", 28, 20),
            ):
                info = inspect_image(fpath, sios_home=base, home_dir=home)
                self.assertTrue(info["ok"], info)
                self.assertEqual(info["format"], exp_fmt)
                self.assertEqual(info["width"], exp_w)
                self.assertEqual(info["height"], exp_h)

            # Preview & execute resize, rotate, compress (originals untouched)
            orig_png_bytes = png.read_bytes()
            p_res = preview_image_fix(
                png, "resize", max_width=40, max_height=40, sios_home=base, home_dir=home
            )
            self.assertTrue(p_res["ok"])
            self.assertEqual(p_res["estimated_width"], 40)
            self.assertEqual(p_res["estimated_height"], 20)

            r_res = execute_image_fix(p_res["confirm_token"], sios_home=base, home_dir=home)
            if p_res["pillow_available"]:
                self.assertTrue(r_res["ok"], r_res)
                self.assertEqual(r_res["width"], 40)
                self.assertEqual(r_res["height"], 20)
                out_resized = Path(r_res["output_path"])
                self.assertTrue(out_resized.exists())
                self.assertNotEqual(out_resized, png)
                self.assertEqual(png.read_bytes(), orig_png_bytes)

                # Single-use token replay refused
                self.assertFalse(execute_image_fix(p_res["confirm_token"], sios_home=base, home_dir=home)["ok"])

                # Rotate 90
                p_rot = preview_image_fix(jpg, "rotate", degrees=90, sios_home=base, home_dir=home)
                self.assertTrue(p_rot["ok"])
                r_rot = execute_image_fix(p_rot["confirm_token"], sios_home=base, home_dir=home)
                self.assertTrue(r_rot["ok"], r_rot)
                self.assertEqual(r_rot["width"], 60)
                self.assertEqual(r_rot["height"], 120)

                # Compress JPEG
                p_cmp = preview_image_fix(jpg, "compress", quality=50, sios_home=base, home_dir=home)
                self.assertTrue(p_cmp["ok"])
                r_cmp = execute_image_fix(p_cmp["confirm_token"], sios_home=base, home_dir=home)
                self.assertTrue(r_cmp["ok"], r_cmp)
                self.assertTrue(Path(r_cmp["output_path"]).exists())

                # Reversible undo moves created file to SIOS_HOME/trash/img-<id>/
                u_res = undo_image_fix(r_res["undo_id"], sios_home=base, home_dir=home)
                self.assertTrue(u_res["ok"], u_res)
                self.assertFalse(out_resized.exists())
                self.assertTrue(Path(u_res["trash_path"]).exists())
                self.assertTrue(png.exists())
            else:
                self.assertFalse(r_res["ok"])
                self.assertIn("Pillow", r_res["error"])

    def test_authenticated_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            work = base / "work_pics"
            base.mkdir()
            home.mkdir()
            work.mkdir()
            (work / "My Photo!.txt").write_text("hi", encoding="utf-8")
            png = work / "demo.png"
            _make_minimal_png(png, 48, 32)

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            token = srv.session_token
            try:
                # Unauthenticated rejected
                st_unauth, _ = _http_req(host, port, "GET", "/api/rename/history", token=None)
                self.assertIn(st_unauth, (401, 403))
                st_unauth2, _ = _http_req(
                    host, port, "POST", "/api/image/inspect", {"image_path": str(png)}, token=None
                )
                self.assertIn(st_unauth2, (401, 403))

                # Authenticated rename preview -> run -> history -> undo
                st1, d1 = _http_req(
                    host,
                    port,
                    "POST",
                    "/api/rename/preview",
                    {"folder_path": str(work), "rule": "clean_names"},
                    token=token,
                )
                self.assertEqual(st1, 200, d1)
                self.assertTrue(d1["ok"])
                st2, d2 = _http_req(
                    host,
                    port,
                    "POST",
                    "/api/rename/run",
                    {"confirm_token": d1["confirm_token"]},
                    token=token,
                )
                self.assertEqual(st2, 200, d2)
                self.assertTrue(d2["ok"])
                st3, d3 = _http_req(host, port, "GET", "/api/rename/history", token=token)
                self.assertEqual(st3, 200)
                self.assertGreaterEqual(d3["count"], 1)
                st4, d4 = _http_req(host, port, "POST", "/api/rename/undo", {}, token=token)
                self.assertEqual(st4, 200, d4)
                self.assertTrue(d4["ok"])

                # Authenticated image inspect -> preview -> run -> undo
                sti, di = _http_req(
                    host, port, "POST", "/api/image/inspect", {"image_path": str(png)}, token=token
                )
                self.assertEqual(sti, 200, di)
                self.assertEqual(di["width"], 48)
                stp, dp = _http_req(
                    host,
                    port,
                    "POST",
                    "/api/image/preview",
                    {"image_path": str(png), "action": "resize", "max_width": 24, "max_height": 24},
                    token=token,
                )
                self.assertEqual(stp, 200, dp)
                if dp.get("pillow_available"):
                    strun, drun = _http_req(
                        host,
                        port,
                        "POST",
                        "/api/image/run",
                        {"confirm_token": dp["confirm_token"]},
                        token=token,
                    )
                    self.assertEqual(strun, 200, drun)
                    stu, du = _http_req(host, port, "POST", "/api/image/undo", {}, token=token)
                    self.assertEqual(stu, 200, du)
            finally:
                srv.stop()

    def test_cli_rename_and_image(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            pics = home / "Pictures"
            base.mkdir()
            pics.mkdir(parents=True)
            img = pics / "pic.png"
            _make_minimal_png(img, 36, 24)

            env = dict(os.environ)
            env["SIOS_HOME"] = str(base)
            env["HOME"] = str(home)
            env["PYTHONPATH"] = str(REPO_ROOT / "src")

            p1 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "rename", "history", "--json"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            d1 = json.loads(p1.stdout)
            self.assertTrue(d1["ok"])

            p2 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "image", "inspect", str(img), "--json"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            d2 = json.loads(p2.stdout)
            self.assertTrue(d2["ok"])
            self.assertEqual(d2["width"], 36)

    def test_chat_router_intents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            r_rn = route_chat_message("clean up filenames", base_dir=base)
            self.assertIsNotNone(r_rn)
            self.assertEqual(r_rn.intent, "batch_rename_preview")
            self.assertEqual(r_rn.suggested_tab, "files")
            self.assertFalse(r_rn.data.get("mutated"))

            r_img = route_chat_message("check image size", base_dir=base)
            self.assertIsNotNone(r_img)
            self.assertEqual(r_img.intent, "image_inspect")
            self.assertEqual(r_img.suggested_tab, "files")
            self.assertFalse(r_img.data.get("mutated"))

            r_res = route_chat_message("resize photo", base_dir=base)
            self.assertIsNotNone(r_res)
            self.assertEqual(r_res.intent, "image_inspect")
            self.assertEqual(r_res.suggested_tab, "files")

    def test_headless_chrome_lazy_cards_and_dom_safety(self) -> None:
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
                        + """
                        window.__pageErrs = [];
                        window.addEventListener("error", (e) => window.__pageErrs.push(String(e.message || e)));
                        window.addEventListener("unhandledrejection", (e) => window.__pageErrs.push(String(e.reason || e)));
                        """
                    },
                )
                cdp.call("Page.navigate", {"url": f"http://{host}:{port}/"})
                time.sleep(1.5)

                tab_count = cdp.eval_js("document.querySelectorAll('.cc-tab[data-cc-tab]').length")
                self.assertEqual(tab_count, 12)

                fetches = cdp.eval_js("window.__fetchLog || []")
                eager = [u for u in fetches if "/api/rename" in str(u) or "/api/image" in str(u)]
                self.assertEqual(eager, [], f"Unexpected eager fetches on load: {eager}")

                cdp.eval_js("window.__siosControlCenter.openTab('files')")
                time.sleep(0.6)
                cards_ok = cdp.eval_js(
                    "Boolean(document.getElementById('cc-rename-card') && document.getElementById('cc-rename-preview-btn') && document.getElementById('cc-image-card') && document.getElementById('cc-image-inspect-btn'))"
                )
                self.assertTrue(cards_ok)

                errs = cdp.eval_js("window.__pageErrs || []")
                self.assertEqual(errs, [], f"Unexpected console/page errors: {errs}")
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

    def test_ast_python310_compat_function_length_and_manifest(self) -> None:
        targets = (
            REPO_ROOT / "src/sios/core/batch_renamer.py",
            REPO_ROOT / "src/sios/core/image_helper.py",
            REPO_ROOT / "src/sios/ui/rename_image_api.py",
            REPO_ROOT / "src/sios/cli.py",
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
        marker = js_src.index("Upgrade 45: Safe Batch File Renamer")
        self.assertNotIn("innerHTML", js_src[marker:])

        report = verify_protected_core(root=REPO_ROOT)
        self.assertTrue(report["healthy"], f"Manifest unhealthy: {report}")
        self.assertEqual(report.get("mismatches", []), [])
        self.assertEqual(report.get("extras", []), [])
        self.assertEqual(report.get("missing_from_disk", []), [])


if __name__ == "__main__":
    unittest.main()
