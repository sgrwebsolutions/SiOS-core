"""Offline Everyday PDF Combiner & Splitter (ADR 0120).

Strictly enforces the Audit 4 user-folder allowlist (Desktop, Documents,
Downloads, Pictures, Music, Videos, and SIOS_HOME), refuses symlinks, '..'
traversal, hidden/secret paths, non-regular files, non-.pdf files, and files
larger than 50 MiB. Never overwrites originals; requires single-use confirm
tokens for merges and splits; records 0o600 undo history moving newly created
PDFs to SIOS_HOME/trash/pdf-<id>/.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.security.guard import (
    ALLOWED_USER_HOME_DIRS,
    check_user_file_access,
    has_hidden_component,
    is_secret_path,
)

_SHELL_META_RE = re.compile(r"(?:[;|\x60]|&&|\|\||\$\(|\n|\r)")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

MAX_PDF_BYTES = 50 * 1024 * 1024  # 50 MiB
MAX_MERGE_FILES = 20
MAX_RANGE_PAGES = 500
MAX_MERGED_TOTAL_PAGES = 2000
SUBPROCESS_TIMEOUT_S = 20
_TOKEN_TTL_SECONDS = 1800
_MAX_PENDING_TOKENS = 64
_MAX_HISTORY_ENTRIES = 50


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


def _resolve_sios_home(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home).expanduser().resolve()
    env = os.environ.get("SIOS_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".sios").resolve()


def _resolve_home_dir(home_dir: Path | str | None = None) -> Path:
    if home_dir is not None:
        return Path(home_dir).expanduser().resolve()
    return Path.home().resolve()


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _has_symlink_component(raw_path: Path, stop_at: Path) -> bool:
    cur = raw_path
    stop_real = Path(os.path.realpath(str(stop_at)))
    seen: set[str] = set()
    while True:
        key = str(cur)
        if key in seen:
            break
        seen.add(key)
        try:
            if cur.is_symlink():
                return True
        except OSError:
            return True
        try:
            if Path(os.path.realpath(str(cur))) == stop_real:
                break
        except OSError:
            pass
        if cur.parent == cur:
            break
        cur = cur.parent
    return False


def _trash_root(sios_home: Path) -> Path:
    return sios_home / "trash"


def _history_path(sios_home: Path) -> Path:
    return sios_home / "pdf_history.json"


def _tokens_path(sios_home: Path) -> Path:
    return sios_home / "pdf_tokens.json"


def _write_json_0600(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    raw = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
        os.chmod(str(tmp), 0o600)
        os.replace(str(tmp), str(path))
        os.chmod(str(path), 0o600)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return dict(default)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else dict(default)
    except Exception:
        return dict(default)


def _allowed_roots(sios_home: Path, home_dir: Path) -> list[Path]:
    roots = [sios_home]
    for folder in ALLOWED_USER_HOME_DIRS:
        roots.append((home_dir / folder).resolve())
    return roots


def _validate_allowlisted_path(
    raw_input: str | Path,
    *,
    sios_home: Path,
    home_dir: Path,
    expect_dir: bool = False,
) -> tuple[Path | None, str | None]:
    raw_str = str(raw_input or "").strip()
    if not raw_str:
        return None, "Please provide a file or folder path."
    if "\x00" in raw_str or _SHELL_META_RE.search(raw_str):
        return None, "Path contains unsupported characters."

    expanded = Path(raw_str).expanduser()
    if ".." in expanded.parts:
        return None, "Path traversal ('..') is not allowed."
    if not expanded.is_absolute():
        expanded = (home_dir / expanded)

    resolved = Path(os.path.realpath(str(expanded)))
    roots = _allowed_roots(sios_home, home_dir)
    matched_root: Path | None = None
    for root in roots:
        if _is_within(resolved, root):
            matched_root = root
            break

    if matched_root is None:
        return None, (
            "Path is outside safe user folders (Desktop, Documents, Downloads, "
            "Pictures, Music, Videos, or SIOS_HOME)."
        )

    if _has_symlink_component(expanded, matched_root):
        return None, "Symlinks are not allowed for PDF operations."

    rel_parts = resolved.relative_to(matched_root).parts
    if matched_root != sios_home:
        allowed_guard, needs_confirm, reason = check_user_file_access(
            resolved, operation="read", home_dir=home_dir
        )
        if not allowed_guard or needs_confirm:
            return None, f"Blocked by privacy guard: {reason}"
        if has_hidden_component(resolved, relative_to=home_dir):
            return None, "Hidden files or folders are not allowed."
    else:
        if any(p.startswith(".") for p in rel_parts):
            return None, "Hidden files or folders inside SIOS_HOME are not allowed."

    secret_hit, secret_reason = is_secret_path(resolved)
    if secret_hit:
        return None, f"Sensitive or secret files are blocked: {secret_reason}"

    if expect_dir:
        if not resolved.exists() or not resolved.is_dir():
            return None, "Output folder does not exist."
        return resolved, None

    if not resolved.exists():
        return None, f"File not found: {resolved.name}"
    try:
        st = os.lstat(str(resolved))
    except OSError:
        return None, "Could not read file metadata."
    if not stat.S_ISREG(st.st_mode):
        return None, "Only regular PDF files are supported."
    if resolved.suffix.lower() != ".pdf":
        return None, "Only .pdf files are supported."
    if st.st_size <= 0:
        return None, "PDF file is empty."
    if st.st_size > MAX_PDF_BYTES:
        return None, f"PDF exceeds the {_human_size(MAX_PDF_BYTES)} safety limit."

    return resolved, None


def _sanitize_output_name(name: str | None, default_stem: str) -> str:
    raw = str(name or "").strip()
    if raw:
        raw = Path(raw).name
        if raw.lower().endswith(".pdf"):
            raw = raw[:-4]
        cleaned = _SAFE_NAME_RE.sub("-", raw).strip(".-_")
    else:
        cleaned = ""
    stem = cleaned or _SAFE_NAME_RE.sub("-", default_stem).strip(".-_") or "document"
    return f"{stem[:80]}.pdf"


def _collision_safe_path(directory: Path, filename: str) -> Path:
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix or ".pdf"
    for idx in range(2, 1000):
        alt = directory / f"{stem}-{idx}{suffix}"
        if not alt.exists():
            return alt
    return directory / f"{stem}-{secrets.token_hex(4)}{suffix}"


def _require_poppler_tool(tool_name: str) -> tuple[str | None, str | None]:
    exe = shutil.which(tool_name)
    if not exe:
        return None, (
            f"Offline PDF tool '{tool_name}' (poppler-utils) is not installed on this system."
        )
    return exe, None


def _run_poppler(args: list[str]) -> tuple[subprocess.CompletedProcess[str] | None, str | None]:
    try:
        proc = subprocess.run(
            args,
            shell=False,
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return None, "PDF operation timed out after 20 seconds."
    except OSError as exc:
        return None, f"Could not run PDF helper: {exc}"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        first_line = err.splitlines()[0] if err else "PDF tool returned an error."
        return None, f"PDF operation failed: {first_line}"
    return proc, None


def parse_page_range(spec: str, max_pages: int) -> list[int]:
    """Parse a plain page-range spec like '1-3' or '1,3,5-6' into sorted unique 1-based pages."""
    if not isinstance(max_pages, int) or max_pages < 1:
        raise ValueError("PDF has no readable pages.")
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("Please enter a page range such as '1-3' or '1,3,5-6'.")

    pages: set[int] = set()
    for token in raw.split(","):
        part = token.strip()
        if not part:
            raise ValueError(f"Invalid empty entry in page range '{raw}'.")
        if "-" in part:
            pieces = part.split("-")
            if len(pieces) != 2 or not pieces[0].strip().isdigit() or not pieces[1].strip().isdigit():
                raise ValueError(f"Invalid page range segment '{part}'. Use numbers like '1-3'.")
            start = int(pieces[0].strip())
            end = int(pieces[1].strip())
            if start < 1 or end < start or end > max_pages:
                raise ValueError(
                    f"Page range '{part}' is out of bounds (this PDF has {max_pages} page(s))."
                )
            if (end - start + 1) > MAX_RANGE_PAGES:
                raise ValueError(f"Page range exceeds the {MAX_RANGE_PAGES}-page safety cap.")
            for p in range(start, end + 1):
                pages.add(p)
        else:
            if not part.isdigit():
                raise ValueError(f"Invalid page number '{part}'.")
            p = int(part)
            if p < 1 or p > max_pages:
                raise ValueError(
                    f"Page {p} is out of bounds (this PDF has {max_pages} page(s))."
                )
            pages.add(p)

        if len(pages) > MAX_RANGE_PAGES:
            raise ValueError(f"Selected pages exceed the {MAX_RANGE_PAGES}-page safety cap.")

    if not pages:
        raise ValueError("No pages selected.")
    return sorted(pages)


def _inspect_validated_pdf(path: Path) -> dict[str, Any]:
    exe, err = _require_poppler_tool("pdfinfo")
    if err or not exe:
        return {"ok": False, "error": err or "pdfinfo unavailable."}

    proc, run_err = _run_poppler([exe, str(path)])
    if run_err or proc is None:
        return {"ok": False, "error": run_err or "Could not inspect PDF."}

    page_count = 0
    title = ""
    author = ""
    for line in proc.stdout.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        key = k.strip().lower()
        val = v.strip()
        if key == "pages" and val.isdigit():
            page_count = int(val)
        elif key == "title":
            title = val
        elif key == "author":
            author = val

    if page_count <= 0:
        return {"ok": False, "error": "Could not determine page count for this PDF."}

    size_bytes = path.stat().st_size
    human_size = _human_size(size_bytes)
    extra = f" — '{title}'" if title else ""
    summary = f"{path.name}: {page_count} page(s), {human_size}{extra}."
    return {
        "ok": True,
        "path": str(path),
        "filename": path.name,
        "size_bytes": size_bytes,
        "human_size": human_size,
        "page_count": page_count,
        "title": title,
        "author": author,
        "summary": summary,
    }


def inspect_pdf(
    pdf_path: str | Path,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Inspect an allowlisted PDF file offline via pdfinfo."""
    s_home = _resolve_sios_home(sios_home)
    u_home = _resolve_home_dir(home_dir)
    resolved, err = _validate_allowlisted_path(pdf_path, sios_home=s_home, home_dir=u_home)
    if err or resolved is None:
        return {"ok": False, "error": err or "Invalid PDF path."}
    return _inspect_validated_pdf(resolved)


