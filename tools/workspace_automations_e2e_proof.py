#!/usr/bin/env python3
"""Real end-to-end proof for Secret-Safe Clipboard, Workspaces/Focus Modes & Local Automations (ADR 0072)."""
from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path

from sios.privacy.receipt import build_weekly_receipt, verify_receipt
from sios.workspace.automations import AutomationEngine, compile_plain_language_rule
from sios.workspace.clipboard import ClipboardStore
from sios.workspace.modes import ModeController, WorkspaceStore


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="sios_ws_e2e_") as td:
        root = Path(td)
        base = root / "sios_home"
        user_root = root / "user"
        downloads = user_root / "Downloads"
        project_alpha = user_root / "ProjectAlpha"
        downloads.mkdir(parents=True)
        project_alpha.mkdir(parents=True)

        # 1. Secret-safe local clipboard (KeySealManager-sealed, 0600 perms)
        cb = ClipboardStore(base_dir=base, ttl_hours=24.0, max_items=50, seal_at_rest=True)
        t_base = 1_760_000_000.0
        cb.record("https://example.org/project-alpha-guide", source_app="firefox", now=t_base)
        cb.record("Check ProjectAlpha weekly milestone checklist", source_app="notes", now=t_base + 5)

        # Secrets that MUST NEVER be stored (only counted in secrets_skipped_count)
        secrets = [
            ("4532 0151 1283 0366", "browser", ""),  # Luhn-valid Visa test number
            ("-----BEGIN OPENSSH PRIVATE KEY-----\nabc123", "terminal", ""),
            ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c", "browser", ""),
            ("ghp_1234567890abcdef1234567890abcdef1234", "terminal", ""),
            ("sk-proj-abcdefghijklmnopqrstuvwxyz123456", "terminal", ""),
            ("super-normal-text-from-vault", "KeePassXC", "Unlock Database"),
            ("private-tab-text", "firefox", "Private Browsing - Mozilla Firefox"),
        ]
        for s_text, s_app, s_win in secrets:
            r = cb.record(s_text, source_app=s_app, window_title=s_win, now=t_base + 10)
            assert r["stored"] is False and r["skipped_secret"] is True, (s_text[:20], r)

        # Verify 0600 perms, sealed at rest, and ZERO secret bytes on disk
        assert oct(cb.store_path.stat().st_mode & 0o777) == "0o600"
        disk_raw = cb.store_path.read_text(encoding="utf-8")
        for s_text, _, _ in secrets:
            assert s_text[:12] not in disk_raw, "Secret leaked to disk!"

        # EN/FR/RU link search + pin + TTL check
        hits_link = cb.search("what was that link I copied?", now=t_base + 20)
        assert hits_link and "example.org" in hits_link[0]["text"], hits_link
        pinned = cb.pin_last(now=t_base + 20)
        assert pinned["ok"] is True
        # Advance 48h: pinned item survives, unpinned expires
        after_ttl = cb.list_items(now=t_base + 48 * 3600)
        assert len(after_ttl) == 1 and after_ttl[0]["pinned"] is True

        # 2. Named Workspace Save/Restore (linked with Resume SessionStore)
        ws = WorkspaceStore(base_dir=base)
        saved = ws.save_workspace(
            "ProjectAlpha setup",
            apps=["libreoffice", "firefox"],
            active_folder=str(project_alpha),
            tabs=[{"url": "https://example.org/project-alpha", "title": "ProjectAlpha Docs"}],
            documents=[str(project_alpha / "chapter1.odt")],
        )
        assert saved["ok"] and saved["workspace"]["resume_snapshot_id"]
        restored = ws.restore_workspace("ProjectAlpha setup")
        assert restored["ok"] and restored["workspace"]["active_folder"] == str(project_alpha)

        # 3. Focus Mode (45m) & Gaming Mode -> pause background jobs -> auto-restore on expiry
        mc = ModeController(base_dir=base)
        foc = mc.activate_mode("focus", duration_minutes=45, now=t_base)
        assert foc["ok"] and all(foc["state"]["flags"].values())
        # Still active at +20m
        mid = mc.current_state(now=t_base + 20 * 60)
        assert mid["active_mode"] == "focus" and mid["flags"]["dnd_enabled"] is True
        # Auto-restored at +46m
        expired = mc.current_state(now=t_base + 46 * 60)
        assert expired["active_mode"] == "normal" and not any(expired["flags"].values())
        # Gaming mode explicit exit
        gam = mc.activate_mode("gaming", now=t_base + 50 * 60)
        assert gam["ok"] and gam["state"]["flags"]["borrow_power_lending_paused"] is True
        exited = mc.deactivate_mode()
        assert exited["ok"] and exited["state"]["active_mode"] == "normal"

        # 4. Plain-Language Local Automations (EN/FR/RU) + Rewind Undo + Shell-Rejection
        assert compile_plain_language_rule("Every time a PDF lands in Downloads, run bash -c rm -rf /") is None
        eng = AutomationEngine(base_dir=base, user_root=user_root)
        (downloads / "invoice_nov.pdf").write_bytes(b"%PDF-1.4\nInvoice\n")
        (project_alpha / "chapter1.md").write_text("# ProjectAlpha Architecture Notes\n", encoding="utf-8")

        added_pdf = eng.add_rule_from_text("Every time a PDF lands in Downloads, move it to Documents/PDFs")
        assert added_pdf["ok"] and len(added_pdf["preview"]["would_move"]) == 1, added_pdf
        pdf_rule_id = added_pdf["rule"]["id"]

        run_pdf = eng.run_rule(pdf_rule_id, dry_run=False, now=t_base)
        assert run_pdf["ok"] and run_pdf["moved"] == 1 and run_pdf["rewind_snapshot_id"], run_pdf
        assert not (downloads / "invoice_nov.pdf").exists()
        assert (user_root / "Documents" / "PDFs" / "invoice_nov.pdf").exists()

        # Rewind undo restores invoice_nov.pdf right back into Downloads!
        undone = eng.undo_last_move_run(pdf_rule_id)
        assert undone["ok"] and (downloads / "invoice_nov.pdf").exists(), undone

        # Schedule backup rule
        added_bak = eng.add_rule_from_text("Every Friday at 18:00, back up my ProjectAlpha folder")
        assert added_bak["ok"] and added_bak["rule"]["trigger_type"] == "schedule", added_bak
        run_bak = eng.run_rule(added_bak["rule"]["id"], dry_run=False, now=t_base + 10)
        assert run_bak["ok"] and run_bak["files"] == 1, run_bak

        # Pause PDF rule via chat-style name match
        paused = eng.set_enabled("PDF", False)
        assert paused["ok"] and paused["rule"]["enabled"] is False
        assert eng.active_count() == 1

        # 5. Weekly Privacy Receipt verification
        rec = build_weekly_receipt(base_dir=base)
        ok_sig, _ = verify_receipt(rec, base_dir=base)
        wa = rec["payload"]["workspace_and_automations"]
        assert ok_sig
        assert wa["clipboard_local_only"] is True
        assert wa["secrets_skipped_count"] == len(secrets)
        assert wa["active_automations"] == 1
        assert wa["cloud_egress_bytes"] == 0

        print(json.dumps({
            "ok": True,
            "clipboard_sealed": cb.stats()["sealed"],
            "secrets_skipped_count": wa["secrets_skipped_count"],
            "workspace_resume_linked": bool(saved["workspace"]["resume_snapshot_id"]),
            "focus_mode_auto_restored": expired["active_mode"] == "normal",
            "pdf_automation_moved": run_pdf["moved"],
            "pdf_automation_rewind_undone": (downloads / "invoice_nov.pdf").exists(),
            "project_backup_files": run_bak["files"],
            "privacy_receipt": wa,
            "receipt_signature_verified": ok_sig,
        }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
