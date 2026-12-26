"""Optional Copy-Only Old-OS Import & Live Resource Comfort Autopilot API (ADR 0093).

Endpoints for Breath Evolved:
- GET  /api/import/live       detected old-OS partitions (honest empty list), categories, receipts
- POST /api/import/preview    read-only dry-run scan with secret & symlink hard-deny
- POST /api/import/run        fail-closed two-step confirmed, strictly copy-only import
- GET  /api/comfort/live      live sensors, active AI budget preset, fast hardware summary
- POST /api/comfort/budget    validate + atomically persist preset (eco | balanced | full)

Invariants:
- Import is never mandatory and never runs automatically.
- Source folders are only read: nothing in source_root is modified, moved or deleted.
- Sensitive paths (.ssh, .gnupg, .aws, .kube, .config/gcloud, .env, id_rsa,
  id_ed25519, *.pem, *.key, credentials*, secrets*) and symlinks are never copied.
- Python 3.10 AST compatible, every function <= 250 lines.
"""

from __future__ import annotations

import fnmatch
import json
import os
import shutil
import stat
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.importer.bookmarks import collect_bookmarks, export_bookmarks_html
from sios.importer.detect import detect_old_os_partitions, find_user_homes
from sios.importer.state import load_import_receipts as state_receipts, load_offer_state, record_import_receipt
from sios.security.web_confirm import make_scoped_approval_broker

SUPPORTED_CATEGORIES: tuple[str, ...] = ("documents", "pictures", "music", "downloads", "bookmarks")
_CATEGORY_DIRS: dict[str, tuple[str, ...]] = {
    "documents": ("Documents", "documents"),
    "pictures": ("Pictures", "pictures", "Photos"),
    "music": ("Music", "music"),
    "downloads": ("Downloads", "downloads"),
}
COMFORT_PRESETS: tuple[str, ...] = ("eco", "balanced", "full")
_PRESET_TO_MODE = {"eco": "quiet", "balanced": "balanced", "full": "turbo"}
_SENSITIVE_DIRS = frozenset({".ssh", ".gnupg", ".aws", ".kube"})
_SENSITIVE_NAMES = frozenset({".env", "id_rsa", "id_ed25519"})
_SENSITIVE_GLOBS = ("*.pem", "*.key", "credentials*", "secrets*", ".env.*", "id_rsa*", "id_ed25519*")
_MAX_SCAN_FILES = 200_000
_MAX_SAMPLES = 12
_MAX_SKIPPED_REPORTED = 50


# ------------------------------------------------------------------ helpers


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _sensitive_reason(name: str, parent_parts: tuple[str, ...]) -> str:
    low = name.lower()
    if low in _SENSITIVE_DIRS:
        return "sensitive folder"
    if len(parent_parts) >= 1 and parent_parts[-1].lower() == ".config" and low == "gcloud":
        return "sensitive folder"
    if low in _SENSITIVE_NAMES:
        return "sensitive file"
    if any(fnmatch.fnmatchcase(low, pat) for pat in _SENSITIVE_GLOBS):
        return "sensitive file"
    return ""


def _is_within(child: Path, root: Path) -> bool:
    try:
        child.relative_to(root)
        return True
    except ValueError:
        return False


# ------------------------------------------------------------------ import: sources


def _detected_sources() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        parts = detect_old_os_partitions()
    except (OSError, ValueError, subprocess.SubprocessError):
        parts = []
    for p in parts:
        mp = str(p.mountpoint or "")
        mounted = bool(mp) and Path(mp).is_dir()
        out.append(
            {
                "device": p.device,
                "fstype": p.fstype,
                "os_label": p.os_label,
                "size_bytes": int(p.size_bytes or 0),
                "mountpoint": mp,
                "mounted": mounted,
                "usable_source": mounted,
                "note": p.note,
            }
        )
    return out


