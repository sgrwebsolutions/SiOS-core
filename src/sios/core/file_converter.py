"""Instant Everyday File Converter (ADR 0115).

Offline, pure-Python everyday file converter that runs on any PC without
touching terminals or overwriting original files.

Security invariants:
- Strictly enforces the Audit 4 user-folder allowlist:
  ~/Desktop, ~/Documents, ~/Downloads, ~/Pictures, ~/Music, ~/Videos, and SIOS_HOME.
- Refuses symlinks (file or ancestor), path traversal, hidden/sensitive paths
  (.ssh, .gnupg, .aws, .env, etc.), non-regular files, and files > 50 MiB.
- NEVER overwrites originals: computes a collision-safe output path.
- Two-step safe mutation workflow:
  preview_conversion() issues a single-use confirm_token;
  execute_conversion(confirm_token) consumes it and records an undo_id in
  SIOS_HOME/convert_history.json (0o600);
  undo_conversion(undo_id) removes ONLY the recorded generated output file.
"""

from __future__ import annotations

import csv
import html
import io
import json
import os
import re
import secrets
import stat
import time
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
_TOKEN_TTL_SECONDS = 1800
_MAX_PENDING_TOKENS = 64
_MAX_HISTORY_ITEMS = 100

_IMAGE_FORMATS: tuple[str, ...] = ("png", "jpg", "jpeg", "webp", "bmp")

_TEXT_DATA_CONVERSIONS: list[dict[str, str]] = [
    {
        "source": "md",
        "target": "txt",
        "category": "text",
        "description": "Markdown to clean plain text",
    },
    {
        "source": "md",
        "target": "html",
        "category": "text",
        "description": "Markdown to standalone safe HTML document (offline, escaped)",
    },
    {
        "source": "txt",
        "target": "md",
        "category": "text",
        "description": "Plain text to clean Markdown",
    },
    {
        "source": "html",
        "target": "txt",
        "category": "text",
        "description": "HTML web page to clean plain text (strips tags & scripts)",
    },
    {
        "source": "csv",
        "target": "json",
        "category": "data",
        "description": "CSV spreadsheet table to structured JSON list",
    },
    {
        "source": "json",
        "target": "csv",
        "category": "data",
        "description": "Flat JSON list of objects to CSV spreadsheet",
    },
    {
        "source": "json",
        "target": "txt",
        "category": "data",
        "description": "JSON data to readable plain-English text table",
    },
]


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


def _pillow_available() -> bool:
    try:
        import PIL.Image  # noqa: F401

        return True
    except Exception:
        return False


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{secrets.token_hex(4)}.tmp")
    raw = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(path))
    os.chmod(str(path), 0o600)


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o644) -> None:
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
        return False, "Please provide a file path inside your standard user folders.", None
    if _SHELL_META_RE.search(clean):
        return False, "Refused: file paths cannot contain shell operators.", None

    home_real = Path(os.path.realpath(str(home_dir)))
    base_real = Path(os.path.realpath(str(base_dir)))

    if clean.startswith("~"):
        tail = clean[1:].lstrip("/")
        p_raw = home_real / tail if tail else home_real
    else:
        p_raw = Path(clean)
        if not p_raw.is_absolute():
            p_raw = home_real / p_raw

    blocked, why = is_secret_path(p_raw)
    if blocked:
        return False, f"Refused: {why}.", None

    # Check symlinks before resolution
    if p_raw.is_symlink() or _has_symlink_component(p_raw, home_real) or _has_symlink_component(p_raw, base_real):
        return False, "Refused: Everyday File Converter does not touch symlinks.", None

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
            return False, "Refused: hidden files and hidden folders cannot be converted.", None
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
                "Refused: File Converter only works inside Desktop, Documents, Downloads, Pictures, Music, Videos, or SIOS_HOME.",
                None,
            )
        if not rel_home.parts or rel_home.parts[0] not in ALLOWED_USER_HOME_DIRS:
            return (
                False,
                "Refused: File Converter only works inside Desktop, Documents, Downloads, Pictures, Music, Videos, or SIOS_HOME.",
                None,
            )
        if has_hidden_component(rel_home):
            return False, "Refused: hidden files and hidden folders cannot be converted.", None

    if require_existing_dir:
        if not real.exists() or not real.is_dir() or real.is_symlink():
            return False, "Refused: output folder must be an existing allowlisted folder.", None
        return True, "ok", real

    if require_existing_file:
        if not real.exists():
            return False, "File not found inside your allowed user folders.", None
        try:
            st = os.lstat(str(real))
        except OSError:
            return False, "Refused: could not inspect that file safely.", None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return False, "Refused: File Converter only operates on regular files.", None
        if st.st_size > _MAX_FILE_BYTES:
            return (
                False,
                f"Refused: file is too large ({_human_size(st.st_size)}). Maximum size is 50 MB.",
                None,
            )

    return True, "ok", real


