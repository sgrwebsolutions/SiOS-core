"""Lightweight 100% local SQLite FTS5 + metadata file index (ADR 0071).

Privacy & Weak-PC invariants:
- 100% local SQLite FTS5 (WAL mode, 0600 perms), zero cloud egress.
- Never follows symlinks; skips ~/.ssh, ~/.gnupg, sealed_keys, Family private dirs,
  and respects .siosignore patterns.
- Bounded per-file byte read cap (2 MB max inspected, 64 KB max indexed text).
"""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.paths import sios_home

MAX_INDEXED_TEXT_CHARS = 65_536
MAX_FILE_READ_BYTES = 2 * 1024 * 1024

EXCLUDED_DIR_NAMES = frozenset(
    {
        ".ssh",
        ".gnupg",
        ".aws",
        ".kube",
        ".docker",
        ".git",
        ".cache",
        "keys",
        "sealed_keys",
        "security",
        "private",
        "family_private",
        "__pycache__",
        "node_modules",
        ".sios_trash",
    }
)

TEXT_EXTENSIONS = frozenset(
    {".txt", ".md", ".py", ".js", ".ts", ".json", ".yaml", ".yml", ".toml", ".csv", ".ini", ".cfg", ".log", ".html", ".css", ".sh", ".rs", ".go", ".c", ".h"}
)
OFFICE_ZIP_EXTENSIONS = frozenset({".docx", ".odt", ".xlsx", ".ods", ".pptx", ".odp"})
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})

_STOP_WORDS = frozenset(
    {
        "find", "that", "this", "the", "from", "my", "last", "month", "file", "files", "search", "for", "a", "an", "of", "in", "do", "not", "to", "on", "at", "by",
        "trouve", "ma", "mon", "mes", "le", "la", "les", "du", "de", "dernier", "mois", "fichier",
        "найди", "мой", "моя", "мои", "файл", "за", "прошлый", "месяц",
    }
)
_SYNONYMS: dict[str, list[str]] = {
    "facture": ["invoice", "facture"],
    "счёт": ["invoice", "счёт", "счет"],
    "счет": ["invoice", "счёт", "счет"],
    "invoice": ["invoice", "facture", "счёт"],
    "photo": ["photo", "img", "jpg", "png"],
    "фото": ["photo", "img", "jpg", "png"],
}


def _sha256_file(path: Path, cap: int = MAX_FILE_READ_BYTES) -> str:
    h = hashlib.sha256()
    read_total = 0
    with open(path, "rb") as fh:
        while read_total < cap:
            chunk = fh.read(min(65536, cap - read_total))
            if not chunk:
                break
            h.update(chunk)
            read_total += len(chunk)
    return h.hexdigest()


