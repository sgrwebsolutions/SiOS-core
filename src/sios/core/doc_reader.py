"""Offline Everyday Document & PDF Reader (ADR 0116).

Pure-local, read-only document inspection and text extraction plus safe
two-step plain-text export without overwriting originals.

Security invariants:
- Strictly enforces the Audit 4 user-folder allowlist:
  ~/Desktop, ~/Documents, ~/Downloads, ~/Pictures, ~/Music, ~/Videos, and SIOS_HOME.
- Refuses symlinks (file or ancestor), path traversal, hidden/sensitive paths
  (.ssh, .gnupg, .aws, .env, etc.), non-regular files, and files > 50 MiB.
- .pdf uses pdftotext/pdfinfo via subprocess.run([...], shell=False, timeout=10)
  when available, with a graceful plain-English fallback if poppler-utils is absent.
- .docx/.odt use stdlib zipfile + xml.etree.ElementTree with a strict 10 MiB
  uncompressed read cap to prevent zip bombs.
- Two-step export: preview_export_text() -> single-use confirm_token ->
  execute_export_text() writes a collision-safe .txt file (0o600) beside the original.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import shutil
import stat
import subprocess
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from sios.security.guard import (
    ALLOWED_USER_HOME_DIRS,
    check_user_file_access,
    has_hidden_component,
    is_secret_path,
)

_SHELL_META_RE = re.compile(r"(?:[;|\x60]|&&|\|\||\$\(|\n|\r)")
_MAX_FILE_BYTES = 50 * 1024 * 1024
_MAX_ZIP_XML_BYTES = 10 * 1024 * 1024  # 10 MiB uncompressed cap for .docx/.odt
_TOKEN_TTL_SECONDS = 1800
_MAX_PENDING_TOKENS = 64
_PDF_TIMEOUT_SECONDS = 10

SUPPORTED_FORMATS: frozenset[str] = frozenset(
    {"pdf", "docx", "odt", "txt", "md", "csv", "json", "html", "htm", "xml", "log"}
)


class _PlainHTMLTextParser(HTMLParser):
    """Strip scripts, styles, and HTML tags into readable plain text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in ("script", "style", "noscript"):
            self._skip_depth += 1
        elif low in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in ("script", "style", "noscript") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif low in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        lines = [line.strip() for line in raw.splitlines()]
        out: list[str] = []
        blank = 0
        for line in lines:
            if not line:
                blank += 1
                if blank <= 1 and out:
                    out.append("")
            else:
                blank = 0
                out.append(line)
        return "\n".join(out).strip()


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _human_size(num_bytes: int) -> str:
    size = float(max(0, int(num_bytes)))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{int(num_bytes)} B"


def _resolve_base_dir(base_dir: Path | str | None = None) -> Path:
    if base_dir is not None:
        return Path(base_dir)
    env = os.environ.get("SIOS_HOME")
    if env:
        return Path(env)
    return Path.home() / ".sios"


def _resolve_home_dir(home_dir: Path | str | None = None) -> Path:
    if home_dir is not None:
        return Path(home_dir)
    return Path.home()


