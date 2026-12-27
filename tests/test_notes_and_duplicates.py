"""Tests for Everyday Notes & Reminders and Smart Duplicate File Finder (ADR 0117)."""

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
from pathlib import Path

from sios.core.chat_router import route_chat_message
from sios.core.duplicate_finder import (
    execute_trash_duplicates,
    preview_trash_duplicates,
    scan_duplicates,
    undo_trash_duplicates,
)
from sios.core.quick_notes import (
    MAX_NOTE_CHARS,
    add_note,
    delete_note,
    list_notes,
    toggle_note_done,
    toggle_note_pin,
    undo_delete_note,
)
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer

REPO_ROOT = Path(__file__).resolve().parents[1]


def _wait_js(expr: str, expected: str, timeout_ms: int = 8000) -> str:
    return f"""(async () => {{
      const deadline = Date.now() + {timeout_ms};
      while (Date.now() < deadline) {{
        try {{
          if (({expr}) === {expected}) return true;
        }} catch (_e) {{}}
        await new Promise(r => setTimeout(r, 80));
      }}
      return false;
    }})()"""


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    payload: dict | None = None,
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    body: bytes | None = None
    if token is not None:
        headers["X-SiOS-Token"] = token
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {"raw": raw}
        return int(err.code), data


class TestQuickNotes(unittest.TestCase):
    def test_add_list_search_pin_done_soft_delete_undo_and_perms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            # Reject empty or oversized notes
            self.assertFalse(add_note("   ", sios_home=base)["ok"])
            self.assertFalse(add_note("x" * (MAX_NOTE_CHARS + 1), sios_home=base)["ok"])

            r1 = add_note("Buy milk and oats", tag="groceries", due_label="Today", sios_home=base)
            self.assertTrue(r1["ok"])
            id1 = r1["note"]["id"]

            r2 = add_note("Review ProjectAlpha milestone", tag="work", due_label="Friday", pinned=True, sios_home=base)
            self.assertTrue(r2["ok"])
            id2 = r2["note"]["id"]

            # 0o600 permissions on quick_notes.json
            store_path = base / "quick_notes.json"
            self.assertTrue(store_path.is_file())
            self.assertEqual(stat.S_IMODE(store_path.stat().st_mode), 0o600)

            # Pinned note comes first
            listed = list_notes(sios_home=base)
            self.assertTrue(listed["ok"])
            self.assertEqual(listed["open_count"], 2)
            self.assertEqual(listed["pinned_count"], 1)
            self.assertEqual(listed["done_count"], 0)
            self.assertEqual(listed["deleted_count"], 0)
            self.assertEqual(listed["notes"][0]["id"], id2)

            # Search & tag filter
            found = list_notes(query="ProjectAlpha", sios_home=base)
            self.assertEqual(len(found["notes"]), 1)
            self.assertEqual(found["notes"][0]["id"], id2)
            by_tag = list_notes(tag="groceries", sios_home=base)
            self.assertEqual(len(by_tag["notes"]), 1)
            self.assertEqual(by_tag["notes"][0]["id"], id1)

            # Toggle pin & done
            p_res = toggle_note_pin(id1, sios_home=base)
            self.assertTrue(p_res["ok"])
            self.assertTrue(p_res["pinned"])
            self.assertEqual(p_res["pinned_count"], 2)

            d_res = toggle_note_done(id1, sios_home=base)
            self.assertTrue(d_res["ok"])
            self.assertTrue(d_res["done"])
            self.assertEqual(d_res["open_count"], 1)
            self.assertEqual(d_res["done_count"], 1)

            # Excluded from default list, included when include_done=True
            self.assertEqual(len(list_notes(sios_home=base)["notes"]), 1)
            self.assertEqual(len(list_notes(include_done=True, sios_home=base)["notes"]), 2)

            # Soft-delete and undo
            del_res = delete_note(id2, sios_home=base)
            self.assertTrue(del_res["ok"])
            self.assertEqual(del_res["deleted_count"], 1)
            self.assertEqual(len(list_notes(include_done=True, sios_home=base)["notes"]), 1)

            undo_res = undo_delete_note(sios_home=base)
            self.assertTrue(undo_res["ok"])
            self.assertEqual(undo_res["restored_note"]["id"], id2)
            self.assertEqual(undo_res["deleted_count"], 0)
            self.assertEqual(len(list_notes(include_done=True, sios_home=base)["notes"]), 2)