def _normalize_format(fmt: str | None) -> str:
    clean = str(fmt or "").strip().lower().lstrip(".")
    if clean == "markdown":
        return "md"
    if clean == "htm":
        return "html"
    return clean


def _collision_safe_output_path(source: Path, target_fmt: str, output_dir: Path | None = None) -> Path:
    parent = output_dir if output_dir is not None else source.parent
    stem = source.stem or "converted"
    candidate = parent / f"{stem}.{target_fmt}"
    if not candidate.exists() and os.path.realpath(str(candidate)) != os.path.realpath(str(source)):
        return candidate
    candidate = parent / f"{stem}-converted.{target_fmt}"
    if not candidate.exists():
        return candidate
    for idx in range(2, 1000):
        cand = parent / f"{stem}-converted-{idx}.{target_fmt}"
        if not cand.exists():
            return cand
    return parent / f"{stem}-converted-{secrets.token_hex(4)}.{target_fmt}"


def _tokens_path(base_dir: Path) -> Path:
    return base_dir / "convert_tokens.json"


def _history_path(base_dir: Path) -> Path:
    return base_dir / "convert_history.json"


def _issue_token(base_dir: Path, payload: dict[str, Any]) -> str:
    now = time.time()
    store = _load_json(_tokens_path(base_dir), {})
    if not isinstance(store, dict):
        store = {}
    pruned = {
        k: v
        for k, v in store.items()
        if isinstance(v, dict) and float(v.get("expires_at", 0)) > now
    }
    if len(pruned) >= _MAX_PENDING_TOKENS:
        oldest = sorted(pruned.items(), key=lambda kv: float(kv[1].get("expires_at", 0)))
        for k, _ in oldest[: len(pruned) - _MAX_PENDING_TOKENS + 1]:
            pruned.pop(k, None)
    token = f"conv_{secrets.token_urlsafe(18)}"
    entry = dict(payload)
    entry["issued_at"] = _utc_now()
    entry["expires_at"] = now + _TOKEN_TTL_SECONDS
    pruned[token] = entry
    _atomic_write_json(_tokens_path(base_dir), pruned)
    return token


def _consume_token(base_dir: Path, token: str) -> tuple[bool, str, dict[str, Any] | None]:
    clean = str(token or "").strip()
    if not clean:
        return False, "Missing confirm_token. Preview the conversion first.", None
    now = time.time()
    store = _load_json(_tokens_path(base_dir), {})
    if not isinstance(store, dict) or clean not in store:
        return False, "Invalid or already-used confirm_token. Please preview again.", None
    entry = store.pop(clean)
    _atomic_write_json(_tokens_path(base_dir), store)
    if not isinstance(entry, dict) or float(entry.get("expires_at", 0)) <= now:
        return False, "That preview token expired. Please preview the conversion again.", None
    return True, "ok", entry


