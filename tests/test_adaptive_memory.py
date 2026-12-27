"""Tests for 100% Local SQLite FTS5 Adaptive Memory, Habit Learning, Signed Knowledge
Transfer, Live HTTP API, CLI, Model-Switch Continuity, and Headless Chrome (ADR 0085)."""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from sios.memory import (
    AdaptiveMemoryStore,
    BundleVerificationError,
    HabitLearner,
    KnowledgeTransfer,
    SecretRejectedError,
    contains_secret,
    forget,
    memory_context,
    recall,
    remember,
)
from sios.ui.approval_dialog import StaticApprovalVerifier
from sios.ui.web_shell import BreathShellServer
from tests.test_breath_live_panels import _find_chrome, _open_cdp_session


def _http_json(
    host: str,
    port: int,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection(host, port, timeout=15)
    try:
        from tests.helpers import fetch_session_token
        headers: dict[str, str] = {
            "Host": f"{host}:{port}",
            "Origin": f"http://{host}:{port}",
            "X-SiOS-Token": fetch_session_token(host, port),
        }
        if extra_headers:
            headers.update(extra_headers)
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw.decode("utf-8"))
    finally:
        conn.close()


def _two_step_token(
    host: str,
    port: int,
    action: str,
    target: str,
    summary: str = "Confirm protected memory action",
) -> str:
    st_ch, d_ch = _http_json(
        host, port, "POST", "/api/confirm/challenge",
        {"action": action, "target": target, "summary": summary},
    )
    assert st_ch == 200 and d_ch.get("ok"), f"challenge failed: {st_ch} {d_ch}"
    st_ap, d_ap = _http_json(
        host, port, "POST", "/api/confirm/approve",
        {"challenge_id": d_ch["challenge_id"]},
        extra_headers={"X-SiOS-Confirm": "1"},
    )
    assert st_ap == 200 and d_ap.get("ok"), f"approve failed: {st_ap} {d_ap}"
    return str(d_ap["approval_token"])