class TestDuplicateFinder(unittest.TestCase):
    def _make_home(self, root: Path) -> tuple[Path, Path]:
        base = root / "sios_home"
        home = root / "user_home"
        base.mkdir()
        (home / "Documents").mkdir(parents=True)
        (home / "Downloads").mkdir(parents=True)
        (home / "Desktop").mkdir(parents=True)
        return base, home

    def test_allowlist_refuses_etc_symlinks_traversal_and_hidden(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base, home = self._make_home(root)
            docs = home / "Documents"

            # Outside allowlist (/etc)
            r_etc = scan_duplicates("/etc", sios_home=base, home_dir=home)
            self.assertFalse(r_etc["ok"])
            self.assertTrue(r_etc.get("refused"))

            # Traversal
            r_trav = scan_duplicates(str(docs / ".." / ".." / "etc"), sios_home=base, home_dir=home)
            self.assertFalse(r_trav["ok"])

            # Hidden folder
            hidden_dir = docs / ".secret_dir"
            hidden_dir.mkdir()
            (hidden_dir / "a.txt").write_text("same", encoding="utf-8")
            (hidden_dir / "b.txt").write_text("same", encoding="utf-8")
            r_hid = scan_duplicates(str(hidden_dir), sios_home=base, home_dir=home)
            self.assertFalse(r_hid["ok"])

            # Symlinked folder & file
            real_target = docs / "real.txt"
            real_target.write_text("hello duplicate", encoding="utf-8")
            sym_file = docs / "link.txt"
            os.symlink(str(real_target), str(sym_file))
            sym_dir = docs / "sym_dir"
            os.symlink(str(home / "Downloads"), str(sym_dir))

            r_sym_dir = scan_duplicates(str(sym_dir), sios_home=base, home_dir=home)
            self.assertFalse(r_sym_dir["ok"])

            # Scan ignores hidden files and symlinks
            scan = scan_duplicates(str(docs), sios_home=base, home_dir=home)
            self.assertTrue(scan["ok"])
            self.assertEqual(scan["group_count"], 0)

            # Preview refuses symlink and /etc
            self.assertFalse(preview_trash_duplicates([str(sym_file)], sios_home=base, home_dir=home)["ok"])
            self.assertFalse(preview_trash_duplicates(["/etc/hosts"], sios_home=base, home_dir=home)["ok"])

    def test_scan_last_copy_protection_single_use_token_trash_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base, home = self._make_home(root)
            docs = home / "Documents"
            dl = home / "Downloads"

            payload = b"Alex ProjectAlpha duplicate report content " * 50
            orig = docs / "report.txt"
            dup1 = dl / "report_copy.txt"
            dup2 = dl / "report_copy_2.txt"
            unique = docs / "unique.txt"
            empty1 = docs / "empty1.txt"
            empty2 = docs / "empty2.txt"

            orig.write_bytes(payload)
            os.utime(orig, (1_700_000_000, 1_700_000_000))
            dup1.write_bytes(payload)
            os.utime(dup1, (1_700_001_000, 1_700_001_000))
            dup2.write_bytes(payload)
            os.utime(dup2, (1_700_002_000, 1_700_002_000))
            unique.write_bytes(b"only one copy exists")
            empty1.write_bytes(b"")
            empty2.write_bytes(b"")

            scan = scan_duplicates(sios_home=base, home_dir=home)
            self.assertTrue(scan["ok"])
            self.assertEqual(scan["group_count"], 1)
            grp = scan["groups"][0]
            self.assertEqual(grp["keep_path"], str(orig.resolve()))
            self.assertEqual(len(grp["duplicate_paths"]), 2)
            self.assertEqual(grp["wasted_bytes"], len(payload) * 2)

            # Last-copy protection: refuse trashing ALL copies
            refuse_all = preview_trash_duplicates(
                [str(orig), str(dup1), str(dup2)], sios_home=base, home_dir=home
            )
            self.assertFalse(refuse_all["ok"])
            self.assertTrue(refuse_all.get("refused"))
            self.assertIn("last-copy", refuse_all["error"].lower())

            # Last-copy protection: refuse trashing a unique file
            refuse_unique = preview_trash_duplicates([str(unique)], sios_home=base, home_dir=home)
            self.assertFalse(refuse_unique["ok"])

            # Valid preview of the 2 extra copies (orig stays untouched)
            prev = preview_trash_duplicates([str(dup1), str(dup2)], sios_home=base, home_dir=home)
            self.assertTrue(prev["ok"])
            token = prev["confirm_token"]
            self.assertTrue(token.startswith("dupetrash-"))
            self.assertEqual(prev["reclaimable_bytes"], len(payload) * 2)

            # Execute move to SIOS_HOME/trash/dupes-*
            exec_res = execute_trash_duplicates(token, sios_home=base, home_dir=home)
            self.assertTrue(exec_res["ok"])
            self.assertEqual(exec_res["moved_count"], 2)
            self.assertTrue(orig.exists())
            self.assertFalse(dup1.exists())
            self.assertFalse(dup2.exists())
            trash_dir = Path(exec_res["trash_dir"])
            self.assertTrue(trash_dir.is_dir())
            self.assertTrue(str(trash_dir).startswith(str((base / "trash" / "dupes-").resolve())))

            # Single-use token replay fails
            replay = execute_trash_duplicates(token, sios_home=base, home_dir=home)
            self.assertFalse(replay["ok"])

            # History manifest has 0o600 perms
            hist_path = base / "duplicate_trash_history.json"
            self.assertEqual(stat.S_IMODE(hist_path.stat().st_mode), 0o600)

            # Test collision-safe undo: put a new file where dup1 used to be
            dup1.write_bytes(b"brand new file at old location")
            undo_res = undo_trash_duplicates(sios_home=base, home_dir=home)
            self.assertTrue(undo_res["ok"])
            self.assertEqual(undo_res["restored_count"], 2)
            # dup2 restored to original path with exact original bytes
            self.assertTrue(dup2.exists())
            self.assertEqual(dup2.read_bytes(), payload)
            # dup1 original slot untouched, restored safely beside it
            self.assertEqual(dup1.read_bytes(), b"brand new file at old location")
            restored_for_dup1 = [
                Path(r["restored_path"])
                for r in undo_res["restored_files"]
                if r["original_path"] == str(dup1.resolve())
            ][0]
            self.assertTrue(restored_for_dup1.exists())
            self.assertEqual(restored_for_dup1.read_bytes(), payload)


class TestNotesDupesApiCliChatAndUi(unittest.TestCase):
    def test_authenticated_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            (home / "Documents").mkdir(parents=True)
            (home / "Documents" / "a.txt").write_bytes(b"duplicate api payload 12345")
            (home / "Documents" / "b.txt").write_bytes(b"duplicate api payload 12345")

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            base_url = f"http://{host}:{port}"
            tok = srv.session_token
            try:
                # Unauthenticated rejected
                code, _ = _http_json(f"{base_url}/api/notes")
                self.assertIn(code, (401, 403))
                code, _ = _http_json(
                    f"{base_url}/api/duplicates/scan", method="POST", payload={}
                )
                self.assertIn(code, (401, 403))

                # Notes API full lifecycle
                code, added = _http_json(
                    f"{base_url}/api/notes/add",
                    method="POST",
                    token=tok,
                    payload={"text": "Call Alex about schedule", "tag": "calls", "due_label": "Tomorrow"},
                )
                self.assertEqual(code, 200)
                self.assertTrue(added["ok"])
                nid = added["note"]["id"]

                code, listed = _http_json(f"{base_url}/api/notes?q=Alex", token=tok)
                self.assertEqual(code, 200)
                self.assertEqual(len(listed["notes"]), 1)

                code, toggled = _http_json(
                    f"{base_url}/api/notes/toggle",
                    method="POST",
                    token=tok,
                    payload={"note_id": nid, "action": "done"},
                )
                self.assertEqual(code, 200)
                self.assertTrue(toggled["done"])

                code, listed_done = _http_json(f"{base_url}/api/notes?include_done=1", token=tok)
                self.assertEqual(code, 200)
                self.assertEqual(len(listed_done["notes"]), 1)

                code, deleted = _http_json(
                    f"{base_url}/api/notes/delete",
                    method="POST",
                    token=tok,
                    payload={"note_id": nid},
                )
                self.assertEqual(code, 200)
                self.assertTrue(deleted["ok"])

                code, undone = _http_json(
                    f"{base_url}/api/notes/undo",
                    method="POST",
                    token=tok,
                    payload={},
                )
                self.assertEqual(code, 200)
                self.assertEqual(undone["restored_note"]["id"], nid)

                # Duplicates API full lifecycle
                code, scanned = _http_json(
                    f"{base_url}/api/duplicates/scan",
                    method="POST",
                    token=tok,
                    payload={},
                )
                self.assertEqual(code, 200)
                self.assertEqual(scanned["group_count"], 1)
                extra_paths = scanned["groups"][0]["duplicate_paths"]

                code, prev = _http_json(
                    f"{base_url}/api/duplicates/preview",
                    method="POST",
                    token=tok,
                    payload={"paths": extra_paths},
                )
                self.assertEqual(code, 200)
                ctok = prev["confirm_token"]

                code, trashed = _http_json(
                    f"{base_url}/api/duplicates/trash",
                    method="POST",
                    token=tok,
                    payload={"confirm_token": ctok},
                )
                self.assertEqual(code, 200)
                self.assertEqual(trashed["moved_count"], 1)

                code, restored = _http_json(
                    f"{base_url}/api/duplicates/undo",
                    method="POST",
                    token=tok,
                    payload={},
                )
                self.assertEqual(code, 200)
                self.assertEqual(restored["restored_count"], 1)
            finally:
                srv.stop()

    def test_cli_note_and_dupes_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            (home / "Documents").mkdir(parents=True)
            (home / "Documents" / "one.txt").write_text("cli dup content", encoding="utf-8")
            (home / "Documents" / "two.txt").write_text("cli dup content", encoding="utf-8")

            env = dict(os.environ)
            env["SIOS_HOME"] = str(base)
            env["HOME"] = str(home)
            env["PYTHONPATH"] = str(REPO_ROOT / "src")

            p1 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "note", "add", "--text", "CLI test note", "--json"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            self.assertTrue(json.loads(p1.stdout)["ok"])

            p2 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "note", "list", "--json"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            list_data = json.loads(p2.stdout)
            self.assertEqual(list_data["open_count"], 1)

            p3 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "dupes", "scan", "--json"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(p3.returncode, 0, p3.stderr)
            scan_data = json.loads(p3.stdout)
            self.assertTrue(scan_data["ok"])
            self.assertEqual(scan_data["group_count"], 1)

    def test_chat_router_intents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            add_note("Prepare slides for ProjectAlpha", tag="work", sios_home=base)

            r_list = route_chat_message("show my notes", base_dir=base)
            self.assertIsNotNone(r_list)
            self.assertEqual(r_list.intent, "notes_list")
            self.assertIn("ProjectAlpha", r_list.reply)

            r_search = route_chat_message("search notes for ProjectAlpha", base_dir=base)
            self.assertIsNotNone(r_search)
            self.assertEqual(r_search.intent, "notes_search")
            self.assertIn("ProjectAlpha", r_search.reply)

            r_dupes = route_chat_message("find duplicate files", base_dir=base)
            self.assertIsNotNone(r_dupes)
            self.assertEqual(r_dupes.intent, "duplicates_scan")

            r_dupes2 = route_chat_message("check for duplicate files", base_dir=base)
            self.assertIsNotNone(r_dupes2)
            self.assertEqual(r_dupes2.intent, "duplicates_scan")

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
                        + ";window.__pageErrs=[];window.addEventListener('error',e=>window.__pageErrs.push(String(e.message||e)));window.addEventListener('unhandledrejection',e=>window.__pageErrs.push(String(e.reason||e)));"
                    },
                )
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
                )
                cdp.call("Page.navigate", {"url": f"http://{host}:{port}/"})
                ready = cdp.eval_js(
                    _wait_js('Boolean(document.readyState === "complete" && window.__siosControlCenter)', "true")
                )
                self.assertTrue(ready)
                time.sleep(0.35)

                init = cdp.eval_js(
                    '(() => ({tabs: document.querySelectorAll(".cc-tab").length, fetches: (window.__ccFetchLog || []).slice()}))()'
                )
                self.assertEqual(init["tabs"], 12)
                eager = [u for u in init["fetches"] if "/api/notes" in u or "/api/duplicates" in u]
                self.assertEqual(eager, [], f"Unexpected eager fetches on initial load: {eager}")

                # Open Rewind & Focus tab -> triggers lazy /api/notes
                cdp.eval_js('window.__siosControlCenter.openTab("rewind")')
                notes_ok = cdp.eval_js(
                    _wait_js(
                        'Boolean(document.getElementById("cc-quick-notes-card") && (document.getElementById("cc-quick-notes-box").textContent || "").toLowerCase().includes("note"))',
                        "true",
                    )
                )
                self.assertTrue(notes_ok)

                # Open Files tab -> duplicate finder card renders cleanly
                cdp.eval_js('window.__siosControlCenter.openTab("files")')
                dupes_ok = cdp.eval_js(
                    _wait_js(
                        'Boolean(document.getElementById("cc-dupes-finder-card") && document.getElementById("cc-dupes-scan-btn"))',
                        "true",
                    )
                )
                self.assertTrue(dupes_ok)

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
            REPO_ROOT / "src/sios/core/quick_notes.py",
            REPO_ROOT / "src/sios/core/duplicate_finder.py",
            REPO_ROOT / "src/sios/ui/notes_dupes_api.py",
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
        marker = js_src.index("Upgrade 43: Everyday Notes & Reminders")
        self.assertNotIn("innerHTML", js_src[marker:])

        report = verify_protected_core(root=REPO_ROOT)
        self.assertTrue(report["healthy"], f"Manifest unhealthy: {report}")
        self.assertEqual(report.get("mismatches", []), [])
        self.assertEqual(report.get("extras", []), [])
        self.assertEqual(report.get("missing_from_disk", []), [])


if __name__ == "__main__":
    unittest.main()