class _SafeHTMLTextExtractor(HTMLParser):
    """Stdlib HTML-to-text extractor that ignores script/style/noscript blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in ("script", "style", "noscript"):
            self._skip_depth += 1
        elif low in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "hr"):
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in ("script", "style", "noscript") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif low in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self) -> str:
        raw = "".join(self._chunks)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        out: list[str] = []
        blank = False
        for ln in lines:
            if not ln:
                if not blank and out:
                    out.append("")
                blank = True
            else:
                out.append(ln)
                blank = False
        return "\n".join(out).strip() + "\n"


def _md_to_txt(md_text: str) -> str:
    out_lines: list[str] = []
    in_code = False
    for raw in md_text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            out_lines.append(raw)
            continue
        line = re.sub(r"^#{1,6}\s+", "", raw)
        line = re.sub(r"^>\s?", "", line)
        line = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", line)
        line = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", line)
        line = re.sub(r"(\*\*|__)(.*?)\1", r"\2", line)
        line = re.sub(r"(\*|_)(.*?)\1", r"\2", line)
        line = re.sub(r"`([^`]+)`", r"\1", line)
        out_lines.append(line.rstrip())
    return "\n".join(out_lines).strip() + "\n"


def _md_inline_html(text: str) -> str:
    escaped = html.escape(text, quote=True)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", escaped)
    return escaped


def _md_to_html(md_text: str, *, title: str) -> str:
    body_parts: list[str] = []
    in_list = False
    in_code = False
    code_buf: list[str] = []

    def close_list() -> None:
        nonlocal in_list
        if in_list:
            body_parts.append("</ul>")
            in_list = False

    for raw in md_text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("```"):
            close_list()
            if in_code:
                body_parts.append("<pre><code>" + html.escape("\n".join(code_buf), quote=True) + "</code></pre>")
                code_buf = []
                in_code = False
            else:
                in_code = True
            continue
        if in_code:
            code_buf.append(raw)
            continue
        if not stripped:
            close_list()
            continue
        h_match = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if h_match:
            close_list()
            level = len(h_match.group(1))
            body_parts.append(f"<h{level}>{_md_inline_html(h_match.group(2))}</h{level}>")
            continue
        if stripped.startswith(("- ", "* ")):
            if not in_list:
                body_parts.append("<ul>")
                in_list = True
            body_parts.append(f"<li>{_md_inline_html(stripped[2:].strip())}</li>")
            continue
        close_list()
        body_parts.append(f"<p>{_md_inline_html(stripped)}</p>")

    if in_code and code_buf:
        body_parts.append("<pre><code>" + html.escape("\n".join(code_buf), quote=True) + "</code></pre>")
    close_list()

    safe_title = html.escape(title, quote=True)
    body_html = "\n  ".join(body_parts)
    return (
        "<!DOCTYPE html>\n"
        "<html lang=\"en\">\n"
        "<head>\n"
        "  <meta charset=\"utf-8\">\n"
        "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        f"  <title>{safe_title}</title>\n"
        "  <style>\n"
        "    body { font-family: system-ui, -apple-system, sans-serif; max-width: 780px; margin: 2rem auto; padding: 0 1rem; line-height: 1.6; color: #1b1f24; background: #ffffff; }\n"
        "    code { background: #f3f4f6; padding: 0.1rem 0.3rem; border-radius: 4px; }\n"
        "    pre { background: #f3f4f6; padding: 0.9rem; border-radius: 8px; overflow-x: auto; }\n"
        "  </style>\n"
        "</head>\n"
        "<body>\n"
        f"  {body_html}\n"
        "</body>\n"
        "</html>\n"
    )


def _txt_to_md(txt: str, *, title: str) -> str:
    body = txt.strip()
    if not body:
        return f"# {title}\n"
    return f"# {title}\n\n{body}\n"


def _csv_to_json_bytes(csv_text: str) -> bytes:
    reader = csv.DictReader(io.StringIO(csv_text))
    if not reader.fieldnames:
        raise ValueError("CSV file has no header row.")
    rows = [dict(row) for row in reader]
    return (json.dumps(rows, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _json_to_csv_bytes(json_text: str) -> bytes:
    data = json.loads(json_text)
    if isinstance(data, dict):
        rows = [data]
    elif isinstance(data, list) and all(isinstance(item, dict) for item in data):
        rows = data
    else:
        raise ValueError("JSON to CSV requires a flat list of objects (or a single JSON object).")
    if not rows:
        raise ValueError("JSON list is empty — nothing to export to CSV.")
    fieldnames: list[str] = []
    for row in rows:
        for key in row:
            sk = str(key)
            if sk not in fieldnames:
                fieldnames.append(sk)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for row in rows:
        flat: dict[str, str] = {}
        for k in fieldnames:
            v = row.get(k, "")
            if isinstance(v, (dict, list)):
                flat[k] = json.dumps(v, ensure_ascii=False)
            elif v is None:
                flat[k] = ""
            else:
                flat[k] = str(v)
        writer.writerow(flat)
    return buf.getvalue().encode("utf-8")


def _json_to_txt_bytes(json_text: str) -> bytes:
    data = json.loads(json_text)
    lines: list[str] = []
    if isinstance(data, list) and data and all(isinstance(item, dict) for item in data):
        keys: list[str] = []
        for row in data:
            for k in row:
                sk = str(k)
                if sk not in keys:
                    keys.append(sk)
        widths = {k: len(k) for k in keys}
        str_rows: list[dict[str, str]] = []
        for row in data:
            sr = {k: str(row.get(k, "")) for k in keys}
            for k, v in sr.items():
                widths[k] = min(40, max(widths[k], len(v)))
            str_rows.append(sr)
        header = " | ".join(k.ljust(widths[k]) for k in keys)
        sep = "-+-".join("-" * widths[k] for k in keys)
        lines.append(header)
        lines.append(sep)
        for sr in str_rows:
            lines.append(" | ".join(sr[k][:40].ljust(widths[k]) for k in keys))
    elif isinstance(data, dict):
        for k, v in data.items():
            val_str = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
            lines.append(f"{k}: {val_str}")
    elif isinstance(data, list):
        for idx, item in enumerate(data, start=1):
            val_str = json.dumps(item, ensure_ascii=False) if isinstance(item, (dict, list)) else str(item)
            lines.append(f"{idx}. {val_str}")
    else:
        lines.append(str(data))
    return ("\n".join(lines) + "\n").encode("utf-8")


def _convert_image_bytes(source: Path, target_fmt: str) -> bytes:
    try:
        from PIL import Image
    except Exception as exc:
        raise RuntimeError(
            "Image conversion requires Pillow (PIL), which is not installed on this PC. "
            "Text, HTML, CSV, and JSON conversions work without it."
        ) from exc

    pil_fmt = "JPEG" if target_fmt in ("jpg", "jpeg") else target_fmt.upper()
    buf = io.BytesIO()
    with Image.open(source) as img:
        if pil_fmt in ("JPEG", "BMP") and img.mode in ("RGBA", "LA", "P"):
            bg = Image.new("RGB", img.size, (255, 255, 255))
            conv = img.convert("RGBA")
            bg.paste(conv, mask=conv.split()[-1])
            bg.save(buf, format=pil_fmt)
        elif pil_fmt == "JPEG" and img.mode != "RGB":
            img.convert("RGB").save(buf, format=pil_fmt)
        else:
            img.save(buf, format=pil_fmt)
    return buf.getvalue()


def _is_pair_supported(src_fmt: str, dst_fmt: str) -> tuple[bool, str]:
    if not src_fmt or not dst_fmt:
        return False, "Both source and target formats are required."
    if src_fmt == dst_fmt:
        return False, f"File is already in .{dst_fmt} format."
    for item in _TEXT_DATA_CONVERSIONS:
        if item["source"] == src_fmt and item["target"] == dst_fmt:
            return True, "ok"
    if src_fmt in _IMAGE_FORMATS and dst_fmt in _IMAGE_FORMATS:
        if not _pillow_available():
            return (
                False,
                "Image conversion needs Pillow (PIL), which is not installed on this PC. "
                "Text, HTML, CSV, and JSON conversions work without it.",
            )
        return True, "ok"
    return (
        False,
        f"Converting .{src_fmt} to .{dst_fmt} is not supported yet. "
        "Try md->txt, md->html, txt->md, html->txt, csv<->json, json->txt, or image formats.",
    )


def list_supported_conversions() -> dict[str, Any]:
    """Return all supported offline everyday file conversions."""
    pil_ok = _pillow_available()
    items: list[dict[str, Any]] = []
    for entry in _TEXT_DATA_CONVERSIONS:
        items.append({**entry, "available": True})
    for src in _IMAGE_FORMATS:
        for dst in _IMAGE_FORMATS:
            if src == dst or (src in ("jpg", "jpeg") and dst in ("jpg", "jpeg")):
                continue
            items.append(
                {
                    "source": src,
                    "target": dst,
                    "category": "image",
                    "description": f"{src.upper()} image to {dst.upper()} image",
                    "available": pil_ok,
                }
            )
    return {
        "ok": True,
        "pillow_available": pil_ok,
        "conversions": items,
        "summary": (
            f"{len([c for c in items if c['available']])} offline conversions ready "
            "(Markdown, Text, HTML, CSV, JSON"
            + (", and Images)." if pil_ok else "; install Pillow for images).")
        ),
    }


def preview_conversion(
    source_path: str,
    target_format: str,
    output_dir: str | None = None,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Validate allowlist & format, compute collision-safe output path, issue single-use confirm_token."""
    root = _resolve_base_dir(base_dir)
    home = _resolve_home_dir(home_dir)

    ok_src, why_src, src_real = _validate_allowlisted_path(
        source_path,
        home_dir=home,
        base_dir=root,
        require_existing_file=True,
    )
    if not ok_src or src_real is None:
        return {"ok": False, "refused": True, "error": why_src}

    out_dir_real: Path | None = None
    if output_dir is not None and str(output_dir).strip():
        ok_dir, why_dir, out_dir_real = _validate_allowlisted_path(
            str(output_dir),
            home_dir=home,
            base_dir=root,
            require_existing_file=False,
            require_existing_dir=True,
        )
        if not ok_dir or out_dir_real is None:
            return {"ok": False, "refused": True, "error": why_dir}

    src_fmt = _normalize_format(src_real.suffix)
    dst_fmt = _normalize_format(target_format)
    supported, why_sup = _is_pair_supported(src_fmt, dst_fmt)
    if not supported:
        return {"ok": False, "refused": True, "error": why_sup}

    out_path = _collision_safe_output_path(src_real, dst_fmt, output_dir=out_dir_real)
    size_bytes = src_real.stat().st_size

    token = _issue_token(
        root,
        {
            "source_path": str(src_real),
            "output_path": str(out_path),
            "source_format": src_fmt,
            "target_format": dst_fmt,
        },
    )
    return {
        "ok": True,
        "confirm_token": token,
        "source_path": str(src_real),
        "output_path": str(out_path),
        "source_format": src_fmt,
        "target_format": dst_fmt,
        "size_bytes": size_bytes,
        "size_human": _human_size(size_bytes),
        "will_overwrite": False,
        "summary": (
            f"Ready to convert {src_real.name} (.{src_fmt} -> .{dst_fmt}) into a new file "
            f"{out_path.name} without touching your original."
        ),
    }