def _store_token(sios_home: Path, record: dict[str, Any]) -> str:
    tpath = _tokens_path(sios_home)
    store = _read_json(tpath, {"tokens": {}})
    tokens = store.get("tokens")
    if not isinstance(tokens, dict):
        tokens = {}
    now = time.time()
    tokens = {
        k: v
        for k, v in tokens.items()
        if isinstance(v, dict) and float(v.get("expires_at", 0)) > now
    }
    if len(tokens) >= _MAX_PENDING_TOKENS:
        oldest = sorted(tokens.items(), key=lambda kv: float(kv[1].get("created_at", 0)))
        for k, _ in oldest[: len(tokens) - _MAX_PENDING_TOKENS + 1]:
            tokens.pop(k, None)

    tok = f"pdf-{secrets.token_hex(12)}"
    entry = dict(record)
    entry["created_at"] = now
    entry["expires_at"] = now + _TOKEN_TTL_SECONDS
    tokens[tok] = entry
    _write_json_0600(tpath, {"tokens": tokens})
    return tok


def _consume_token(sios_home: Path, confirm_token: str, expected_op: str) -> tuple[dict[str, Any] | None, str | None]:
    tok = str(confirm_token or "").strip()
    if not tok:
        return None, "Missing confirm_token. Run a preview first."
    tpath = _tokens_path(sios_home)
    store = _read_json(tpath, {"tokens": {}})
    tokens = store.get("tokens")
    if not isinstance(tokens, dict) or tok not in tokens:
        return None, "Invalid or already-used confirmation token. Please preview again."

    record = tokens.pop(tok)
    _write_json_0600(tpath, {"tokens": tokens})

    if not isinstance(record, dict) or float(record.get("expires_at", 0)) < time.time():
        return None, "Confirmation token expired. Please preview again."
    if record.get("op") != expected_op:
        return None, "Confirmation token does not match this PDF action."
    return record, None


