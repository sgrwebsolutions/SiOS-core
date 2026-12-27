"""Everyday Photo & Image Quick-Fixer (ADR 0119).

Pure-Python image header inspector (PNG, JPEG, GIF, BMP, WebP) and safe,
non-destructive image quick-fixer (resize, rotate, compress) enforcing the
Audit 4 user-folder allowlist + SIOS_HOME, refusing symlinks, traversal,
hidden/secret paths, non-regular files, and files > 50 MiB. Never overwrites
originals; uses single-use confirmation tokens and reversible undo into
SIOS_HOME/trash/img-<id>/.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
import struct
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

MAX_IMAGE_BYTES = 50 * 1024 * 1024  # 50 MiB
VALID_ACTIONS = ("resize", "rotate", "compress")
VALID_DEGREES = (90, 180, 270)
MIN_DIMENSION = 16
MAX_DIMENSION = 8192
MIN_QUALITY = 20
MAX_QUALITY = 95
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


def _pillow_available() -> bool:
    try:
        import PIL.Image  # noqa: F401

        return True
    except Exception:
        return False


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
    return sios_home / "image_history.json"


def _tokens_path(sios_home: Path) -> Path:
    return sios_home / "image_tokens.json"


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


def _validate_allowlisted_path(
    raw: str | Path,
    *,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
    require_existing_file: bool = False,
    require_existing_dir: bool = False,
    max_file_bytes: int | None = None,
) -> tuple[bool, str, Path | None]:
    raw_str = str(raw or "").strip()
    if not raw_str:
        return False, "Please provide an image or folder path inside your user folders.", None
    if "\x00" in raw_str or _SHELL_META_RE.search(raw_str):
        return False, "Refused: path contains unsafe control or shell characters.", None

    p_raw = Path(raw_str).expanduser()
    if ".." in p_raw.parts:
        return False, "Refused: path traversal ('..') is not allowed.", None

    home_real = Path(os.path.realpath(str(_resolve_home_dir(home_dir))))
    sios_real = Path(os.path.realpath(str(_resolve_sios_home(sios_home))))

    if not p_raw.is_absolute():
        p_raw = home_real / p_raw

    if is_secret_path(p_raw)[0]:
        return False, "Refused: secret or credential paths cannot be accessed.", None

    real = Path(os.path.realpath(str(p_raw)))
    if is_secret_path(real)[0]:
        return False, "Refused: secret or credential paths cannot be accessed.", None

    in_sios_home = _is_within(real, sios_real)
    if in_sios_home:
        if _has_symlink_component(p_raw, sios_real):
            return False, "Refused: symlinks are not allowed.", None
        rel_sios = real.relative_to(sios_real)
        if has_hidden_component(rel_sios):
            return False, "Refused: hidden files and hidden folders cannot be accessed.", None
        trash_real = Path(os.path.realpath(str(_trash_root(sios_real))))
        if _is_within(real, trash_real):
            return False, "Refused: internal trash folder cannot be targeted.", None
    else:
        if _has_symlink_component(p_raw, home_real):
            return False, "Refused: symlinks are not allowed.", None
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
                "Refused: Image Quick-Fixer only works inside Desktop, Documents, Downloads, Pictures, Music, Videos, or SIOS_HOME.",
                None,
            )
        if not rel_home.parts or rel_home.parts[0] not in ALLOWED_USER_HOME_DIRS:
            return (
                False,
                "Refused: Image Quick-Fixer only works inside Desktop, Documents, Downloads, Pictures, Music, Videos, or SIOS_HOME.",
                None,
            )
        if has_hidden_component(rel_home):
            return False, "Refused: hidden files and hidden folders cannot be accessed.", None

    if require_existing_dir:
        if not real.exists() or not real.is_dir() or real.is_symlink():
            return False, "Refused: output folder must be an existing allowlisted directory.", None
        return True, "ok", real

    if require_existing_file:
        if not real.exists():
            return False, "Image file not found inside your allowed user folders.", None
        try:
            st = os.lstat(str(real))
        except OSError:
            return False, "Refused: could not inspect file safely.", None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return False, "Refused: Image Quick-Fixer only operates on regular files.", None
        if max_file_bytes is not None and st.st_size > max_file_bytes:
            return (
                False,
                f"Refused: image exceeds the {_human_size(max_file_bytes)} safety limit.",
                None,
            )
        return True, "ok", real

    return True, "ok", real


def _parse_jpeg_dimensions(path: Path) -> tuple[int, int] | None:
    sof_markers = {
        0xC0, 0xC1, 0xC2, 0xC3,
        0xC5, 0xC6, 0xC7,
        0xC9, 0xCA, 0xCB,
        0xCD, 0xCE, 0xCF,
    }
    with path.open("rb") as fh:
        if fh.read(2) != b"\xff\xd8":
            return None
        while True:
            b = fh.read(1)
            if not b:
                return None
            while b != b"\xff":
                b = fh.read(1)
                if not b:
                    return None
            while b == b"\xff":
                b = fh.read(1)
                if not b:
                    return None
            marker = b[0]
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                if marker == 0xD9:
                    return None
                continue
            seg_len_bytes = fh.read(2)
            if len(seg_len_bytes) < 2:
                return None
            seg_len = struct.unpack(">H", seg_len_bytes)[0]
            if seg_len < 2:
                return None
            if marker in sof_markers:
                body = fh.read(5)
                if len(body) < 5:
                    return None
                height, width = struct.unpack(">HH", body[1:5])
                return int(width), int(height)
            fh.seek(seg_len - 2, os.SEEK_CUR)


def _parse_webp_dimensions(head: bytes) -> tuple[int, int] | None:
    if len(head) < 30 or head[0:4] != b"RIFF" or head[8:12] != b"WEBP":
        return None
    chunk = head[12:16]
    if chunk == b"VP8X" and len(head) >= 30:
        w = 1 + int.from_bytes(head[24:27], "little")
        h = 1 + int.from_bytes(head[27:30], "little")
        return w, h
    if chunk == b"VP8 " and len(head) >= 30:
        if head[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", head[26:30])
            return w & 0x3FFF, h & 0x3FFF
    if chunk == b"VP8L" and len(head) >= 25:
        if head[20] == 0x2F:
            bits = int.from_bytes(head[21:25], "little")
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            return w, h
    return None


def _parse_image_header(path: Path) -> tuple[str, int, int] | None:
    """Pure-Python header parser for PNG, JPEG, GIF, BMP, and WebP."""
    try:
        with path.open("rb") as fh:
            head = fh.read(64)
    except OSError:
        return None

    if len(head) >= 24 and head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
        w, h = struct.unpack(">II", head[16:24])
        return "PNG", int(w), int(h)

    if len(head) >= 10 and head[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", head[6:10])
        return "GIF", int(w), int(h)

    if len(head) >= 26 and head[:2] == b"BM":
        w, h = struct.unpack("<ii", head[18:26])
        return "BMP", abs(int(w)), abs(int(h))

    if len(head) >= 30 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        dims = _parse_webp_dimensions(head)
        if dims is not None:
            return "WEBP", dims[0], dims[1]

    if len(head) >= 2 and head[:2] == b"\xff\xd8":
        dims = _parse_jpeg_dimensions(path)
        if dims is not None:
            return "JPEG", dims[0], dims[1]

    return None


def _collision_safe_output_path(
    source: Path, action: str, out_dir: Path, force_ext: str | None = None
) -> Path:
    suffix_map = {
        "resize": "-resized",
        "rotate": "-rotated",
        "compress": "-small",
    }
    tag = suffix_map.get(action, "-fixed")
    ext = force_ext if force_ext is not None else (source.suffix or ".png")
    stem = source.stem or "image"
    candidate = out_dir / f"{stem}{tag}{ext}"
    counter = 2
    while candidate.exists() or candidate == source:
        candidate = out_dir / f"{stem}{tag}-{counter}{ext}"
        counter += 1
    return candidate


def _store_token(sios_home: Path, payload: dict[str, Any]) -> str:
    tpath = _tokens_path(sios_home)
    data = _read_json(tpath, {"tokens": {}})
    tokens = data.get("tokens")
    if not isinstance(tokens, dict):
        tokens = {}
    now = time.time()
    fresh: dict[str, Any] = {}
    for k, v in tokens.items():
        if isinstance(v, dict) and float(v.get("expires_at", 0)) > now:
            fresh[k] = v
    if len(fresh) >= _MAX_PENDING_TOKENS:
        oldest = sorted(fresh.items(), key=lambda kv: float(kv[1].get("created_at", 0)))
        for k, _ in oldest[: len(fresh) - _MAX_PENDING_TOKENS + 1]:
            fresh.pop(k, None)
    token = f"img_{secrets.token_urlsafe(18)}"
    fresh[token] = {
        **payload,
        "created_at": now,
        "expires_at": now + _TOKEN_TTL_SECONDS,
    }
    _write_json_0600(tpath, {"tokens": fresh})
    return token


def _consume_token(sios_home: Path, confirm_token: str) -> dict[str, Any] | None:
    tok = str(confirm_token or "").strip()
    if not tok:
        return None
    tpath = _tokens_path(sios_home)
    data = _read_json(tpath, {"tokens": {}})
    tokens = data.get("tokens")
    if not isinstance(tokens, dict) or tok not in tokens:
        return None
    entry = tokens.pop(tok, None)
    _write_json_0600(tpath, {"tokens": tokens})
    if not isinstance(entry, dict):
        return None
    if float(entry.get("expires_at", 0)) <= time.time():
        return None
    return entry


def inspect_image(
    image_path: str | Path,
    *,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Inspect an allowlisted image file's format, dimensions, and size using pure Python."""
    ok, msg, real = _validate_allowlisted_path(
        image_path,
        sios_home=sios_home,
        home_dir=home_dir,
        require_existing_file=True,
        max_file_bytes=MAX_IMAGE_BYTES,
    )
    if not ok or real is None:
        return {"ok": False, "error": msg}

    parsed = _parse_image_header(real)
    if parsed is None:
        return {
            "ok": False,
            "error": "Unsupported or unreadable image file. Supported formats: PNG, JPEG, GIF, BMP, WebP.",
        }

    fmt, width, height = parsed
    size_bytes = real.stat().st_size
    megapixels = round((width * height) / 1_000_000.0, 2)
    hsize = _human_size(size_bytes)
    pil_ok = _pillow_available()
    summary = (
        f"{real.name}: {fmt} image, {width} x {height} px ({megapixels:.2f} MP), {hsize}."
    )
    return {
        "ok": True,
        "path": str(real),
        "name": real.name,
        "format": fmt,
        "width": width,
        "height": height,
        "size_bytes": size_bytes,
        "human_size": hsize,
        "megapixels": megapixels,
        "pillow_available": pil_ok,
        "summary": summary,
    }