def _run_conversion_bytes(src_real: Path, src_fmt: str, dst_fmt: str) -> bytes:
    if src_fmt in _IMAGE_FORMATS and dst_fmt in _IMAGE_FORMATS:
        return _convert_image_bytes(src_real, dst_fmt)

    text = src_real.read_text(encoding="utf-8", errors="replace")
    if src_fmt == "md" and dst_fmt == "txt":
        return _md_to_txt(text).encode("utf-8")
    if src_fmt == "md" and dst_fmt == "html":
        return _md_to_html(text, title=src_real.stem).encode("utf-8")
    if src_fmt == "txt" and dst_fmt == "md":
        return _txt_to_md(text, title=src_real.stem).encode("utf-8")
    if src_fmt == "html" and dst_fmt == "txt":
        parser = _SafeHTMLTextExtractor()
        parser.feed(text)
        parser.close()
        return parser.get_text().encode("utf-8")
    if src_fmt == "csv" and dst_fmt == "json":
        return _csv_to_json_bytes(text)
    if src_fmt == "json" and dst_fmt == "csv":
        return _json_to_csv_bytes(text)
    if src_fmt == "json" and dst_fmt == "txt":
        return _json_to_txt_bytes(text)
    raise ValueError(f"Unsupported conversion: .{src_fmt} -> .{dst_fmt}")


