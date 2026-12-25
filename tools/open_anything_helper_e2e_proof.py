#!/usr/bin/env python3
"""Real end-to-end proof for ADR 0066: Universal Open Anything + Manual Mode Struggle Helper."""
from __future__ import annotations

import json
import os
import plistlib
import subprocess
import tempfile
import zipfile
from pathlib import Path

from sios.helper.detector import StruggleDetector, StruggleEvent, SuppressionContext
from sios.helper.flow import HelpFlowSession, HelpFlowState, helper_privacy_receipt_section
from sios.helper.screen import FocusedWindow, _scrub_text
from sios.opener.ladder import hardened_open
from sios.opener.universal import (
    detect_magic_kind,
    inspect_archive_safe,
    inspect_linux_package_or_portable,
    inspect_macos_dmg_or_pkg,
    synthesize_viewer_for_unknown,
)
from sios.privacy.receipt import build_weekly_receipt


def _build_real_dmg_fixture(tmpdir: Path) -> Path:
    stage = tmpdir / "dmg_stage"
    contents = stage / "VLC.app" / "Contents"
    contents.mkdir(parents=True, exist_ok=True)
    plist_bytes = plistlib.dumps(
        {
            "CFBundleDisplayName": "VLC",
            "CFBundleName": "VLC",
            "CFBundleIdentifier": "org.videolan.vlc",
            "CFBundleShortVersionString": "3.0.21",
        }
    )
    (contents / "Info.plist").write_bytes(plist_bytes)
    dmg_path = tmpdir / "VLC-3.0.21-universal.dmg"
    subprocess.run(
        ["7z", "a", "-t7z", str(dmg_path), "VLC.app"],
        cwd=str(stage),
        check=True,
        capture_output=True,
    )
    return dmg_path