def _record_history(sios_home: Path, entry: dict[str, Any]) -> str:
    hpath = _history_path(sios_home)
    store = _read_json(hpath, {"entries": []})
    entries = store.get("entries")
    if not isinstance(entries, list):
        entries = []
    undo_id = f"pdf-{secrets.token_hex(6)}"
    rec = dict(entry)
    rec["undo_id"] = undo_id
    rec["created_at"] = _utc_now()
    rec["undone"] = False
    entries.append(rec)
    if len(entries) > _MAX_HISTORY_ENTRIES:
        entries = entries[-_MAX_HISTORY_ENTRIES:]
    _write_json_0600(hpath, {"entries": entries})
    return undo_id


def preview_merge_pdfs(
    source_paths: list[str | Path],
    output_name: str | None = None,
    output_dir: str | Path | None = None,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Validate 2..20 allowlisted PDFs and issue a single-use confirm token for merging."""
    if not isinstance(source_paths, list) or len(source_paths) < 2:
        return {"ok": False, "error": "Select at least 2 PDF files to merge."}
    if len(source_paths) > MAX_MERGE_FILES:
        return {"ok": False, "error": f"You can merge at most {MAX_MERGE_FILES} PDFs at once."}

    _, unite_err = _require_poppler_tool("pdfunite")
    if unite_err:
        return {"ok": False, "error": unite_err}

    s_home = _resolve_sios_home(sios_home)
    u_home = _resolve_home_dir(home_dir)

    validated: list[dict[str, Any]] = []
    total_pages = 0
    for sp in source_paths:
        resolved, err = _validate_allowlisted_path(sp, sios_home=s_home, home_dir=u_home)
        if err or resolved is None:
            return {"ok": False, "error": err or "Invalid source PDF path."}
        info = _inspect_validated_pdf(resolved)
        if not info.get("ok"):
            return {"ok": False, "error": f"{resolved.name}: {info.get('error', 'Unreadable PDF.')}"}
        total_pages += int(info["page_count"])
        validated.append(info)

    if total_pages > MAX_MERGED_TOTAL_PAGES:
        return {"ok": False, "error": f"Combined PDF exceeds {MAX_MERGED_TOTAL_PAGES}-page safety cap."}

    first_path = Path(validated[0]["path"])
    if output_dir is not None and str(output_dir).strip():
        dest_dir, dir_err = _validate_allowlisted_path(
            output_dir, sios_home=s_home, home_dir=u_home, expect_dir=True
        )
        if dir_err or dest_dir is None:
            return {"ok": False, "error": dir_err or "Invalid output folder."}
    else:
        dest_dir = first_path.parent

    safe_name = _sanitize_output_name(output_name, f"{first_path.stem}-merged")
    dest_path = _collision_safe_path(dest_dir, safe_name)

    token = _store_token(
        s_home,
        {
            "op": "merge",
            "sources": [v["path"] for v in validated],
            "dest_dir": str(dest_dir),
            "output_name": safe_name,
            "home_dir": str(u_home),
        },
    )
    return {
        "ok": True,
        "op": "merge",
        "confirm_token": token,
        "source_count": len(validated),
        "sources": validated,
        "total_pages": total_pages,
        "output_path": str(dest_path),
        "output_name": dest_path.name,
        "summary": (
            f"Ready to merge {len(validated)} PDF(s) ({total_pages} pages total) "
            f"into new file '{dest_path.name}'. Originals will not be touched."
        ),
    }


def execute_merge_pdfs(
    confirm_token: str,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Execute a previewed PDF merge using a single-use confirm token."""
    s_home = _resolve_sios_home(sios_home)
    record, err = _consume_token(s_home, confirm_token, "merge")
    if err or record is None:
        return {"ok": False, "error": err or "Invalid token."}

    exe, tool_err = _require_poppler_tool("pdfunite")
    if tool_err or not exe:
        return {"ok": False, "error": tool_err or "pdfunite unavailable."}

    u_home = _resolve_home_dir(record.get("home_dir"))
    sources: list[Path] = []
    for sp in record.get("sources", []):
        resolved, v_err = _validate_allowlisted_path(sp, sios_home=s_home, home_dir=u_home)
        if v_err or resolved is None:
            return {"ok": False, "error": v_err or "Source PDF no longer valid."}
        sources.append(resolved)

    dest_dir, d_err = _validate_allowlisted_path(
        record.get("dest_dir", ""), sios_home=s_home, home_dir=u_home, expect_dir=True
    )
    if d_err or dest_dir is None:
        return {"ok": False, "error": d_err or "Output folder no longer valid."}

    dest_path = _collision_safe_path(dest_dir, str(record.get("output_name") or "merged.pdf"))
    _, run_err = _run_poppler([exe, *[str(s) for s in sources], str(dest_path)])
    if run_err:
        try:
            dest_path.unlink(missing_ok=True)
        except OSError:
            pass
        return {"ok": False, "error": run_err}

    info = _inspect_validated_pdf(dest_path)
    size_bytes = dest_path.stat().st_size if dest_path.exists() else 0
    page_count = int(info.get("page_count") or 0) if info.get("ok") else 0
    undo_id = _record_history(
        s_home,
        {
            "op": "merge",
            "output_path": str(dest_path),
            "output_name": dest_path.name,
            "sources": [str(s) for s in sources],
            "page_count": page_count,
        },
    )
    return {
        "ok": True,
        "op": "merge",
        "undo_id": undo_id,
        "output_path": str(dest_path),
        "output_name": dest_path.name,
        "size_bytes": size_bytes,
        "human_size": _human_size(size_bytes),
        "page_count": page_count,
        "summary": (
            f"Merged {len(sources)} PDF(s) into '{dest_path.name}' "
            f"({page_count} pages, {_human_size(size_bytes)}). Undo ID: {undo_id}."
        ),
    }


def preview_split_pdf(
    source_path: str | Path,
    page_range: str,
    output_name: str | None = None,
    output_dir: str | Path | None = None,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Validate source PDF and page range, issuing a single-use confirm token for splitting."""
    _, sep_err = _require_poppler_tool("pdfseparate")
    if sep_err:
        return {"ok": False, "error": sep_err}
    _, unite_err = _require_poppler_tool("pdfunite")
    if unite_err:
        return {"ok": False, "error": unite_err}

    s_home = _resolve_sios_home(sios_home)
    u_home = _resolve_home_dir(home_dir)
    resolved, err = _validate_allowlisted_path(source_path, sios_home=s_home, home_dir=u_home)
    if err or resolved is None:
        return {"ok": False, "error": err or "Invalid source PDF path."}

    info = _inspect_validated_pdf(resolved)
    if not info.get("ok"):
        return {"ok": False, "error": str(info.get("error") or "Could not inspect PDF.")}

    try:
        pages = parse_page_range(page_range, int(info["page_count"]))
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    if output_dir is not None and str(output_dir).strip():
        dest_dir, dir_err = _validate_allowlisted_path(
            output_dir, sios_home=s_home, home_dir=u_home, expect_dir=True
        )
        if dir_err or dest_dir is None:
            return {"ok": False, "error": dir_err or "Invalid output folder."}
    else:
        dest_dir = resolved.parent

    safe_name = _sanitize_output_name(output_name, f"{resolved.stem}-pages")
    dest_path = _collision_safe_path(dest_dir, safe_name)

    token = _store_token(
        s_home,
        {
            "op": "split",
            "source": str(resolved),
            "pages": pages,
            "page_range": str(page_range).strip(),
            "dest_dir": str(dest_dir),
            "output_name": safe_name,
            "home_dir": str(u_home),
        },
    )
    return {
        "ok": True,
        "op": "split",
        "confirm_token": token,
        "source": info,
        "pages": pages,
        "selected_count": len(pages),
        "output_path": str(dest_path),
        "output_name": dest_path.name,
        "summary": (
            f"Ready to extract {len(pages)} page(s) ({pages}) from '{resolved.name}' "
            f"into new file '{dest_path.name}'. Original will not be touched."
        ),
    }


def execute_split_pdf(
    confirm_token: str,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Execute a previewed PDF split using a single-use confirm token."""
    s_home = _resolve_sios_home(sios_home)
    record, err = _consume_token(s_home, confirm_token, "split")
    if err or record is None:
        return {"ok": False, "error": err or "Invalid token."}

    sep_exe, sep_err = _require_poppler_tool("pdfseparate")
    if sep_err or not sep_exe:
        return {"ok": False, "error": sep_err or "pdfseparate unavailable."}
    unite_exe, unite_err = _require_poppler_tool("pdfunite")
    if unite_err or not unite_exe:
        return {"ok": False, "error": unite_err or "pdfunite unavailable."}

    u_home = _resolve_home_dir(record.get("home_dir"))
    resolved, v_err = _validate_allowlisted_path(
        record.get("source", ""), sios_home=s_home, home_dir=u_home
    )
    if v_err or resolved is None:
        return {"ok": False, "error": v_err or "Source PDF no longer valid."}

    dest_dir, d_err = _validate_allowlisted_path(
        record.get("dest_dir", ""), sios_home=s_home, home_dir=u_home, expect_dir=True
    )
    if d_err or dest_dir is None:
        return {"ok": False, "error": d_err or "Output folder no longer valid."}

    pages = [int(p) for p in (record.get("pages") or [])]
    if not pages:
        return {"ok": False, "error": "No pages specified in token."}

    dest_path = _collision_safe_path(dest_dir, str(record.get("output_name") or "split.pdf"))

    with tempfile.TemporaryDirectory(prefix="sios-pdf-") as tmpdir:
        tmp = Path(tmpdir)
        pattern = str(tmp / "page-%d.pdf")
        min_p, max_p = min(pages), max(pages)
        _, s_err = _run_poppler([sep_exe, "-f", str(min_p), "-l", str(max_p), str(resolved), pattern])
        if s_err:
            return {"ok": False, "error": s_err}

        selected_files: list[Path] = []
        for p in pages:
            pf = tmp / f"page-{p}.pdf"
            if not pf.is_file():
                return {"ok": False, "error": f"Could not extract page {p}."}
            selected_files.append(pf)

        if len(selected_files) == 1:
            shutil.copyfile(str(selected_files[0]), str(dest_path))
        else:
            _, u_err = _run_poppler([unite_exe, *[str(f) for f in selected_files], str(dest_path)])
            if u_err:
                try:
                    dest_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return {"ok": False, "error": u_err}

    info = _inspect_validated_pdf(dest_path)
    size_bytes = dest_path.stat().st_size if dest_path.exists() else 0
    page_count = int(info.get("page_count") or len(pages)) if info.get("ok") else len(pages)
    undo_id = _record_history(
        s_home,
        {
            "op": "split",
            "output_path": str(dest_path),
            "output_name": dest_path.name,
            "source": str(resolved),
            "pages": pages,
            "page_count": page_count,
        },
    )
    return {
        "ok": True,
        "op": "split",
        "undo_id": undo_id,
        "output_path": str(dest_path),
        "output_name": dest_path.name,
        "size_bytes": size_bytes,
        "human_size": _human_size(size_bytes),
        "page_count": page_count,
        "pages": pages,
        "summary": (
            f"Extracted {page_count} page(s) into '{dest_path.name}' "
            f"({_human_size(size_bytes)}). Undo ID: {undo_id}."
        ),
    }


def undo_pdf_action(
    undo_id: str | None = None,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Reversibly move a newly created PDF into SIOS_HOME/trash/pdf-<id>/ (never touches originals)."""
    s_home = _resolve_sios_home(sios_home)
    hpath = _history_path(s_home)
    store = _read_json(hpath, {"entries": []})
    entries = store.get("entries")
    if not isinstance(entries, list) or not entries:
        return {"ok": False, "error": "No PDF actions to undo yet."}

    target_entry: dict[str, Any] | None = None
    if undo_id:
        for entry in reversed(entries):
            if isinstance(entry, dict) and entry.get("undo_id") == undo_id and not entry.get("undone"):
                target_entry = entry
                break
    else:
        for entry in reversed(entries):
            if isinstance(entry, dict) and not entry.get("undone"):
                target_entry = entry
                break

    if target_entry is None:
        return {"ok": False, "error": "No undoable PDF action found."}

    out_path = Path(str(target_entry.get("output_path") or ""))
    if not out_path.exists() or out_path.is_symlink():
        return {"ok": False, "error": f"Created PDF '{out_path.name}' is no longer at its original location."}

    uid = str(target_entry["undo_id"])
    trash_dir = _trash_root(s_home) / uid
    trash_dir.mkdir(parents=True, exist_ok=True)
    trash_dest = _collision_safe_path(trash_dir, out_path.name)
    shutil.move(str(out_path), str(trash_dest))

    target_entry["undone"] = True
    target_entry["undone_at"] = _utc_now()
    target_entry["trash_path"] = str(trash_dest)
    _write_json_0600(hpath, {"entries": entries})

    return {
        "ok": True,
        "undo_id": uid,
        "moved_from": str(out_path),
        "trash_path": str(trash_dest),
        "summary": f"Moved '{out_path.name}' to SiOS trash ({trash_dest.parent.name}). Originals remain untouched.",
    }