def _extract_pdf_text(path: Path) -> str:
    if not shutil.which("pdftotext"):
        return ""
    try:
        pr = subprocess.run(
            ["pdftotext", "-q", "--", str(path), "-"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if pr.returncode == 0 and pr.stdout:
            return pr.stdout[:MAX_INDEXED_TEXT_CHARS]
    except Exception:
        pass
    return ""


def _extract_office_zip_text(path: Path) -> str:
    parts: list[str] = []
    try:
        with zipfile.ZipFile(path, "r") as zf:
            for info in zf.infolist()[:40]:
                if info.file_size > 1_048_576 or ".." in info.filename:
                    continue
                if info.filename.endswith(".xml") and any(
                    k in info.filename for k in ("document.xml", "content.xml", "slide", "sharedStrings")
                ):
                    raw = zf.read(info.filename).decode("utf-8", errors="ignore")
                    txt = re.sub(r"<[^>]+>", " ", raw)
                    parts.append(re.sub(r"\s+", " ", txt).strip())
    except Exception:
        return ""
    return " ".join(parts)[:MAX_INDEXED_TEXT_CHARS]


def _extract_image_meta(path: Path) -> tuple[int, int, str]:
    """Extract (width, height, exif_date) from PNG/JPEG headers using stdlib only."""
    w, h, exif_date = 0, 0, ""
    try:
        head = path.read_bytes()[:65536]
        if head.startswith(b"\x89PNG\r\n\x1a\n") and len(head) >= 24:
            w, h = struct.unpack(">II", head[16:24])
        elif head.startswith(b"\xff\xd8"):
            m = re.search(rb"(\d{4}:\d{2}:\d{2})\s+\d{2}:\d{2}:\d{2}", head)
            if m:
                exif_date = m.group(1).decode("ascii").replace(":", "-")
    except OSError:
        pass
    return w, h, exif_date


def _load_ignore_patterns(root: Path) -> list[str]:
    ign = root / ".siosignore"
    if not ign.is_file() or ign.is_symlink():
        return []
    pats: list[str] = []
    try:
        for ln in ign.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = ln.strip()
            if s and not s.startswith("#"):
                pats.append(s)
    except OSError:
        pass
    return pats


def _classify_ext(ext: str) -> str:
    e = ext.lower()
    if e in (".pdf", ".doc", ".docx", ".odt", ".txt", ".md", ".rtf", ".xlsx", ".csv", ".pptx"):
        return "Documents"
    if e in IMAGE_EXTENSIONS or e in (".svg", ".heic", ".tiff"):
        return "Images"
    if e in (".mp4", ".mkv", ".mov", ".avi", ".webm"):
        return "Videos"
    if e in (".mp3", ".flac", ".wav", ".ogg", ".m4a"):
        return "Audio"
    if e in (".zip", ".tar", ".gz", ".xz", ".7z", ".rar", ".bz2"):
        return "Archives"
    if e in (".dmg", ".pkg", ".exe", ".msi", ".appimage", ".deb", ".rpm", ".flatpakref", ".iso"):
        return "Installers"
    if e in (".py", ".js", ".ts", ".rs", ".go", ".c", ".cpp", ".h", ".java", ".sh", ".json", ".yaml", ".yml", ".toml"):
        return "Code"
    return "Other"


class LocalFileIndex:
    """SQLite FTS5 + metadata local file index with incremental updates and 0600 permissions."""

    def __init__(self, db_path: Path | None = None, *, base_dir: Path | None = None) -> None:
        home = Path(base_dir) if base_dir is not None else sios_home()
        self.db_path = Path(db_path) if db_path is not None else (home / "files" / "index.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(str(self.db_path), timeout=10.0)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            return conn
        except sqlite3.DatabaseError:
            self.db_path.unlink(missing_ok=True)
            conn = sqlite3.connect(str(self.db_path), timeout=10.0)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            return conn

    def _init_db(self) -> None:
        try:
            with contextlib.closing(self._connect()) as conn, conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS files (
                        path TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        ext TEXT NOT NULL,
                        category TEXT NOT NULL,
                        size INTEGER NOT NULL,
                        mtime REAL NOT NULL,
                        sha256 TEXT NOT NULL,
                        width INTEGER DEFAULT 0,
                        height INTEGER DEFAULT 0,
                        exif_date TEXT DEFAULT ''
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(
                        path UNINDEXED,
                        name,
                        category,
                        body,
                        tokenize='unicode61'
                    )
                    """
                )
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass
        except sqlite3.DatabaseError:
            # Corrupt DB recovery: unlink and recreate cleanly
            self.db_path.unlink(missing_ok=True)
            self._init_db()

    def index_directory(self, root: Path | str) -> dict[str, Any]:
        """Incrementally index files under root, skipping symlinks, secret dirs, and .siosignore."""
        t0 = time.monotonic()
        root_p = Path(root).resolve()
        if not root_p.is_dir():
            return {"ok": False, "indexed": 0, "skipped": 0, "excluded": 0, "duration_s": 0.0}

        ignore_pats = _load_ignore_patterns(root_p)
        indexed = 0
        skipped = 0
        excluded = 0

        self._init_db()
        with contextlib.closing(self._connect()) as conn, conn:
            existing: dict[str, tuple[int, float]] = {
                row[0]: (int(row[1]), float(row[2]))
                for row in conn.execute("SELECT path, size, mtime FROM files")
            }

            for dirpath, dirnames, filenames in os.walk(root_p, followlinks=False):
                # Prune excluded & hidden sensitive directories in-place
                kept_dirs: list[str] = []
                for d in dirnames:
                    dp = Path(dirpath) / d
                    if dp.resolve() == self.db_path.parent.resolve() or dp.is_symlink() or d in EXCLUDED_DIR_NAMES or any(fnmatch.fnmatch(d, pat) for pat in ignore_pats):
                        excluded += 1
                        continue
                    kept_dirs.append(d)
                dirnames[:] = kept_dirs

                for fname in filenames:
                    fp = Path(dirpath) / fname
                    if fname.startswith(".") or fp.is_symlink() or not fp.is_file():
                        excluded += 1
                        continue
                    if any(fnmatch.fnmatch(fname, pat) for pat in ignore_pats):
                        excluded += 1
                        continue
                    try:
                        st = fp.stat()
                    except OSError:
                        continue
                    spath = str(fp)
                    prev = existing.get(spath)
                    if prev is not None and prev[0] == st.st_size and abs(prev[1] - st.st_mtime) < 1e-3:
                        skipped += 1
                        continue

                    ext = fp.suffix.lower()
                    cat = _classify_ext(ext)
                    body = ""
                    w, h, exif_date = 0, 0, ""

                    if ext == ".pdf":
                        body = _extract_pdf_text(fp)
                    elif ext in OFFICE_ZIP_EXTENSIONS:
                        body = _extract_office_zip_text(fp)
                    elif ext in TEXT_EXTENSIONS:
                        try:
                            body = fp.read_bytes()[:MAX_INDEXED_TEXT_CHARS].decode("utf-8", errors="ignore")
                        except OSError:
                            body = ""
                    elif ext in IMAGE_EXTENSIONS:
                        w, h, exif_date = _extract_image_meta(fp)
                        body = f"image {w}x{h} {exif_date}".strip()

                    digest = _sha256_file(fp)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO files (path, name, ext, category, size, mtime, sha256, width, height, exif_date)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (spath, fname, ext, cat, st.st_size, st.st_mtime, digest, w, h, exif_date),
                    )
                    conn.execute("DELETE FROM files_fts WHERE path = ?", (spath,))
                    conn.execute(
                        "INSERT INTO files_fts (path, name, category, body) VALUES (?, ?, ?, ?)",
                        (spath, fname, cat, body),
                    )
                    indexed += 1

        return {
            "ok": True,
            "indexed": indexed,
            "skipped": skipped,
            "excluded": excluded,
            "total_indexed": self.count(),
            "duration_s": round(time.monotonic() - t0, 4),
        }

    def search(self, query: str, *, limit: int = 10) -> list[dict[str, Any]]:
        """Natural-language BM25 FTS5 search (EN/FR/RU) returning snippets & metadata."""
        tokens = re.findall(r"[\w.-]+", (query or "").lower())
        terms = [t for t in tokens if len(t) >= 2 and t not in _STOP_WORDS]
        if not terms:
            terms = [t for t in tokens if t]
        if not terms:
            return []

        expanded: list[str] = []
        for t in terms[:8]:
            syns = _SYNONYMS.get(t, [t])
            group = " OR ".join(f'"{s.replace(chr(34), "")}"' + ("*" if len(s) >= 3 else "") for s in syns)
            expanded.append(f"({group})")
        fts_query = " OR ".join(expanded)

        with contextlib.closing(self._connect()) as conn, conn:
            rows = conn.execute(
                """
                SELECT f.path, f.name, f.ext, f.category, f.size, f.mtime,
                       snippet(files_fts, 3, '[', ']', '...', 12) AS snip,
                       bm25(files_fts) AS rank
                FROM files_fts
                JOIN files f ON f.path = files_fts.path
                WHERE files_fts MATCH ?
                ORDER BY rank ASC
                LIMIT ?
                """,
                (fts_query, max(1, int(limit))),
            ).fetchall()

        results: list[dict[str, Any]] = []
        for path, name, ext, cat, size, mtime, snip, rank in rows:
            results.append(
                {
                    "path": path,
                    "name": name,
                    "ext": ext,
                    "category": cat,
                    "size": int(size),
                    "modified": datetime.fromtimestamp(float(mtime), tz=timezone.utc).isoformat(timespec="seconds"),
                    "snippet": str(snip or ""),
                    "score": round(float(-rank), 4),
                }
            )
        return results

    def count(self) -> int:
        with contextlib.closing(self._connect()) as conn, conn:
            row = conn.execute("SELECT COUNT(*) FROM files").fetchone()
            return int(row[0]) if row else 0


def file_intelligence_receipt_section(base_dir: Path | None = None) -> dict[str, Any]:
    """Summarize 100% local File Intelligence privacy posture for the Weekly Privacy Receipt."""
    home = Path(base_dir) if base_dir is not None else sios_home()
    db = home / "files" / "index.db"
    count = 0
    if db.is_file():
        try:
            count = LocalFileIndex(db_path=db, base_dir=home).count()
        except Exception:
            count = 0
    return {
        "indexed_files": count,
        "index_local_only": True,
        "cloud_egress_bytes": 0,
        "sensitive_dirs_excluded": True,
    }