def _estimate_resize(width: int, height: int, max_w: int, max_h: int) -> tuple[int, int]:
    if width <= max_w and height <= max_h:
        return width, height
    ratio = min(max_w / float(width), max_h / float(height))
    return max(1, int(round(width * ratio))), max(1, int(round(height * ratio)))


def preview_image_fix(
    image_path: str | Path,
    action: str,
    *,
    max_width: int | None = None,
    max_height: int | None = None,
    degrees: int = 90,
    quality: int = 82,
    output_dir: str | Path | None = None,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Preview a non-destructive image fix and issue a single-use confirm_token."""
    act = str(action or "").strip().lower()
    if act not in VALID_ACTIONS:
        return {
            "ok": False,
            "error": f"Unknown image action '{act}'. Choose one of: {', '.join(VALID_ACTIONS)}.",
        }

    info = inspect_image(image_path, sios_home=sios_home, home_dir=home_dir)
    if not info.get("ok"):
        return info

    src = Path(info["path"])
    if output_dir is not None and str(output_dir).strip():
        ok_dir, dir_msg, out_dir = _validate_allowlisted_path(
            output_dir,
            sios_home=sios_home,
            home_dir=home_dir,
            require_existing_dir=True,
        )
        if not ok_dir or out_dir is None:
            return {"ok": False, "error": dir_msg}
    else:
        out_dir = src.parent

    try:
        deg_int = int(degrees)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Rotation degrees must be 90, 180, or 270."}
    if act == "rotate" and deg_int not in VALID_DEGREES:
        return {"ok": False, "error": "Rotation degrees must be 90, 180, or 270."}

    try:
        qual_int = max(MIN_QUALITY, min(int(quality), MAX_QUALITY))
    except (TypeError, ValueError):
        qual_int = 82

    mw: int | None = None
    mh: int | None = None
    if max_width is not None and str(max_width).strip() != "":
        try:
            mw = max(MIN_DIMENSION, min(int(max_width), MAX_DIMENSION))
        except (TypeError, ValueError):
            return {"ok": False, "error": "max_width must be an integer between 16 and 8192."}
    if max_height is not None and str(max_height).strip() != "":
        try:
            mh = max(MIN_DIMENSION, min(int(max_height), MAX_DIMENSION))
        except (TypeError, ValueError):
            return {"ok": False, "error": "max_height must be an integer between 16 and 8192."}
    if act == "resize" and mw is None and mh is None:
        mw, mh = 1600, 1600
    elif act == "resize":
        mw = mw or MAX_DIMENSION
        mh = mh or MAX_DIMENSION

    w = int(info["width"])
    h = int(info["height"])
    if act == "resize":
        est_w, est_h = _estimate_resize(w, h, mw or w, mh or h)
        detail = f"resize to fit {mw}x{mh} (est. {est_w}x{est_h} px)"
    elif act == "rotate":
        est_w, est_h = (h, w) if deg_int in (90, 270) else (w, h)
        detail = f"rotate {deg_int} degrees clockwise ({est_w}x{est_h} px)"
    else:
        est_w, est_h = w, h
        detail = f"compress at quality {qual_int}%"

    force_ext = ".jpg" if (act == "compress" and info["format"] == "BMP") else None
    out_path = _collision_safe_output_path(src, act, out_dir, force_ext=force_ext)

    sios_root = _resolve_sios_home(sios_home)
    confirm_token = _store_token(
        sios_root,
        {
            "action": act,
            "source_path": str(src),
            "output_dir": str(out_dir),
            "output_path": str(out_path),
            "max_width": mw,
            "max_height": mh,
            "degrees": deg_int,
            "quality": qual_int,
            "source_format": info["format"],
        },
    )

    pil_ok = bool(info["pillow_available"])
    summary = (
        f"Ready to {detail} for {src.name} -> {out_path.name} "
        "(original file will NOT be modified)."
    )
    if not pil_ok:
        summary += " Note: Pillow (PIL) is not installed, so execution will explain how to enable edits."

    return {
        "ok": True,
        "action": act,
        "source_path": str(src),
        "output_path": str(out_path),
        "output_name": out_path.name,
        "format": info["format"],
        "width": w,
        "height": h,
        "estimated_width": est_w,
        "estimated_height": est_h,
        "max_width": mw,
        "max_height": mh,
        "degrees": deg_int,
        "quality": qual_int,
        "pillow_available": pil_ok,
        "confirm_token": confirm_token,
        "summary": summary,
    }


def _save_pillow_image(img: Any, out_path: Path, fmt: str, quality: int) -> None:
    from PIL import Image

    save_fmt = fmt.upper()
    if out_path.suffix.lower() in (".jpg", ".jpeg"):
        save_fmt = "JPEG"
    elif out_path.suffix.lower() == ".png":
        save_fmt = "PNG"
    elif out_path.suffix.lower() == ".webp":
        save_fmt = "WEBP"
    elif out_path.suffix.lower() == ".gif":
        save_fmt = "GIF"
    elif out_path.suffix.lower() == ".bmp":
        save_fmt = "BMP"

    to_save = img
    if save_fmt == "JPEG":
        if to_save.mode in ("RGBA", "LA") or (to_save.mode == "P" and "transparency" in to_save.info):
            rgba = to_save.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[-1])
            to_save = bg
        elif to_save.mode != "RGB":
            to_save = to_save.convert("RGB")
        to_save.save(str(out_path), format="JPEG", quality=quality, optimize=True)
    elif save_fmt == "WEBP":
        to_save.save(str(out_path), format="WEBP", quality=quality)
    elif save_fmt == "PNG":
        to_save.save(str(out_path), format="PNG", optimize=True, compress_level=9)
    else:
        to_save.save(str(out_path), format=save_fmt)


def execute_image_fix(
    confirm_token: str,
    *,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Consume a single-use confirm_token and write a fixed copy without touching the original."""
    sios_root = _resolve_sios_home(sios_home)
    entry = _consume_token(sios_root, confirm_token)
    if entry is None:
        return {
            "ok": False,
            "error": "Invalid, expired, or already-used confirmation token. Please run preview again.",
        }

    try:
        from PIL import Image
    except Exception:
        return {
            "ok": False,
            "pillow_available": False,
            "error": "Image editing requires Pillow (PIL), which is not installed in this Python environment.",
        }

    act = str(entry.get("action") or "")
    src_str = str(entry.get("source_path") or "")
    out_dir_str = str(entry.get("output_dir") or "")

    ok_src, msg_src, src = _validate_allowlisted_path(
        src_str,
        sios_home=sios_root,
        home_dir=home_dir,
        require_existing_file=True,
        max_file_bytes=MAX_IMAGE_BYTES,
    )
    if not ok_src or src is None:
        return {"ok": False, "error": msg_src}

    ok_dir, msg_dir, out_dir = _validate_allowlisted_path(
        out_dir_str,
        sios_home=sios_root,
        home_dir=home_dir,
        require_existing_dir=True,
    )
    if not ok_dir or out_dir is None:
        return {"ok": False, "error": msg_dir}

    src_fmt = str(entry.get("source_format") or "PNG")
    force_ext = ".jpg" if (act == "compress" and src_fmt == "BMP") else None
    out_path = _collision_safe_output_path(src, act, out_dir, force_ext=force_ext)

    orig_bytes = src.stat().st_size
    qual_int = max(MIN_QUALITY, min(int(entry.get("quality") or 82), MAX_QUALITY))

    try:
        with Image.open(str(src)) as im:
            work = im.copy()
            if act == "resize":
                mw = max(MIN_DIMENSION, min(int(entry.get("max_width") or 1600), MAX_DIMENSION))
                mh = max(MIN_DIMENSION, min(int(entry.get("max_height") or 1600), MAX_DIMENSION))
                resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
                work.thumbnail((mw, mh), resample)
            elif act == "rotate":
                deg = int(entry.get("degrees") or 90)
                if deg not in VALID_DEGREES:
                    return {"ok": False, "error": "Invalid rotation degrees."}
                work = work.rotate(-deg, expand=True)
            elif act == "compress":
                pass
            else:
                return {"ok": False, "error": f"Unsupported action '{act}'."}

            new_w, new_h = work.size
            _save_pillow_image(work, out_path, src_fmt, qual_int)
    except Exception as exc:
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass
        return {"ok": False, "error": f"Could not process image: {exc}"}

    new_bytes = out_path.stat().st_size
    bytes_saved = orig_bytes - new_bytes
    undo_id = f"img-{secrets.token_hex(6)}"

    hpath = _history_path(sios_root)
    hist = _read_json(hpath, {"entries": []})
    entries = hist.get("entries")
    if not isinstance(entries, list):
        entries = []
    entries.append(
        {
            "undo_id": undo_id,
            "timestamp": _utc_now(),
            "action": act,
            "source_path": str(src),
            "output_path": str(out_path),
            "original_size_bytes": orig_bytes,
            "new_size_bytes": new_bytes,
            "bytes_saved": bytes_saved,
            "width": new_w,
            "height": new_h,
            "undone": False,
            "undone_at": None,
            "trash_path": None,
        }
    )
    entries = entries[-_MAX_HISTORY_ENTRIES:]
    _write_json_0600(hpath, {"entries": entries})

    saved_note = (
        f"saved {_human_size(bytes_saved)}"
        if bytes_saved > 0
        else f"size {_human_size(new_bytes)}"
    )
    return {
        "ok": True,
        "undo_id": undo_id,
        "action": act,
        "source_path": str(src),
        "output_path": str(out_path),
        "output_name": out_path.name,
        "original_size_bytes": orig_bytes,
        "new_size_bytes": new_bytes,
        "bytes_saved": bytes_saved,
        "width": new_w,
        "height": new_h,
        "summary": (
            f"Saved {out_path.name} ({new_w}x{new_h} px, {saved_note}). "
            f"Original {src.name} was kept untouched."
        ),
    }


def undo_image_fix(
    undo_id: str | None = None,
    *,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Reversibly move a newly created fixed image into SIOS_HOME/trash/img-<id>/."""
    sios_root = _resolve_sios_home(sios_home)
    hpath = _history_path(sios_root)
    hist = _read_json(hpath, {"entries": []})
    entries = hist.get("entries")
    if not isinstance(entries, list) or not entries:
        return {"ok": False, "error": "No image quick-fix history found to undo."}

    target_idx: int | None = None
    wanted = str(undo_id or "").strip()
    if wanted:
        for i in range(len(entries) - 1, -1, -1):
            e = entries[i]
            if isinstance(e, dict) and str(e.get("undo_id")) == wanted:
                target_idx = i
                break
        if target_idx is None:
            return {"ok": False, "error": f"Undo ID '{wanted}' was not found."}
    else:
        for i in range(len(entries) - 1, -1, -1):
            e = entries[i]
            if isinstance(e, dict) and not e.get("undone"):
                target_idx = i
                break
        if target_idx is None:
            return {"ok": False, "error": "All previous image edits have already been undone."}

    rec = entries[target_idx]
    if rec.get("undone"):
        return {"ok": False, "error": f"Edit '{rec.get('undo_id')}' was already undone."}

    out_str = str(rec.get("output_path") or "")
    ok_out, msg_out, out_real = _validate_allowlisted_path(
        out_str,
        sios_home=sios_root,
        home_dir=home_dir,
        require_existing_file=True,
    )
    if not ok_out or out_real is None:
        return {"ok": False, "error": msg_out}

    uid = str(rec.get("undo_id") or f"img-{secrets.token_hex(4)}")
    folder_name = uid if uid.startswith("img-") else f"img-{uid}"
    trash_dir = _trash_root(sios_root) / folder_name
    trash_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(str(trash_dir), 0o700)
    trash_dest = trash_dir / out_real.name
    shutil.move(str(out_real), str(trash_dest))

    rec["undone"] = True
    rec["undone_at"] = _utc_now()
    rec["trash_path"] = str(trash_dest)
    entries[target_idx] = rec
    _write_json_0600(hpath, {"entries": entries})

    return {
        "ok": True,
        "undo_id": uid,
        "moved_from": str(out_real),
        "trash_path": str(trash_dest),
        "summary": f"Moved {out_real.name} to SiOS trash ({trash_dir.name}). Original image remains untouched.",
    }