def _tokens_path(base_dir: Path | str | None = None) -> Path:
    return _resolve_base_dir(base_dir) / "doc_export_tokens.json"


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{secrets.token_hex(4)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(str(tmp), mode)
    os.replace(str(tmp), str(path))
    os.chmod(str(path), mode)


def _atomic_write_json(path: Path, payload: Any) -> None:
    raw = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    _atomic_write_bytes(path, raw, mode=0o600)


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _has_symlink_component(path: Path, stop_at: Path) -> bool:
    cur = path
    stop_real = os.path.realpath(str(stop_at))
    for _ in range(64):
        try:
            st = os.lstat(str(cur))
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            return True
        if os.path.realpath(str(cur)) == stop_real:
            return False
        parent = cur.parent
        if parent == cur:
            return False
        cur = parent
    return True


def _validate_allowlisted_path(
    raw_path: str,
    *,
    home_dir: Path,
    base_dir: Path,
    require_existing_file: bool = True,
    require_existing_dir: bool = False,
) -> tuple[bool, str, Path | None]:
    """Validate path is strictly inside Audit 4 allowlisted user folders or SIOS_HOME."""
    clean = str(raw_path or "").strip()
    if not clean:
        return False, "Please provide a document path inside your standard user folders.", None
    if _SHELL_META_RE.search(clean):
        return False, "Refused: document paths cannot contain shell operators.", None

    home_real = Path(os.path.realpath(str(home_dir)))
    base_real = Path(os.path.realpath(str(base_dir)))

    if clean.startswith("~"):
        tail = clean[1:].lstrip("/")
        p_raw = home_real / tail if tail else home_real
    else:
        p_raw = Path(clean)
        if not p_raw.is_absolute():
            p_raw = home_real / p_raw

    if ".." in p_raw.parts:
        return False, "Refused: path traversal ('..') is not allowed.", None

    blocked, why = is_secret_path(p_raw)
    if blocked:
        return False, f"Refused: {why}.", None

    if p_raw.is_symlink() or _has_symlink_component(p_raw, home_real) or _has_symlink_component(p_raw, base_real):
        return False, "Refused: Document Reader does not open symlinks.", None

    try:
        real = Path(os.path.realpath(str(p_raw)))
    except OSError:
        return False, "Refused: path could not be resolved safely.", None

    b2, w2 = is_secret_path(real)
    if b2:
        return False, f"Refused: {w2}.", None

    in_sios_home = False
    try:
        rel_base = real.relative_to(base_real)
        in_sios_home = True
    except ValueError:
        rel_base = None

    if in_sios_home and rel_base is not None:
        if has_hidden_component(rel_base):
            return False, "Refused: hidden files and hidden folders cannot be opened.", None
    else:
        allowed, req_confirm, access_why = check_user_file_access(
            p_raw,
            operation="read",
            confirmed=False,
            home_dir=home_real,
        )
        if not allowed or req_confirm:
            return False, f"Refused: {access_why}", None
        try:
            rel_home = real.relative_to(home_real)
        except ValueError:
            return (
                False,
                "Refused: Document Reader only works inside Desktop, Documents, Downloads, Pictures, Music, Videos, or SIOS_HOME.",
                None,
            )
        if not rel_home.parts or rel_home.parts[0] not in ALLOWED_USER_HOME_DIRS:
            return (
                False,
                "Refused: Document Reader only works inside Desktop, Documents, Downloads, Pictures, Music, Videos, or SIOS_HOME.",
                None,
            )
        if has_hidden_component(rel_home):
            return False, "Refused: hidden files and hidden folders cannot be opened.", None

    if require_existing_dir:
        if not real.exists() or not real.is_dir() or real.is_symlink():
            return False, "Refused: output folder must be an existing allowlisted folder.", None
        return True, "ok", real

    if require_existing_file:
        if not real.exists():
            return False, "Document not found inside your allowed user folders.", None
        try:
            st = os.lstat(str(real))
        except OSError:
            return False, "Refused: could not inspect that document safely.", None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return False, "Refused: Document Reader only opens regular files.", None
        if st.st_size > _MAX_FILE_BYTES:
            return (
                False,
                f"Refused: document is too large ({_human_size(st.st_size)}). Maximum size is 50 MB.",
                None,
            )

    return True, "ok", real


def _read_zip_member_bounded(zf: zipfile.ZipFile, member: str, max_bytes: int = _MAX_ZIP_XML_BYTES) -> bytes:
    info = zf.getinfo(member)
    if info.file_size > max_bytes:
        raise ValueError(
            f"Refused: uncompressed document XML exceeds the {max_bytes // (1024 * 1024)} MB safety limit."
        )
    chunks: list[bytes] = []
    total = 0
    with zf.open(info, "r") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"Refused: uncompressed document XML exceeds the {max_bytes // (1024 * 1024)} MB safety limit."
                )
            chunks.append(chunk)
    return b"".join(chunks)