def execute_conversion(
    confirm_token: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Consume a single-use confirm_token, run the conversion, and record undo history."""
    root = _resolve_base_dir(base_dir)
    home = _resolve_home_dir(home_dir)

    ok_tok, why_tok, payload = _consume_token(root, confirm_token)
    if not ok_tok or payload is None:
        return {"ok": False, "refused": True, "error": why_tok}

    src_str = str(payload.get("source_path") or "")
    out_str = str(payload.get("output_path") or "")
    src_fmt = str(payload.get("source_format") or "")
    dst_fmt = str(payload.get("target_format") or "")

    ok_src, why_src, src_real = _validate_allowlisted_path(
        src_str,
        home_dir=home,
        base_dir=root,
        require_existing_file=True,
    )
    if not ok_src or src_real is None:
        return {"ok": False, "refused": True, "error": why_src}

    out_path = Path(out_str)
    if out_path.exists():
        out_path = _collision_safe_output_path(src_real, dst_fmt, output_dir=out_path.parent)

    ok_out, why_out, out_real = _validate_allowlisted_path(
        str(out_path),
        home_dir=home,
        base_dir=root,
        require_existing_file=False,
    )
    if not ok_out or out_real is None:
        return {"ok": False, "refused": True, "error": why_out}

    try:
        out_bytes = _run_conversion_bytes(src_real, src_fmt, dst_fmt)
    except (ValueError, RuntimeError, json.JSONDecodeError, csv.Error) as exc:
        return {"ok": False, "error": str(exc)}

    _atomic_write_bytes(out_real, out_bytes)
    undo_id = f"convundo_{secrets.token_hex(6)}"
    history = _load_json(_history_path(root), [])
    if not isinstance(history, list):
        history = []
    entry = {
        "undo_id": undo_id,
        "created_at": _utc_now(),
        "source_path": str(src_real),
        "output_path": str(out_real),
        "source_format": src_fmt,
        "target_format": dst_fmt,
        "output_bytes": len(out_bytes),
        "undone": False,
    }
    history.append(entry)
    _atomic_write_json(_history_path(root), history[-_MAX_HISTORY_ITEMS:])

    return {
        "ok": True,
        "undo_id": undo_id,
        "source_path": str(src_real),
        "output_path": str(out_real),
        "source_format": src_fmt,
        "target_format": dst_fmt,
        "output_bytes": len(out_bytes),
        "output_size_human": _human_size(len(out_bytes)),
        "summary": (
            f"Converted {src_real.name} to {out_real.name} ({_human_size(len(out_bytes))}). "
            "Your original file was untouched."
        ),
    }


def undo_conversion(
    undo_id: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Safely remove the generated output file for undo_id if it matches allowlisted history."""
    root = _resolve_base_dir(base_dir)
    home = _resolve_home_dir(home_dir)
    clean_id = str(undo_id or "").strip()
    if not clean_id:
        return {"ok": False, "error": "Missing undo_id."}

    history = _load_json(_history_path(root), [])
    if not isinstance(history, list):
        return {"ok": False, "error": "No conversion history found."}

    target_entry: dict[str, Any] | None = None
    for item in reversed(history):
        if isinstance(item, dict) and str(item.get("undo_id") or "") == clean_id:
            target_entry = item
            break

    if target_entry is None:
        return {"ok": False, "error": f"No conversion record found for '{clean_id}'."}
    if target_entry.get("undone"):
        return {"ok": False, "error": "That conversion was already undone."}

    out_str = str(target_entry.get("output_path") or "")
    ok_out, why_out, out_real = _validate_allowlisted_path(
        out_str,
        home_dir=home,
        base_dir=root,
        require_existing_file=False,
    )
    if not ok_out or out_real is None:
        return {"ok": False, "refused": True, "error": why_out}

    removed = False
    if out_real.exists():
        st = os.lstat(str(out_real))
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return {"ok": False, "refused": True, "error": "Refused: recorded output is no longer a regular file."}
        out_real.unlink()
        removed = True

    target_entry["undone"] = True
    target_entry["undone_at"] = _utc_now()
    _atomic_write_json(_history_path(root), history)

    return {
        "ok": True,
        "undo_id": clean_id,
        "removed": removed,
        "removed_path": str(out_real),
        "summary": (
            f"Undid conversion and removed {out_real.name}. Your original file remains intact."
            if removed
            else f"Marked conversion undone ({out_real.name} was already removed)."
        ),
    }