def run_proof() -> dict:
    report: dict = {"checks": {}}
    with tempfile.TemporaryDirectory(prefix="sios_adr0066_proof_") as td:
        root = Path(td)
        os.environ["SIOS_HOME"] = str(root / "sios_home")
        (root / "sios_home").mkdir(parents=True, exist_ok=True)

        # 1. Real .dmg fixture with Info.plist
        dmg = _build_real_dmg_fixture(root)
        meta = inspect_macos_dmg_or_pkg(dmg)
        assert meta.safety_ok, meta.safety_note
        assert meta.app_name == "VLC", f"expected VLC, got {meta.app_name}"
        assert meta.bundle_id == "org.videolan.vlc", f"expected bundle_id, got {meta.bundle_id}"
        assert meta.version == "3.0.21", f"expected 3.0.21, got {meta.version}"
        assert meta.resolution_priority == "native_linux", meta.resolution_priority
        opened_dmg = hardened_open(dmg)
        assert opened_dmg.ok and opened_dmg.details.get("bundle_id") == "org.videolan.vlc"
        report["checks"]["real_dmg_info_plist"] = {
            "app_name": meta.app_name,
            "bundle_id": meta.bundle_id,
            "version": meta.version,
            "resolution_priority": meta.resolution_priority,
            "extracted_via": meta.extracted_via,
        }

        # 2. Priority (b) web_pwa, (c) darling, (d) guided_fallback
        notion_dmg = root / "Notion-mac.dmg"
        notion_dmg.write_bytes(b"koly" + b"\x00" * 16)
        m_web = inspect_macos_dmg_or_pkg(notion_dmg, has_darling=False)
        assert m_web.resolution_priority == "web_pwa", m_web.resolution_priority

        obscure_dmg = root / "ObscureMacTool.dmg"
        obscure_dmg.write_bytes(b"koly" + b"\x00" * 16)
        m_darling = inspect_macos_dmg_or_pkg(obscure_dmg, has_darling=True)
        assert m_darling.resolution_priority == "darling", m_darling.resolution_priority
        m_guided = inspect_macos_dmg_or_pkg(obscure_dmg, has_darling=False)
        assert m_guided.resolution_priority == "guided_fallback", m_guided.resolution_priority
        report["checks"]["macos_priority_ladder"] = {
            "a_native": meta.resolution_priority,
            "b_web_pwa": m_web.resolution_priority,
            "c_darling": m_darling.resolution_priority,
            "d_guided": m_guided.resolution_priority,
        }

        # 3. Path-traversal & zip-bomb archives refused
        evil_zip = root / "traversal.zip"
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr("../../etc/pwned", "nope")
        res_trav = inspect_archive_safe(evil_zip)
        assert not res_trav["ok"] and "traversal" in res_trav["reason"].lower()

        bomb_zip = root / "bomb.zip"
        with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("zeros.bin", b"\x00" * (2 * 1024 * 1024))
        res_bomb = inspect_archive_safe(bomb_zip, max_ratio=50.0)
        assert not res_bomb["ok"] and "zip_bomb" in res_bomb["reason"].lower()
        report["checks"]["archive_security"] = {
            "traversal_refused": not res_trav["ok"],
            "zip_bomb_refused": not res_bomb["ok"],
        }

        # 4. Linux packages & portables: .AppImage, .flatpakref
        appimg = root / "MyTool.AppImage"
        appimg.write_bytes(b"\x7fELF" + b"\x00" * 64)
        appimg_res = inspect_linux_package_or_portable(appimg, has_fuse=False)
        assert appimg_res["ok"] and "--appimage-extract-and-run" in appimg_res["command"]
        assert appimg_res["env"].get("APPIMAGE_EXTRACT_AND_RUN") == "1"

        fpref = root / "org.videolan.VLC.flatpakref"
        fpref.write_text("[Flatpak Ref]\nName=org.videolan.VLC\nTitle=VLC\nUrl=https://dl.flathub.org/repo/\n", encoding="utf-8")
        fp_res = inspect_linux_package_or_portable(fpref)
        assert fp_res["ok"] and fp_res["app_id"] == "org.videolan.VLC"
        report["checks"]["linux_packages"] = {
            "appimage_fuse_free": "--appimage-extract-and-run" in appimg_res["command"],
            "flatpakref_parsed": fp_res["app_id"],
        }

        # 5. Magic-byte detection catches extension mismatch
        disguised = root / "mystery.xyz"
        disguised.write_bytes(b"%PDF-1.7\n%fake pdf body\n")
        magic = detect_magic_kind(disguised)
        assert magic["kind"] == "pdf" and magic["mismatch"] is True
        report["checks"]["magic_bytes"] = {
            "detected_kind": magic["kind"],
            "extension_mismatch": magic["mismatch"],
        }

        # 6. Unknown .qzx file -> SelfImprovementLoop synthesizes safe viewer recipe
        unk = root / "telemetry.qzx"
        unk.write_bytes(b"QZX1\x00hello-sios-data")
        synth = synthesize_viewer_for_unknown(unk, home=root / "sios_home")
        assert synth["ok"] is True and synth["status"] in ("applied", "learned")
        report["checks"]["self_improvement_viewer"] = {
            "recipe": synth.get("recipe_id") or synth.get("recipe_name") or synth.get("extension"),
            "status": synth["status"],
        }

        # 7. Screen-Aware Manual Mode Struggle Helper (EN/FR/RU + Rewind + Privacy Receipt)
        scrubbed = _scrub_text("Bitwarden password=supersecret123 user@example.com")
        assert "supersecret123" not in scrubbed and "user@example.com" not in scrubbed

        win_ctx = FocusedWindow(
            title="Files — report.docx",
            app_id="nautilus",
            timestamp=1000.0,
        )

        prompts_by_lang = {}
        for lang in ("en", "fr", "ru"):
            det = StruggleDetector(profile_path=root / f"prof_{lang}.json", log_path=root / f"log_{lang}.jsonl")
            offer = None
            for i in range(4):
                d = det.observe(
                    StruggleEvent(kind="app_launch_failed", target="report.docx", detail="exit 1", timestamp=1000.0 + i * 2),
                )
                if d.offer is not None:
                    offer = d.offer
                    break
            assert offer is not None, "no offer triggered"
            session = HelpFlowSession(det, lang=lang)
            turn1 = session.start_offer(offer, screen_context=win_ctx)
            assert turn1.state == HelpFlowState.OFFERED
            turn2 = session.accept_offer()
            assert turn2.state == HelpFlowState.CONFIRMING
            prompts_by_lang[lang] = {"offer": turn1.prompt, "confirm": turn2.prompt}
            if lang == "en":
                turn3 = session.execute_selected(dry_run=True)
                assert turn3.state == HelpFlowState.DONE
                assert session.last_result is not None
                assert session.last_result.details.get("rewind_snapshot_id"), "Rewind checkpoint missing"

        # Verify suppression (DND, Privacy Mode, Family private boundary) & dismiss backoff
        assert SuppressionContext(dnd_enabled=True).blocked_reason() == "suppressed:dnd_enabled"
        assert SuppressionContext(privacy_mode=True).blocked_reason() == "suppressed:privacy_mode"
        assert SuppressionContext(family_private_boundary=True).blocked_reason() == "suppressed:family_private_boundary"

        det_sup = StruggleDetector(profile_path=root / "prof_sup.json", log_path=root / "log_sup.jsonl")
        sup_offer = None
        for i in range(4):
            d = det_sup.observe(StruggleEvent(kind="app_launch_failed", target="broken.app", timestamp=2000.0 + i))
            if d.offer is not None:
                sup_offer = d.offer
                break
        assert sup_offer is not None
        cd = det_sup.record_no_thanks(sup_offer, now=2010.0)
        assert cd > 0

        # Verify signed Weekly Privacy Receipt includes struggle_helper with zero cloud egress
        receipt = build_weekly_receipt(root / "sios_home")
        sh_sec = receipt["payload"]["struggle_helper"]
        assert sh_sec["screen_data_left_pc"] is False
        assert sh_sec["cloud_egress_bytes"] == 0
        assert sh_sec["local_assists_count"] >= 1
        report["checks"]["struggle_helper"] = {
            "prompts": prompts_by_lang,
            "sensitive_scrubbed": True,
            "suppression_ok": True,
            "dismiss_cooldown_s": cd,
            "privacy_receipt_section": sh_sec,
        }

    report["ok"] = True
    return report


if __name__ == "__main__":
    out = run_proof()
    print(json.dumps(out, indent=2, ensure_ascii=False))