def _extract_docx(path: Path) -> tuple[str, int | None, str | None]:
    with zipfile.ZipFile(str(path), "r") as zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError("Invalid .docx file: missing word/document.xml.")
        xml_bytes = _read_zip_member_bounded(zf, "word/document.xml")
    root = ET.fromstring(xml_bytes)
    paragraphs: list[str] = []
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag == "p":
            texts = [
                sub.text
                for sub in elem.iter()
                if sub.tag.rsplit("}", 1)[-1] == "t" and sub.text
            ]
            if texts:
                paragraphs.append("".join(texts))
    return "\n".join(paragraphs).strip(), None, None


def _extract_odt(path: Path) -> tuple[str, int | None, str | None]:
    with zipfile.ZipFile(str(path), "r") as zf:
        if "content.xml" not in zf.namelist():
            raise ValueError("Invalid .odt file: missing content.xml.")
        xml_bytes = _read_zip_member_bounded(zf, "content.xml")
    root = ET.fromstring(xml_bytes)
    paragraphs: list[str] = []
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag in ("p", "h"):
            text = "".join(elem.itertext()).strip()
            if text:
                paragraphs.append(text)
    return "\n".join(paragraphs).strip(), None, None


def _extract_pdf(path: Path) -> tuple[str, int | None, str | None]:
    pdftotext_bin = shutil.which("pdftotext")
    pdfinfo_bin = shutil.which("pdfinfo")
    pages: int | None = None

    if pdfinfo_bin:
        try:
            proc_info = subprocess.run(
                [pdfinfo_bin, str(path)],
                shell=False,
                capture_output=True,
                text=True,
                timeout=_PDF_TIMEOUT_SECONDS,
                check=False,
            )
            if proc_info.returncode == 0:
                for line in proc_info.stdout.splitlines():
                    if line.lower().startswith("pages:"):
                        val = line.split(":", 1)[1].strip()
                        if val.isdigit():
                            pages = int(val)
                        break
        except (OSError, subprocess.TimeoutExpired):
            pass

    if not pdftotext_bin:
        notice = (
            "PDF text extraction tool (pdftotext / poppler-utils) is not installed on this machine. "
            "Install poppler-utils to extract text from PDFs offline."
        )
        return "", pages, notice

    try:
        proc = subprocess.run(
            [pdftotext_bin, "-enc", "UTF-8", str(path), "-"],
            shell=False,
            capture_output=True,
            text=True,
            timeout=_PDF_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "", pages, "PDF extraction timed out after 10 seconds."
    except OSError as exc:
        return "", pages, f"Could not run pdftotext: {exc}"

    if proc.returncode != 0:
        err = (proc.stderr or "").strip() or "pdftotext could not read this PDF."
        return "", pages, err

    return proc.stdout.strip(), pages, None


def _extract_plain_family(path: Path, fmt: str) -> tuple[str, int | None, str | None]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    if fmt in ("html", "htm"):
        parser = _PlainHTMLTextParser()
        parser.feed(raw)
        parser.close()
        return parser.get_text(), None, None
    if fmt == "xml":
        try:
            root = ET.fromstring(raw)
            text = "\n".join(s.strip() for s in root.itertext() if s and s.strip())
            return text, None, None
        except ET.ParseError:
            return raw.strip(), None, None
    return raw.strip(), None, None


def _extract_text_for_file(path: Path, fmt: str) -> tuple[str, int | None, str | None]:
    if fmt == "pdf":
        return _extract_pdf(path)
    if fmt == "docx":
        return _extract_docx(path)
    if fmt == "odt":
        return _extract_odt(path)
    return _extract_plain_family(path, fmt)


def inspect_document(
    path: str,
    max_preview_chars: int = 1200,
    max_text_chars: int = 50000,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Read-only offline inspection and text extraction for everyday documents and PDFs."""
    home = _resolve_home_dir(home_dir)
    base = _resolve_base_dir(base_dir)
    ok, msg, real = _validate_allowlisted_path(
        path, home_dir=home, base_dir=base, require_existing_file=True
    )
    if not ok or real is None:
        return {"ok": False, "refused": True, "error": msg}

    fmt = real.suffix.lower().lstrip(".")
    if fmt not in SUPPORTED_FORMATS:
        return {
            "ok": False,
            "refused": True,
            "error": (
                f"Unsupported document format '.{fmt or 'unknown'}'. "
                "Supported formats: pdf, docx, odt, txt, md, csv, json, html, xml, log."
            ),
        }

    size_bytes = os.lstat(str(real)).st_size
    try:
        full_text, pages, warning = _extract_text_for_file(real, fmt)
    except (zipfile.BadZipFile, ET.ParseError, ValueError, OSError) as exc:
        return {"ok": False, "refused": True, "error": str(exc)}

    cap_text = max(200, min(int(max_text_chars), 500000))
    cap_preview = max(100, min(int(max_preview_chars), 10000))

    truncated = len(full_text) > cap_text
    extracted = full_text[:cap_text] if truncated else full_text
    preview = full_text[:cap_preview]
    if len(full_text) > cap_preview:
        preview = preview.rstrip() + "…"

    words = full_text.split()
    word_count = len(words)
    line_count = len(full_text.splitlines()) if full_text else 0
    reading_minutes = max(1, math.ceil(word_count / 200)) if word_count > 0 else 0

    parts = [f"{real.name} ({fmt.upper()}, {_human_size(size_bytes)})"]
    if pages is not None:
        parts.append(f"{pages} page{'s' if pages != 1 else ''}")
    parts.append(f"{word_count} word{'s' if word_count != 1 else ''}")
    if reading_minutes:
        parts.append(f"~{reading_minutes} min read")
    summary = " • ".join(parts) + "."
    if warning:
        summary = f"{summary} Note: {warning}"

    return {
        "ok": True,
        "path": str(real),
        "filename": real.name,
        "format": fmt,
        "size_bytes": size_bytes,
        "size_human": _human_size(size_bytes),
        "pages": pages,
        "word_count": word_count,
        "line_count": line_count,
        "reading_minutes": reading_minutes,
        "preview": preview,
        "extracted_text": extracted,
        "truncated": truncated,
        "warning": warning,
        "summary": summary,
    }


def _collision_safe_txt_path(source: Path, output_dir: Path | None = None) -> Path:
    parent = output_dir if output_dir is not None else source.parent
    stem = source.stem or "document"
    candidate = parent / f"{stem}-extracted.txt"
    if not candidate.exists() and os.path.realpath(str(candidate)) != os.path.realpath(str(source)):
        return candidate
    for idx in range(2, 1000):
        cand = parent / f"{stem}-extracted-{idx}.txt"
        if not cand.exists() and os.path.realpath(str(cand)) != os.path.realpath(str(source)):
            return cand
    return parent / f"{stem}-extracted-{secrets.token_hex(4)}.txt"


def _prune_export_tokens(pending: dict[str, Any]) -> dict[str, Any]:
    now = time.time()
    kept = {
        tok: meta
        for tok, meta in pending.items()
        if isinstance(meta, dict) and float(meta.get("expires_at", 0)) > now
    }
    if len(kept) > _MAX_PENDING_TOKENS:
        ordered = sorted(
            kept.items(),
            key=lambda kv: float(kv[1].get("expires_at", 0)),
            reverse=True,
        )[:_MAX_PENDING_TOKENS]
        kept = dict(ordered)
    return kept


def preview_export_text(
    source_path: str,
    output_dir: str | None = None,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Validate allowlist, compute a collision-safe .txt path, and issue a confirm_token."""
    home = _resolve_home_dir(home_dir)
    base = _resolve_base_dir(base_dir)

    ok_src, msg_src, real_src = _validate_allowlisted_path(
        source_path, home_dir=home, base_dir=base, require_existing_file=True
    )
    if not ok_src or real_src is None:
        return {"ok": False, "refused": True, "error": msg_src}

    fmt = real_src.suffix.lower().lstrip(".")
    if fmt not in SUPPORTED_FORMATS:
        return {
            "ok": False,
            "refused": True,
            "error": f"Unsupported document format '.{fmt or 'unknown'}'.",
        }

    real_out_dir: Path | None = None
    if output_dir is not None and str(output_dir).strip():
        ok_dir, msg_dir, real_out_dir = _validate_allowlisted_path(
            str(output_dir),
            home_dir=home,
            base_dir=base,
            require_existing_file=False,
            require_existing_dir=True,
        )
        if not ok_dir or real_out_dir is None:
            return {"ok": False, "refused": True, "error": msg_dir}

    target_path = _collision_safe_txt_path(real_src, output_dir=real_out_dir)

    tpath = _tokens_path(base)
    pending = _prune_export_tokens(_load_json(tpath, {}))
    token = f"docexp-{secrets.token_urlsafe(18)}"
    pending[token] = {
        "source_path": str(real_src),
        "output_path": str(target_path),
        "output_dir": str(real_out_dir) if real_out_dir is not None else None,
        "created_at": _utc_now(),
        "expires_at": time.time() + _TOKEN_TTL_SECONDS,
    }
    _atomic_write_json(tpath, pending)

    return {
        "ok": True,
        "source_path": str(real_src),
        "output_path": str(target_path),
        "format": fmt,
        "confirm_token": token,
        "overwrites_original": False,
        "summary": (
            f"Ready to export plain text from {real_src.name} to {target_path.name} "
            "(original file will not be modified)."
        ),
    }


def execute_export_text(
    confirm_token: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Consume single-use confirm_token and write extracted plain text to a collision-safe .txt file."""
    tok = str(confirm_token or "").strip()
    if not tok:
        return {
            "ok": False,
            "refused": True,
            "error": "Preview the text export first to obtain a single-use confirm_token.",
        }

    home = _resolve_home_dir(home_dir)
    base = _resolve_base_dir(base_dir)
    tpath = _tokens_path(base)
    pending = _prune_export_tokens(_load_json(tpath, {}))
    meta = pending.pop(tok, None)
    _atomic_write_json(tpath, pending)

    if not isinstance(meta, dict):
        return {
            "ok": False,
            "refused": True,
            "error": "Export confirmation token is invalid, expired, or already used.",
        }

    src_str = str(meta.get("source_path") or "")
    out_dir_str = meta.get("output_dir")

    info = inspect_document(
        src_str,
        max_preview_chars=400,
        max_text_chars=500000,
        base_dir=base,
        home_dir=home,
    )
    if not info.get("ok"):
        return info

    real_src = Path(info["path"])
    real_out_dir: Path | None = None
    if out_dir_str:
        ok_d, msg_d, real_out_dir = _validate_allowlisted_path(
            str(out_dir_str),
            home_dir=home,
            base_dir=base,
            require_existing_file=False,
            require_existing_dir=True,
        )
        if not ok_d or real_out_dir is None:
            return {"ok": False, "refused": True, "error": msg_d}

    target_path = Path(str(meta.get("output_path") or ""))
    if target_path.exists() or os.path.realpath(str(target_path)) == os.path.realpath(str(real_src)):
        target_path = _collision_safe_txt_path(real_src, output_dir=real_out_dir)

    text_out = str(info.get("extracted_text") or "")
    raw_bytes = (text_out + ("\n" if text_out and not text_out.endswith("\n") else "")).encode("utf-8")
    _atomic_write_bytes(target_path, raw_bytes, mode=0o600)

    return {
        "ok": True,
        "source_path": str(real_src),
        "output_path": str(target_path),
        "bytes_written": len(raw_bytes),
        "word_count": int(info.get("word_count") or 0),
        "summary": (
            f"Exported {info.get('word_count', 0)} words from {real_src.name} to {target_path.name}."
        ),
    }