def get_import_live(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """GET /api/import/live — read-only; never mounts, copies or changes anything."""
    detected = _detected_sources()
    mounted = [d for d in detected if d["mounted"]]
    try:
        offer = load_offer_state()
    except (OSError, ValueError):
        offer = {"state": "pending"}
    receipts = state_receipts(base_dir)
    return 200, {
        "ok": True,
        "optional": True,
        "mandatory": False,
        "auto_runs": False,
        "copy_only": True,
        "detected": detected,
        "mounted_sources": mounted,
        "mounted_count": len(mounted),
        "empty_message": "" if mounted else "No other OS partitions mounted — import is always optional",
        "categories": list(SUPPORTED_CATEGORIES),
        "offer_state": str(offer.get("state") or "pending"),
        "receipts": [{k: v for k, v in r.items() if k != "created_files"} for r in reversed(receipts)][:20],
        "receipt_count": len(receipts),
        "destination_root": str(Path(base_dir) / "imports" / "old-os"),
    }


def _normalize_categories(raw: Any) -> tuple[list[str] | None, str]:
    if raw is None:
        return list(SUPPORTED_CATEGORIES), ""
    if not isinstance(raw, list) or not raw:
        return None, "categories must be a non-empty list"
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            return None, "categories must be strings"
        c = item.strip().lower()
        if c not in SUPPORTED_CATEGORIES:
            return None, f"unsupported category: {item[:40]}"
        if c not in out:
            out.append(c)
    return out, ""


def resolve_import_source(base_dir: Path, raw: Any) -> tuple[int, Path | None, str]:
    """Validate source_root: existing real directory, no traversal, not sensitive."""
    if not isinstance(raw, str) or not raw.strip():
        return 400, None, "source_root is required"
    text = raw.strip()
    if "\x00" in text or len(text) > 4096:
        return 400, None, "invalid source_root"
    expanded = os.path.expanduser(text)
    if ".." in Path(expanded).parts:
        return 400, None, "path traversal is not allowed in source_root"
    if not os.path.isabs(expanded):
        return 400, None, "source_root must be an absolute path"
    cand = Path(expanded)
    if cand.is_symlink():
        return 400, None, "source_root must not be a symlink"
    if not cand.exists():
        detected = {d["mountpoint"] for d in _detected_sources() if d["mounted"]}
        if text not in detected:
            return 400, None, "source_root does not exist"
    if not cand.is_dir():
        return 400, None, "source_root is not a directory"
    real = Path(os.path.realpath(str(cand)))
    parts = real.parts
    for i, part in enumerate(parts):
        if _sensitive_reason(part, tuple(parts[:i])):
            return 400, None, "source_root is a sensitive location and cannot be imported"
    for sub in ("keys", "sealed_keys"):
        if _is_within(real, Path(os.path.realpath(str(Path(base_dir) / sub)))):
            return 400, None, "source_root is a SiOS key store and cannot be imported"
    return 200, real, "ok"


def confirm_target_for(source_root: Path, categories: list[str]) -> str:
    """Canonical confirmation target binding source_root + categories."""
    return f"{source_root}|{','.join(sorted(categories))}"


# ------------------------------------------------------------------ import: scan


def _scan_tree(root: Path, start: Path, label_prefix: str, found: list[tuple[Path, str]], skipped: list[dict[str, str]]) -> None:
    """Walk start without following symlinks; record regular files and denied entries."""
    stack = [start]
    while stack and len(found) < _MAX_SCAN_FILES:
        cur = stack.pop()
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            p = Path(entry.path)
            rel = p.relative_to(root)
            rel_label = (label_prefix + "/" if label_prefix else "") + rel.as_posix()
            parent_parts = tuple(rel.parts[:-1])
            reason = _sensitive_reason(entry.name, parent_parts)
            if reason:
                skipped.append({"path": rel_label, "reason": reason})
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                skipped.append({"path": rel_label, "reason": "unreadable"})
                continue
            if stat.S_ISLNK(st.st_mode):
                try:
                    target = Path(os.path.realpath(str(p)))
                except OSError:
                    target = None
                escapes = target is None or not _is_within(target, root)
                skipped.append(
                    {"path": rel_label, "reason": "symlink escaping source_root" if escapes else "symlink (never copied)"}
                )
                continue
            if stat.S_ISDIR(st.st_mode):
                stack.append(p)
            elif stat.S_ISREG(st.st_mode):
                found.append((p, rel_label))


def _home_candidates(root: Path) -> list[Path]:
    homes = [h for h in find_user_homes(root) if not h.is_symlink()]
    return homes


def _scan_import(root: Path, categories: list[str]) -> dict[str, Any]:
    homes = _home_candidates(root)
    bases: list[tuple[Path, str]] = [(root, "")] + [(h, h.name) for h in homes if h != root]
    found: list[tuple[Path, str, str]] = []
    skipped: list[dict[str, str]] = []
    for cat in categories:
        if cat == "bookmarks":
            continue
        for base, prefix in bases:
            for dirname in _CATEGORY_DIRS[cat]:
                d = base / dirname
                if d.is_symlink():
                    skipped.append({"path": (prefix + "/" if prefix else "") + dirname, "reason": "symlink (never copied)"})
                    continue
                if d.is_dir():
                    local: list[tuple[Path, str]] = []
                    _scan_tree(root, d, prefix, local, skipped)
                    found.extend((p, lbl, cat) for p, lbl in local)
                    break
    # Report sensitive top-level entries of the source (and of each user home) even
    # though category scans never descend into them.
    for base, prefix in bases:
        try:
            top = sorted(os.scandir(base), key=lambda e: e.name)
        except OSError:
            continue
        for entry in top:
            reason = _sensitive_reason(entry.name, ())
            if reason:
                skipped.append({"path": (prefix + "/" if prefix else "") + entry.name, "reason": reason})
            elif entry.is_symlink():
                target = Path(os.path.realpath(entry.path))
                if not _is_within(target, root):
                    skipped.append(
                        {"path": (prefix + "/" if prefix else "") + entry.name, "reason": "symlink escaping source_root"}
                    )
    bookmarks = 0
    if "bookmarks" in categories:
        for base, _prefix in bases:
            try:
                bookmarks += len(collect_bookmarks(base))
            except (OSError, ValueError):
                continue
    total = 0
    for p, _lbl, _cat in found:
        try:
            total += p.stat().st_size
        except OSError:
            continue
    # De-duplicate skipped entries (same folder can be visited once per category only, but be safe).
    uniq: list[dict[str, str]] = []
    seen: set[str] = set()
    for s in skipped:
        if s["path"] not in seen:
            seen.add(s["path"])
            uniq.append(s)
    return {
        "files": found,
        "file_count": len(found),
        "total_bytes": total,
        "bookmark_count": bookmarks,
        "skipped": uniq,
        "homes": [str(h) for h in homes],
    }


def preview_import(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """POST /api/import/preview — read-only dry run."""
    status, root, msg = resolve_import_source(base_dir, data.get("source_root"))
    if root is None:
        return status, {"ok": False, "error": "invalid_source_root", "reason": msg}
    cats, cerr = _normalize_categories(data.get("categories"))
    if cats is None:
        return 400, {"ok": False, "error": "invalid_categories", "reason": cerr}
    scan = _scan_import(root, cats)
    dest_root = Path(base_dir) / "imports" / "old-os"
    probe = Path(base_dir) if Path(base_dir).is_dir() else Path(tempfile.gettempdir())
    free = shutil.disk_usage(str(probe)).free
    return 200, {
        "ok": True,
        "dry_run": True,
        "copy_only": True,
        "source_root": str(root),
        "categories": cats,
        "file_count": scan["file_count"],
        "total_bytes": scan["total_bytes"],
        "bookmark_count": scan["bookmark_count"],
        "sample_paths": [lbl for _p, lbl, _c in scan["files"][:_MAX_SAMPLES]],
        "skipped_sensitive": scan["skipped"][:_MAX_SKIPPED_REPORTED],
        "skipped_sensitive_count": len(scan["skipped"]),
        "user_homes": scan["homes"],
        "free_bytes": free,
        "fits_on_disk": free > int(scan["total_bytes"] * 1.05),
        "destination_root": str(dest_root),
        "confirm_action": "import_run",
        "confirm_target": confirm_target_for(root, cats),
    }


# ------------------------------------------------------------------ import: run


def _require_confirmed_import(
    base_dir: Path,
    *,
    target: str,
    confirmed: bool,
    approval_token: str | None,
    confirmation_store: Any,
    permission_broker: Any,
) -> tuple[int, dict[str, Any]] | None:
    tok = (approval_token or "").strip()
    if not tok:
        return 403, {
            "ok": False,
            "error": "approval_token_required",
            "reason": "Blind confirmed=true calls are rejected. Complete the two-step confirmation for import_run.",
            "requires_confirm": True,
        }
    if not confirmed:
        return 403, {
            "ok": False,
            "error": "permission_denied",
            "reason": "Explicit confirmation (confirmed=true) is required for import_run.",
            "requires_confirm": True,
        }
    if confirmation_store is None or not confirmation_store.consume_approval(tok, "import_run", target):
        return 403, {
            "ok": False,
            "error": "invalid_approval_token",
            "reason": "Approval token is invalid, expired, already used, or bound to a different source/categories.",
            "requires_confirm": True,
        }
    broker = make_scoped_approval_broker(base_dir, base_broker=permission_broker)
    decision = broker.authorize("import_run", "confirm", {"target": target}, "copy-only old-OS file import")
    if not decision.allowed:
        return 403, {"ok": False, "error": "permission_denied", "reason": decision.reason, "requires_confirm": True}
    return None


def _safe_dest_name(root: Path) -> str:
    name = root.name or "root"
    clean = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in name).strip("._") or "source"
    return clean[:48]


def _copy_scanned(root: Path, files: list[tuple[Path, str, str]], dest: Path) -> tuple[int, int, list[str], list[dict[str, str]]]:
    copied = 0
    copied_bytes = 0
    created: list[str] = []
    skipped: list[dict[str, str]] = []
    dest_real = Path(os.path.realpath(str(dest)))
    for src, label, cat in files:
        # Re-check at copy time: must still be a regular file, not a symlink, inside root.
        try:
            st = os.lstat(str(src))
        except OSError:
            skipped.append({"path": label, "reason": "unreadable"})
            continue
        if not stat.S_ISREG(st.st_mode) or not _is_within(Path(os.path.realpath(str(src))), root):
            skipped.append({"path": label, "reason": "not a regular file inside source_root"})
            continue
        parts = src.relative_to(root).parts
        if any(_sensitive_reason(part, tuple(parts[:i])) for i, part in enumerate(parts)):
            skipped.append({"path": label, "reason": "sensitive path"})
            continue
        target = dest / cat / label
        target.parent.mkdir(parents=True, exist_ok=True)
        if not _is_within(Path(os.path.realpath(str(target.parent))), dest_real):
            skipped.append({"path": label, "reason": "destination escape blocked"})
            continue
        if target.exists() or target.is_symlink():
            target = target.with_name(f"{target.stem} (imported){target.suffix}")
        try:
            with open(str(src), "rb") as fin, open(str(target), "xb") as fout:
                shutil.copyfileobj(fin, fout, 1024 * 1024)
            shutil.copystat(str(src), str(target), follow_symlinks=False)
        except OSError:
            skipped.append({"path": label, "reason": "copy failed"})
            continue
        copied += 1
        copied_bytes += st.st_size
        created.append(str(target))
    return copied, copied_bytes, created, skipped


def run_import_gated(
    base_dir: Path,
    data: dict[str, Any],
    *,
    approval_token: str | None = None,
    confirmation_store: Any = None,
    permission_broker: Any = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/import/run — two-step confirmed, strictly copy-only import."""
    status, root, msg = resolve_import_source(base_dir, data.get("source_root"))
    if root is None:
        return status, {"ok": False, "error": "invalid_source_root", "reason": msg}
    cats, cerr = _normalize_categories(data.get("categories"))
    if cats is None:
        return 400, {"ok": False, "error": "invalid_categories", "reason": cerr}
    denied = _require_confirmed_import(
        base_dir,
        target=confirm_target_for(root, cats),
        confirmed=(data.get("confirmed") is True),
        approval_token=approval_token,
        confirmation_store=confirmation_store,
        permission_broker=permission_broker,
    )
    if denied is not None:
        return denied

    scan = _scan_import(root, cats)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest_root = Path(base_dir) / "imports" / "old-os"
    dest = dest_root / f"{stamp}-{_safe_dest_name(root)}"
    n = 1
    while dest.exists():
        dest = dest_root / f"{stamp}-{_safe_dest_name(root)}-{n}"
        n += 1
    dest.mkdir(parents=True, exist_ok=False)
    copied, copied_bytes, created, copy_skipped = _copy_scanned(root, scan["files"], dest)

    bookmarks_imported = 0
    if "bookmarks" in cats:
        entries = []
        for base in [root] + [Path(h) for h in scan["homes"] if Path(h) != root]:
            try:
                entries.extend(collect_bookmarks(base))
            except (OSError, ValueError):
                continue
        if entries:
            bm_dest = dest / "bookmarks" / "Imported_Bookmarks.html"
            export_bookmarks_html(entries, bm_dest)
            bookmarks_imported = len(entries)
            created.append(str(bm_dest))

    skipped = scan["skipped"] + copy_skipped
    receipt = {
        "id": dest.name,
        "at": datetime.now(timezone.utc).isoformat(),
        "source_root": str(root),
        "destination": str(dest),
        "categories": cats,
        "copied_count": copied,
        "copied_bytes": copied_bytes,
        "bookmarks_imported": bookmarks_imported,
        "skipped_sensitive_count": len(skipped),
        "copy_only": True,
        "created_files": created,
    }
    record_import_receipt(receipt, base_dir)
    public = {k: v for k, v in receipt.items() if k != "created_files"}
    return 200, {
        "ok": True,
        "copy_only": True,
        "source_untouched": True,
        "receipt": public,
        "destination": str(dest),
        "copied_count": copied,
        "copied_bytes": copied_bytes,
        "bookmarks_imported": bookmarks_imported,
        "skipped_sensitive": skipped[:_MAX_SKIPPED_REPORTED],
        "skipped_sensitive_count": len(skipped),
        "message": (
            f"Copied {copied} file(s) and {bookmarks_imported} bookmark(s) into {dest}. "
            f"Skipped {len(skipped)} sensitive or symlink item(s). The source folder was left untouched."
        ),
    }


# ------------------------------------------------------------------ comfort


def _preset_path(base_dir: Path) -> Path:
    return Path(base_dir) / "comfort_preset.json"


def read_comfort_preset(base_dir: Path) -> str:
    p = _preset_path(base_dir)
    if p.is_file():
        try:
            val = json.loads(p.read_text(encoding="utf-8")).get("preset")
            if val in COMFORT_PRESETS:
                return str(val)
        except (OSError, ValueError, AttributeError):
            pass
    return "balanced"


def _quick_cmd(cmd: list[str], timeout: float = 3.0) -> str:
    if not shutil.which(cmd[0]):
        return ""
    try:
        p = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
        return p.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""


def hardware_autopilot_summary() -> dict[str, Any]:
    """Fast, read-only, root-free hardware summary (bounded timeouts, no scanners)."""
    from sios.hw_autopilot.inventory import parse_lspci, parse_lsusb
    from sios.hw_autopilot.probe import detect_driver_gaps

    lspci_txt = _quick_cmd(["lspci", "-nnk"])
    lsusb_txt = _quick_cmd(["lsusb"])
    pci = parse_lspci(lspci_txt)
    usb = parse_lsusb(lsusb_txt)
    gaps: list[dict[str, Any]] = []
    try:
        from sios.hw_autopilot.probe import HardwareSnapshot

        snap = HardwareSnapshot(lspci_nnk=lspci_txt, lsusb=lsusb_txt)
        gaps = [
            {"category": g.category, "device": g.device, "severity": g.severity}
            for g in detect_driver_gaps(snap)
        ]
    except (ImportError, OSError, ValueError, TypeError, AttributeError):
        gaps = []
    gpus = [d.description for d in pci if "vga" in d.device_class.lower() or "3d" in d.device_class.lower()
            or "display" in d.device_class.lower()]
    unclaimed = [d.description for d in pci if not d.kernel_driver and d.kernel_modules]
    vm = ""
    try:
        vm = Path("/sys/class/dmi/id/product_name").read_text(encoding="utf-8", errors="ignore").strip()[:60]
    except OSError:
        vm = ""
    return {
        "available": bool(lspci_txt or lsusb_txt or Path("/sys/bus").is_dir()),
        "pci_devices": len(pci),
        "usb_devices": len(usb),
        "gpus": gpus[:4],
        "devices_without_driver": unclaimed[:6],
        "driver_gaps": gaps[:6],
        "driver_gap_count": len(gaps),
        "platform": vm or None,
        "read_only": True,
        "summary": (
            f"{len(pci)} PCI device(s), {len(usb)} USB device(s)"
            + (f", GPU: {gpus[0]}" if gpus else "")
            + (f", {len(gaps)} driver gap(s)" if gaps else ", no driver gaps detected")
        ),
    }


def _comfort_snapshot(base_dir: Path) -> dict[str, Any]:
    from sios.comfort import budget as budget_mod
    from sios.comfort.sensors import sample

    reading = sample()
    preset = read_comfort_preset(base_dir)
    b = budget_mod.compute(reading, _PRESET_TO_MODE[preset])
    total = float(reading.mem_total_mb or 0.0)
    avail = float(reading.mem_available_mb or 0.0)
    used = max(0.0, total - avail) if total else 0.0
    try:
        du = shutil.disk_usage(str(base_dir if Path(base_dir).is_dir() else "/"))
        disk = {"total_bytes": du.total, "free_bytes": du.free, "used_bytes": du.used}
    except OSError:
        disk = {"total_bytes": None, "free_bytes": None, "used_bytes": None}
    sensors = {
        "cpu_percent": round(float(reading.cpu_busy) * 100.0, 1),
        "cpu_load_1m": round(float(reading.load1), 2),
        "cpu_cores": int(reading.cores or 1),
        "ram_total_mb": round(total, 1) if total else None,
        "ram_used_mb": round(used, 1) if total else None,
        "ram_available_mb": round(avail, 1) if total else None,
        "ram_used_percent": round(used / total * 100.0, 1) if total else None,
        "ram_pressure": reading.psi_memory,
        "disk": disk,
        "temperature_c": reading.temperature_c,
        "on_battery": reading.on_battery,
        "battery_percent": reading.battery_percent,
    }
    return {
        "ok": True,
        "sensors": sensors,
        "preset": preset,
        "presets": list(COMFORT_PRESETS),
        "budget": {
            "preset": preset,
            "mode": b.mode,
            "cores": b.cores,
            "ai_cores": b.ai_cores,
            "reserved_cores": b.reserved_cores,
            "background_allowed": b.background_allowed,
            "background_slots": b.background_slots,
            "memory_tight": b.memory_tight,
            "reasons": list(b.reasons),
            "description": budget_mod.describe(b),
        },
        "hardware_autopilot": hardware_autopilot_summary(),
    }


def get_comfort_live(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """GET /api/comfort/live — read-only live comfort snapshot."""
    return 200, _comfort_snapshot(base_dir)


def set_comfort_budget(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """POST /api/comfort/budget — validate and atomically persist the preset."""
    raw = data.get("preset")
    if not isinstance(raw, str) or raw.strip().lower() not in COMFORT_PRESETS:
        return 400, {
            "ok": False,
            "error": "invalid_preset",
            "reason": "preset must be one of: eco, balanced, full",
            "presets": list(COMFORT_PRESETS),
        }
    preset = raw.strip().lower()
    _atomic_write_json(_preset_path(base_dir), {"preset": preset})
    snap = _comfort_snapshot(base_dir)
    snap["saved"] = True
    return 200, snap
