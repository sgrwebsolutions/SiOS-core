#!/usr/bin/env python3
"""Real end-to-end proof for SiOS 100% Local File Intelligence & Everyday Organizer (ADR 0071)."""
from __future__ import annotations

import json
import struct
import tempfile
import time
import zipfile
from pathlib import Path

from sios.files.index import LocalFileIndex
from sios.files.organizer import (
    apply_batch_rename_by_date,
    apply_folder_cleanup,
    compress_folder_safe,
    deduplicate_to_trash,
    find_duplicates,
    plan_batch_rename_by_date,
    plan_folder_cleanup,
    undo_folder_cleanup,
)
from sios.privacy.receipt import build_weekly_receipt


def _make_minimal_pdf(text: str) -> bytes:
    """Create a valid PDF 1.4 file with an uncompressed text stream readable by pdftotext."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET\n".encode("latin-1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"endstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def _make_png(w: int = 1920, h: int = 1080) -> bytes:
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


def _make_jpeg_with_exif(exif_date: str = "2026:11:15 10:30:00") -> bytes:
    app1 = b"Exif\x00\x00" + exif_date.encode("ascii") + b"\x00"
    return b"\xff\xd8\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1 + b"\xff\xd9"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="sios_files_e2e_") as td:
        root = Path(td)
        base = root / "sios_home"
        workspace = root / "user_files"
        downloads = workspace / "Downloads"
        photos = workspace / "Photos"
        ssh_dir = workspace / ".ssh"
        downloads.mkdir(parents=True)
        photos.mkdir(parents=True)
        ssh_dir.mkdir(parents=True)

        # 1. Real fixtures: PDF, DOCX, Markdown, PNG, JPEG with EXIF, duplicates, .ssh secret, .siosignore
        (workspace / ".siosignore").write_text("ignored_secret.txt\n", encoding="utf-8")
        (workspace / "ignored_secret.txt").write_text("top secret ignored content", encoding="utf-8")
        (ssh_dir / "id_rsa").write_text("PRIVATE KEY DO NOT INDEX", encoding="utf-8")

        pdf_path = downloads / "acme_invoice_2026_11.pdf"
        pdf_path.write_bytes(_make_minimal_pdf("Invoice 2026-11 Consulting Services EUR 1450"))

        docx_path = downloads / "quarterly_report.docx"
        with zipfile.ZipFile(docx_path, "w") as zf:
            zf.writestr("word/document.xml", "<w:document><w:body><w:p><w:t>Remote CLOUD Safety Checklist</w:t></w:p></w:body></w:document>")

        (downloads / "notes.md").write_text("# Vessel Notes\nCheck SysMon IAS logs.\n", encoding="utf-8")
        (downloads / "installer.deb").write_bytes(b"fake-deb-binary" * 200)
        (downloads / "dup_a.bin").write_bytes(b"DUPLICATE-PAYLOAD-BLOCK-" * 512)
        (downloads / "dup_b.bin").write_bytes(b"DUPLICATE-PAYLOAD-BLOCK-" * 512)
        (photos / "IMG_0001.jpg").write_bytes(_make_jpeg_with_exif("2026:11:15 10:30:00"))
        (photos / "screenshot.png").write_bytes(_make_png(1920, 1080))

        # 2. Index locally
        idx = LocalFileIndex(base_dir=base)
        t0 = time.monotonic()
        stats = idx.index_directory(workspace)
        index_ms = round((time.monotonic() - t0) * 1000.0, 2)
        assert stats["indexed"] >= 8, stats
        assert stats["excluded"] >= 1, stats
        assert oct(idx.db_path.stat().st_mode & 0o777) == "0o600"

        # Verify sensitive/ignored files NEVER entered the index
        assert idx.search("PRIVATE KEY DO NOT INDEX") == []
        assert idx.search("top secret ignored content") == []

        # 3. Natural-language EN/FR/RU search
        t1 = time.monotonic()
        hits_en = idx.search("find that invoice PDF from last month")
        hits_fr = idx.search("trouve ma facture PDF")
        hits_ru = idx.search("найди счёт PDF")
        search_ms = round(((time.monotonic() - t1) / 3.0) * 1000.0, 2)
        for label, hits in [("EN", hits_en), ("FR", hits_fr), ("RU", hits_ru)]:
            assert hits and any("acme_invoice_2026_11.pdf" in h["path"] for h in hits), (label, hits)

        # Verify DOCX & image EXIF/dimensions indexed
        assert any("quarterly_report.docx" in h["path"] for h in idx.search("Remote CLOUD Safety"))
        assert any("IMG_0001.jpg" in h["path"] for h in idx.search("2026:11:15"))

        # 4. Duplicate finder + safe Rewind-backed dedup
        dups = find_duplicates(downloads)
        assert len(dups["groups"]) == 1 and dups["wasted_bytes"] > 0, dups
        dry_dedup = deduplicate_to_trash(downloads, confirm=False, base_dir=base)
        assert dry_dedup["dry_run"] is True and (downloads / "dup_b.bin").exists()
        real_dedup = deduplicate_to_trash(downloads, confirm=True, base_dir=base)
        assert real_dedup["moved"] == 1 and real_dedup["rewind_snapshot_id"]

        # 5. Smart Downloads cleanup + Rewind undo proof
        before_names = sorted(p.name for p in downloads.iterdir() if p.is_file())
        plan = plan_folder_cleanup(downloads)
        assert plan["count"] >= 4, plan
        applied = apply_folder_cleanup(downloads, base_dir=base)
        assert applied["ok"] and applied["rewind_snapshot_id"]
        assert not (downloads / "acme_invoice_2026_11.pdf").exists()
        assert (downloads / "Documents" / "acme_invoice_2026_11.pdf").exists()

        # Undo via Rewind!
        undone = undo_folder_cleanup(downloads, applied["rewind_snapshot_id"], base_dir=base)
        assert undone["ok"], undone
        after_undo_names = sorted(p.name for p in downloads.iterdir() if p.is_file())
        assert before_names == after_undo_names, (before_names, after_undo_names)

        # 6. EXIF/mtime batch rename
        rplan = plan_batch_rename_by_date(photos)
        assert any("2026-11-15_IMG_0001.jpg" in m["dst"] for m in rplan), rplan
        rapplied = apply_batch_rename_by_date(photos, base_dir=base)
        assert rapplied["renamed"] == 2 and rapplied["rewind_snapshot_id"]

        # 7. Safe archive compression
        arc = compress_folder_safe(photos, root / "photos_backup.zip", fmt="zip")
        assert arc["ok"] and arc["files"] == 2

        # 8. Weekly Privacy Receipt includes file_intelligence
        receipt = build_weekly_receipt(base_dir=base)
        fi = receipt["payload"]["file_intelligence"]
        assert fi["indexed_files"] >= 8
        assert fi["index_local_only"] is True
        assert fi["cloud_egress_bytes"] == 0
        assert fi["sensitive_dirs_excluded"] is True

        summary = {
            "ok": True,
            "indexed_files": fi["indexed_files"],
            "index_ms": index_ms,
            "avg_search_ms": search_ms,
            "en_fr_ru_search_ok": True,
            "duplicates_found": len(dups["groups"]),
            "wasted_bytes": dups["wasted_bytes"],
            "cleanup_moved": applied["moved"],
            "rewind_undo_restored_exact": before_names == after_undo_names,
            "exif_batch_renamed": rapplied["renamed"],
            "archive_files": arc["files"],
            "privacy_receipt": fi,
        }
        print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