class TestAdaptiveMemoryCore(unittest.TestCase):
    def test_fts5_storage_search_and_legacy_context_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            store = AdaptiveMemoryStore(base_dir=base)
            it1 = store.upsert_item(
                "preference",
                "Preferred Code Editor",
                "Alex prefers Neovim with dark theme for ProjectAlpha",
                key="editor",
                tags=("editor", "projectalpha"),
            )
            it2 = store.upsert_item(
                "workflow",
                "Morning Sync Routine",
                "Open ProjectAlpha board then run local unit checks",
                key="morning_sync",
                tags=("routine", "morning"),
            )
            self.assertEqual(it1.frequency, 1)
            it1_b = store.upsert_item(
                "preference",
                "Preferred Code Editor",
                "Alex prefers Neovim with warm dark theme for ProjectAlpha",
                key="editor",
                tags=("editor", "projectalpha"),
            )
            self.assertEqual(it1_b.id, it1.id)
            self.assertEqual(it1_b.frequency, 2)

            hits = store.search("Neovim ProjectAlpha")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0].id, it1.id)

            wf_hits = store.search("unit checks", kind="workflow")
            self.assertEqual(len(wf_hits), 1)
            self.assertEqual(wf_hits[0].id, it2.id)

            # Verify legacy sios.memory compatibility + read-only adaptive context injection
            prev_home = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = str(base)
            try:
                self.assertIn("remember", remember("my favorite color is teal").lower())
                self.assertIn("teal", recall("color"))
                ctx = memory_context(max_chars=1200)
                self.assertIn("Adaptive preferences:", ctx)
                self.assertIn("Neovim", ctx)
                self.assertIn("Forgot", forget("teal"))
            finally:
                if prev_home is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = prev_home

    def test_secret_scrubber_rejects_credentials_and_keys(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = AdaptiveMemoryStore(base_dir=Path(td))
            forbidden_samples = [
                "-----BEGIN OPENSSH PRIVATE KEY-----\nabc123\n-----END OPENSSH PRIVATE KEY-----",
                "Store backup in ~/.ssh/id_ed25519 for quick access",
                "Authorization: Bearer super_secret_token_9876543210",
                "My api_key=sk-1234567890abcdefghijklmnop",
                "Set password=MySuperSecretPass123!",
                "GitHub token ghp_1234567890abcdefghij1234567890",
                "Wallet seed phrase is alpha bravo charlie delta",
            ]
            for sample in forbidden_samples:
                blocked, _ = contains_secret(sample)
                self.assertTrue(blocked, f'Expected secret detection for: {sample!r}')
                with self.assertRaises(SecretRejectedError):
                    store.upsert_item("fact", "Note", sample)
                with self.assertRaises(SecretRejectedError):
                    store.record_event("tool_use", sample)
            self.assertEqual(store.stats()["total_items"], 0)
            self.assertEqual(store.stats()["total_events"], 0)

    def test_habit_learner_detects_sequences_time_of_day_and_frequent_tools(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = AdaptiveMemoryStore(base_dir=Path(td))
            for day in (1, 2, 3, 4):
                store.record_event(
                    "app_launch",
                    "open_editor",
                    workspace="ProjectAlpha",
                    occurred_at=f"2026-12-0{day}T09:00:00+00:00",
                )
                store.record_event(
                    "goal_run",
                    "run_unit_tests",
                    workspace="ProjectAlpha",
                    occurred_at=f"2026-12-0{day}T09:05:00+00:00",
                )
            habits = HabitLearner(store).detect(min_occurrences=3)
            kinds = {h.kind for h in habits}
            self.assertIn("sequence", kinds)
            self.assertIn("time_of_day", kinds)
            self.assertIn("frequent_tool", kinds)
            for h in habits:
                self.assertTrue(h.requires_approval)
                self.assertGreater(h.confidence, 0.5)

    def test_signed_knowledge_transfer_export_import_and_fail_closed_tamper(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base_src = Path(td) / 'src_home'
            base_dst = Path(td) / 'dst_home'
            src_store = AdaptiveMemoryStore(base_dir=base_src)
            src_store.upsert_item(
                "preference", "Theme", "Dark mode for ProjectAlpha", key="theme", tags=("ui",)
            )
            src_store.upsert_item(
                "workflow", "Release Check", "Run tests before tagging", key="release_check"
            )
            kt_src = KnowledgeTransfer(base_dir=base_src)
            bundle = Path(td) / 'transfer.sios-knowledge.json'
            exp = kt_src.export_bundle(src_store, bundle, source_model="qwen2.5:1.5b")
            self.assertTrue(exp["signature_verified"])
            self.assertEqual(exp["item_count"], 2)

            # Import into a fresh store for a new local model (qwen2.5:3b)
            dst_store = AdaptiveMemoryStore(base_dir=base_dst)
            kt_dst = KnowledgeTransfer(base_dir=base_dst)
            imp = kt_dst.import_bundle(dst_store, bundle, target_model="qwen2.5:3b")
            self.assertTrue(imp["verified"])
            self.assertEqual(imp["imported_items"], 2)
            self.assertEqual(len(dst_store.search("Dark mode")), 1)

            # 1. Tamper payload -> fail closed
            tampered = Path(td) / 'tampered.sios-knowledge.json'
            env = json.loads(bundle.read_text(encoding="utf-8"))
            env["payload"]["items"][0]["content"] = "TAMPERED CONTENT"
            tampered.write_text(json.dumps(env), encoding="utf-8")
            with self.assertRaises(BundleVerificationError):
                kt_dst.import_bundle(dst_store, tampered)

            # 2. Unsigned bundle -> fail closed
            unsigned = Path(td) / 'unsigned.sios-knowledge.json'
            env2 = json.loads(bundle.read_text(encoding="utf-8"))
            env2["signature"]["signature_b64"] = ""
            unsigned.write_text(json.dumps(env2), encoding="utf-8")
            with self.assertRaises(BundleVerificationError):
                kt_dst.import_bundle(dst_store, unsigned)

            # 3. Oversized bundle (> 4 MiB) -> fail closed
            huge = Path(td) / 'huge.sios-knowledge.json'
            huge.write_bytes(b"{" + b" " * (4 * 1024 * 1024 + 64) + b"}")
            with self.assertRaises(BundleVerificationError):
                kt_dst.import_bundle(dst_store, huge)

    def test_cli_memory_subcommands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / 'cli_home'
            store = AdaptiveMemoryStore(base_dir=base)
            store.upsert_item("preference", "Workspace", "Alex uses Focus mode", key="ws")
            bundle = Path(td) / 'cli_bundle.sios-knowledge.json'
            env = dict(os.environ)
            env["SIOS_HOME"] = str(base)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

            def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, "-m", "sios.cli", "memory", *args],
                    env=env, capture_output=True, text=True, check=False, timeout=15,
                )

            p_st = run_cli("status", "--json")
            self.assertEqual(p_st.returncode, 0, p_st.stderr)
            self.assertEqual(json.loads(p_st.stdout)["stats"]["total_items"], 1)

            p_sr = run_cli("search", "Focus", "--json")
            self.assertEqual(p_sr.returncode, 0, p_sr.stderr)
            self.assertEqual(json.loads(p_sr.stdout)["count"], 1)

            p_ex = run_cli("export", str(bundle), "--model", "qwen2.5:1.5b", "--json")
            self.assertEqual(p_ex.returncode, 0, p_ex.stderr)
            self.assertTrue(json.loads(p_ex.stdout)["signature_verified"])

            p_im = run_cli("import", str(bundle), "--model", "qwen2.5:3b", "--json")
            self.assertEqual(p_im.returncode, 0, p_im.stderr)
            self.assertTrue(json.loads(p_im.stdout)["verified"])


class TestAdaptiveMemoryLiveHTTP(unittest.TestCase):
    def test_live_api_search_export_and_fail_closed_delete_clear(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / 'sios_home'
            store = AdaptiveMemoryStore(base_dir=base)
            it = store.upsert_item(
                "preference", "Build Tool", "Alex runs pytest for ProjectAlpha", key="build_tool"
            )
            store.upsert_item(
                "workflow", "Evening Wrap", "Archive ProjectAlpha notes at 19:00", key="evening_wrap"
            )
            for day in (1, 2, 3):
                store.record_event(
                    "app_launch", "notes_app", workspace="ProjectAlpha",
                    occurred_at=f"2026-12-0{day}T19:00:00+00:00",
                )
                store.record_event(
                    "goal_run", "archive_notes", workspace="ProjectAlpha",
                    occurred_at=f"2026-12-0{day}T19:04:00+00:00",
                )

            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                # 1. GET /api/memory/live
                st, live = _http_json(host, port, "GET", "/api/memory/live")
                self.assertEqual(st, 200)
                self.assertTrue(live["ok"])
                self.assertTrue(live["local_only"])
                self.assertEqual(live["stats"]["total_items"], 2)
                self.assertGreaterEqual(len(live["habits"]), 1)

                # 2. GET /api/memory/search?q=pytest
                st_s, sr = _http_json(host, port, "GET", "/api/memory/search?q=pytest")
                self.assertEqual(st_s, 200)
                self.assertEqual(sr["count"], 1)
                self.assertEqual(sr["items"][0]["id"], it.id)

                # 3. POST /api/memory/export
                st_e, ex = _http_json(host, port, "POST", "/api/memory/export", {"source_model": "qwen2.5:1.5b"})
                self.assertEqual(st_e, 200)
                self.assertTrue(ex["signature_verified"])
                self.assertEqual(len(ex["content_sha256"]), 64)
                self.assertTrue(Path(ex["bundle_path"]).is_file())

                # 4. Blind DELETE without approval_token -> HTTP 403
                st_bd, bd = _http_json(
                    host, port, "DELETE", f"/api/memory/item/{it.id}", {"confirmed": True}
                )
                self.assertEqual(st_bd, 403)
                self.assertEqual(bd["error"], "approval_token_required")

                # 5. Two-step confirmed DELETE succeeds with Rewind checkpoint
                tok_del = _two_step_token(host, port, "memory_delete", it.id)
                st_d, dd = _http_json(
                    host, port, "DELETE", f"/api/memory/item/{it.id}",
                    {"confirmed": True, "approval_token": tok_del},
                )
                self.assertEqual(st_d, 200)
                self.assertTrue(dd["deleted"])
                self.assertTrue(dd.get("rewind_snapshot_id"))

                # 6. Blind POST /api/memory/clear -> HTTP 403
                st_bc, bc = _http_json(host, port, "POST", "/api/memory/clear", {"confirmed": True})
                self.assertEqual(st_bc, 403)
                self.assertEqual(bc["error"], "approval_token_required")

                # 7. Two-step confirmed POST /api/memory/clear succeeds with Rewind checkpoint
                tok_clr = _two_step_token(host, port, "memory_clear", "adaptive_memory")
                st_c, dc = _http_json(
                    host, port, "POST", "/api/memory/clear",
                    {"confirmed": True, "approval_token": tok_clr},
                )
                self.assertEqual(st_c, 200)
                self.assertTrue(dc["cleared"])
                self.assertEqual(dc["items_cleared"], 1)
                self.assertTrue(dc.get("rewind_snapshot_id"))
            finally:
                srv.stop()


class TestAdaptiveMemoryHeadlessChrome(unittest.TestCase):
    def test_memory_tab_search_and_export_in_chrome_viewports(self) -> None:
        chrome = _find_chrome()
        if chrome is None:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / 'sios_home'
            store = AdaptiveMemoryStore(base_dir=base)
            store.upsert_item(
                "preference", "Editor", "Alex uses Neovim for ProjectAlpha", key="editor"
            )
            for day in (1, 2, 3):
                store.record_event(
                    "app_launch", "open_editor", workspace="ProjectAlpha",
                    occurred_at=f"2026-12-0{day}T09:00:00+00:00",
                )
                store.record_event(
                    "goal_run", "run_checks", workspace="ProjectAlpha",
                    occurred_at=f"2026-12-0{day}T09:03:00+00:00",
                )

            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, Path(td) / 'chrome-profile')
            try:
                viewports = [
                    ("desktop", 1440, 900),
                    ("tablet", 1024, 768),
                    ("mobile", 390, 844),
                ]
                for label, width, height in viewports:
                    cdp.console_errors.clear()
                    cdp.page_errors.clear()
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {
                            "width": width,
                            "height": height,
                            "deviceScaleFactor": 1,
                            "mobile": width < 600,
                        },
                    )
                    cdp.call("Page.navigate", {"url": srv.launch_url()})
                    time.sleep(0.35)

                    initial = cdp.eval_js(
                        """(() => {
                          const drawer = document.getElementById("control-center-drawer");
                          return {
                            drawerHidden: Boolean(drawer && drawer.hidden),
                            overflow: document.documentElement.scrollWidth - window.innerWidth,
                          };
                        })()"""
                    )
                    self.assertTrue(initial["drawerHidden"], f"{label}: drawer must be closed on load")
                    self.assertLessEqual(initial["overflow"], 1, f"{label}: initial overflow")

                    cdp.eval_js(
                        """(() => {
                          document.getElementById("btn-control-center").click();
                          document.querySelector('.cc-tab[data-cc-tab="memory"]').click();
                        })()"""
                    )

                    res = cdp.eval_js(
                        """new Promise((resolve) => {
                          // Bounded wait: resolve with whatever is on screen after 30s instead of hanging.
                          const deadline = Date.now() + 30000;
                          const expired = () => Date.now() > deadline;
                          const snapshot = () => ({
                            itemCount: document.querySelectorAll("#cc-memory-items-list .cc-list-item").length,
                            habitCount: document.querySelectorAll("#cc-memory-habits-list .cc-list-item").length,
                            exportStatus: (document.getElementById("cc-memory-action-status")?.textContent || "").trim(),
                            overflow: document.documentElement.scrollWidth - window.innerWidth,
                            timedOut: true,
                          });
                          const waitLoad = () => {
                            if (expired()) { resolve(snapshot()); return; }
                            const items = document.querySelectorAll("#cc-memory-items-list .cc-list-item");
                            const habits = document.querySelectorAll("#cc-memory-habits-list .cc-list-item");
                            if (items.length >= 1 && habits.length >= 1) {
                              const inp = document.getElementById("cc-memory-search-input");
                              inp.value = "Neovim";
                              document.getElementById("cc-memory-search-btn").click();
                              const waitSearch = () => {
                                if (expired()) { resolve(snapshot()); return; }
                                const st = (document.getElementById("cc-memory-action-status")?.textContent || "").trim();
                                if (st.includes("Neovim")) {
                                  document.getElementById("cc-memory-export-btn").click();
                                  const waitExport = () => {
                                if (expired()) { resolve(snapshot()); return; }
                                    const est = (document.getElementById("cc-memory-action-status")?.textContent || "").trim();
                                    if (est.includes("Ed25519 verified")) {
                                      resolve({
                                        itemCount: items.length,
                                        habitCount: habits.length,
                                        exportStatus: est,
                                        overflow: document.documentElement.scrollWidth - window.innerWidth,
                                      });
                                    } else {
                                      setTimeout(waitExport, 40);
                                    }
                                  };
                                  waitExport();
                                } else {
                                  setTimeout(waitSearch, 40);
                                }
                              };
                              waitSearch();
                            } else {
                              setTimeout(waitLoad, 40);
                            }
                          };
                          waitLoad();
                        })"""
                    )
                    self.assertGreaterEqual(res["itemCount"], 1, f"{label}: missing memory items")
                    self.assertGreaterEqual(res["habitCount"], 1, f"{label}: missing habits")
                    self.assertIn("Ed25519 verified", res["exportStatus"])
                    self.assertLessEqual(res["overflow"], 1, f"{label}: horizontal overflow in Memory tab")
                    self.assertEqual(cdp.console_errors, [], f"{label}: console errors")
                    self.assertEqual(cdp.page_errors, [], f"{label}: page errors")
            finally:
                cdp.close()
                proc.terminate()
                proc.wait(timeout=5)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
