"""Optional Old-OS Import & Calm First-Boot Migration Assistant (ADR 0148).

Design invariants:
- ALWAYS optional and skippable in one click; never mandatory, never nags.
- Strictly read-only on the source OS (zero writes, zero deletions, zero sudo).
- Hard secret, credential, browser cookie, and symlink exclusion using
  sios.security.guard.is_secret_path() plus explicit browser/vault blocklists.
- Preview-first: plan_optional_import() never copies files; execute_safe_import()
  is fail-closed and refuses unless confirm=True, re-checking exclusions at copy time.
- Collision-safe copy (name (2).ext, never overwrites existing files) and 1-click undo
  that removes only the imported copies while leaving the source OS untouched.
- Local-only persistence in SIOS_HOME/old_os_migration.json (0o600 permissions,
  atomic tempfile + os.replace, bounded to max 20 plans/imports and 20 undo records).
"""

from __future__ import annotations

import datetime as _dt
import fnmatch
import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any, Sequence
import uuid

from sios.config import sios_home as default_sios_home
from sios.security.guard import is_secret_path

SCHEMA_VERSION = 1
STORE_FILENAME = "old_os_migration.json"
MAX_PLANS = 20
MAX_IMPORTS = 20
MAX_UNDO_RECORDS = 20
MAX_PLAN_FILE_ENTRIES = 5000
DEFAULT_MAX_FILE_MB = 250.0
SAFE_CATEGORIES: tuple[str, ...] = (
    "Documents",
    "Pictures",
    "Music",
    "Videos",
    "Desktop",
    "Downloads",
    "Bookmarks",
)

_STANDARD_MOUNT_PARENTS: tuple[Path, ...] = (
    Path("/media"),
    Path("/mnt"),
    Path("/run/media"),
)

_SKIP_USER_DIRS: frozenset[str] = frozenset(
    {
        "public",
        "default",
        "default user",
        "all users",
        "shared",
        "lost+found",
        "guest",
    }
)

_EXCLUDED_EXACT_NAMES: frozenset[str] = frozenset(
    {
        "login data",
        "login data for account",
        "login data-journal",
        "cookies",
        "cookies-journal",
        "cookies.sqlite",
        "cookies.sqlite-wal",
        "cookies.sqlite-shm",
        "key4.db",
        "key3.db",
        "logins.json",
        "logins-backup.json",
        "signons.sqlite",
        "web data",
        "web data-journal",
        "local state",
        "cert9.db",
        "pkcs11.txt",
        "credentials",
        "credentials.json",
        ".netrc",
        "netrc",
        ".bash_history",
        ".zsh_history",
        "shadow",
        "gshadow",
        "sam",
        "ntds.dit",
    }
)

_EXCLUDED_GLOBS: tuple[str, ...] = (
    "*.keychain",
    "*.keychain-db",
    "*.keychain*",
    "*.kdbx",
    "*.kdb",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.gpg",
    ".env",
    ".env.*",
    "*password*",
    "*secret*",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    "id_dsa*",
)

_EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".ssh",
        ".gnupg",
        ".aws",
        ".kube",
        ".docker",
        ".password-store",
        "keychains",
    }
)

_SAFE_BOOKMARK_NAMES: frozenset[str] = frozenset(
    {
        "bookmarks",
        "bookmarks.html",
        "bookmarks.htm",
        "bookmarks.json",
        "bookmarks.bak",
    }
)


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _resolve_sios_home(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home).expanduser().resolve()
    return default_sios_home().resolve()


def _store_path(sios_home: Path | str | None = None) -> Path:
    return _resolve_sios_home(sios_home) / STORE_FILENAME


def _default_state() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "optional": True,
        "skippable": True,
        "skipped": False,
        "skipped_at": None,
        "plans": [],
        "imports": [],
        "undo_history": [],
        "updated_at": _utc_now(),
    }


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _load_state(sios_home: Path | str | None = None) -> dict[str, Any]:
    path = _store_path(sios_home)
    if not path.is_file():
        return _default_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _default_state()
    if not isinstance(raw, dict):
        return _default_state()
    state = _default_state()
    state["skipped"] = bool(raw.get("skipped", False))
    state["skipped_at"] = raw.get("skipped_at") if isinstance(raw.get("skipped_at"), str) else None
    plans = raw.get("plans")
    state["plans"] = [p for p in plans if isinstance(p, dict)][-MAX_PLANS:] if isinstance(plans, list) else []
    imports = raw.get("imports")
    state["imports"] = [i for i in imports if isinstance(i, dict)][-MAX_IMPORTS:] if isinstance(imports, list) else []
    undo = raw.get("undo_history")
    state["undo_history"] = [u for u in undo if isinstance(u, dict)][-MAX_UNDO_RECORDS:] if isinstance(undo, list) else []
    if isinstance(raw.get("updated_at"), str):
        state["updated_at"] = raw["updated_at"]
    return state


def _save_state(state: dict[str, Any], sios_home: Path | str | None = None) -> None:
    state["schema_version"] = SCHEMA_VERSION
    state["optional"] = True
    state["skippable"] = True
    state["plans"] = list(state.get("plans") or [])[-MAX_PLANS:]
    state["imports"] = list(state.get("imports") or [])[-MAX_IMPORTS:]
    state["undo_history"] = list(state.get("undo_history") or [])[-MAX_UNDO_RECORDS:]
    state["updated_at"] = _utc_now()
    _atomic_write_json(_store_path(sios_home), state)


def _is_excluded_migration_file(
    path: Path | str,
    source_root: Path | str | None = None,
) -> tuple[bool, str]:
    """Return (True, reason) if a file must NEVER be imported."""
    p = Path(path)
    try:
        if p.is_symlink():
            return True, "Blocked symlink (symlinks are never followed during migration)"
    except OSError:
        return True, "Blocked unreadable path"

    if source_root is not None:
        root_p = Path(source_root)
        try:
            root_real = root_p.resolve(strict=True)
            cur = p.parent
            root_abs = Path(os.path.abspath(str(root_p)))
            while True:
                if cur.is_symlink():
                    return True, "Blocked symlinked parent directory"
                if Path(os.path.abspath(str(cur))) == root_abs or cur == cur.parent:
                    break
                cur = cur.parent
            resolved = p.resolve(strict=False)
            resolved.relative_to(root_real)
        except (OSError, ValueError):
            return True, "Blocked path outside source root"

    low_name = p.name.lower()
    if low_name in _EXCLUDED_EXACT_NAMES:
        return True, f"Blocked browser credential or sensitive file: {p.name}"

    for pat in _EXCLUDED_GLOBS:
        if fnmatch.fnmatch(low_name, pat):
            return True, f"Blocked sensitive filename pattern ({pat}): {p.name}"

    for part in p.parts[:-1]:
        if part.lower() in _EXCLUDED_DIR_NAMES:
            return True, f"Blocked sensitive directory: {part}"

    blocked, why = is_secret_path(p)
    if blocked:
        return True, why

    return False, "ok"


def _safe_is_dir(path: Path) -> bool:
    try:
        return not path.is_symlink() and path.is_dir()
    except OSError:
        return False


def _safe_is_file(path: Path) -> bool:
    try:
        return not path.is_symlink() and path.is_file()
    except OSError:
        return False


def _classify_os_root(root: Path) -> str:
    has_users = _safe_is_dir(root / "Users")
    has_windows = _safe_is_dir(root / "Windows")
    has_apps = _safe_is_dir(root / "Applications")
    has_library = _safe_is_dir(root / "Library") or _safe_is_dir(root / "System" / "Library")
    has_home = _safe_is_dir(root / "home")
    has_etc = _safe_is_dir(root / "etc")

    if has_users and (has_apps or has_library):
        return "macOS"
    if has_windows or has_users:
        return "Windows"
    if has_home and has_etc:
        return "Linux"
    return "External Drive"


def _list_safe_subdirs(parent: Path) -> list[Path]:
    out: list[Path] = []
    try:
        entries = sorted(parent.iterdir(), key=lambda x: x.name.lower())
    except OSError:
        return out
    for entry in entries:
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
        except OSError:
            continue
        out.append(entry)
    return out


def _pick_user_profile_dir(root: Path, os_type: str) -> Path:
    if os_type in {"Windows", "macOS"} and (root / "Users").is_dir():
        for cand in _list_safe_subdirs(root / "Users"):
            if cand.name.lower() not in _SKIP_USER_DIRS:
                return cand
    if os_type == "Linux" and (root / "home").is_dir():
        for cand in _list_safe_subdirs(root / "home"):
            if cand.name.lower() not in _SKIP_USER_DIRS:
                return cand
    return root


def _category_paths_for_profile(profile_dir: Path, os_type: str) -> dict[str, list[Path]]:
    """Map safe category names to existing directories or safe bookmark files."""
    mapping: dict[str, list[Path]] = {}
    for cat in SAFE_CATEGORIES:
        if cat == "Bookmarks":
            bm_paths: list[Path] = []
            bm_dir = profile_dir / "Bookmarks"
            if bm_dir.is_dir() and not bm_dir.is_symlink():
                bm_paths.append(bm_dir)
            for fname in ("bookmarks.html", "bookmarks.json", "Bookmarks"):
                cand = profile_dir / fname
                if cand.is_file() and not cand.is_symlink():
                    bm_paths.append(cand)
            browser_bm_rels = (
                "AppData/Local/Google/Chrome/User Data/Default/Bookmarks",
                "AppData/Local/Microsoft/Edge/User Data/Default/Bookmarks",
                "Library/Application Support/Google/Chrome/Default/Bookmarks",
                ".config/google-chrome/Default/Bookmarks",
                ".config/chromium/Default/Bookmarks",
            )
            for rel in browser_bm_rels:
                cand = profile_dir / rel
                if cand.is_file() and not cand.is_symlink():
                    bm_paths.append(cand)
            if bm_paths:
                mapping["Bookmarks"] = bm_paths
            continue

        direct = profile_dir / cat
        if direct.is_dir() and not direct.is_symlink():
            mapping[cat] = [direct]
            continue
        low_cat = cat.lower()
        for sub in _list_safe_subdirs(profile_dir):
            if sub.name.lower() == low_cat:
                mapping[cat] = [sub]
                break
        if cat == "Videos" and "Videos" not in mapping:
            movies = profile_dir / "Movies"
            if movies.is_dir() and not movies.is_symlink():
                mapping["Videos"] = [movies]
    return mapping


def _discover_mount_candidates() -> list[Path]:
    found: list[Path] = []
    seen: set[str] = set()
    for base in _STANDARD_MOUNT_PARENTS:
        if not base.is_dir() or base.is_symlink():
            continue
        for child in _list_safe_subdirs(base):
            sub_children = _list_safe_subdirs(child)
            if base in {Path("/run/media"), Path("/media")} and sub_children and not (
                _safe_is_dir(child / "Users")
                or _safe_is_dir(child / "Windows")
                or _safe_is_dir(child / "home")
                or _safe_is_dir(child / "Documents")
            ):
                for vol in sub_children:
                    key = str(vol.resolve())
                    if key not in seen:
                        seen.add(key)
                        found.append(vol)
            else:
                key = str(child.resolve())
                if key not in seen:
                    seen.add(key)
                    found.append(child)
    return found


def _inspect_source_root(root: Path) -> dict[str, Any] | None:
    try:
        if root.is_symlink() or not root.is_dir():
            return None
        if not os.access(root, os.R_OK | os.X_OK):
            return None
        resolved = root.resolve(strict=True)
    except OSError:
        return None
    os_type = _classify_os_root(resolved)
    profile_dir = _pick_user_profile_dir(resolved, os_type)
    cat_map = _category_paths_for_profile(profile_dir, os_type)
    available_categories = [c for c in SAFE_CATEGORIES if c in cat_map]
    return {
        "source_root": str(resolved),
        "label": f"{os_type} ({resolved.name or str(resolved)})",
        "os_type": os_type,
        "profile_dir": str(profile_dir),
        "available_categories": available_categories,
        "category_count": len(available_categories),
        "source_readonly": True,
    }


def detect_old_os_sources(
    extra_roots: Sequence[str | Path] | None = None,
) -> dict[str, Any]:
    """Scan standard mount directories (zero sudo) plus optional extra_roots."""
    candidates: list[Path] = []
    seen: set[str] = set()

    if extra_roots:
        for raw in extra_roots:
            p = Path(raw).expanduser()
            key = str(p)
            if key not in seen:
                seen.add(key)
                candidates.append(p)

    for mount_cand in _discover_mount_candidates():
        key = str(mount_cand)
        if key not in seen:
            seen.add(key)
            candidates.append(mount_cand)

    sources: list[dict[str, Any]] = []
    seen_resolved: set[str] = set()
    for cand in candidates:
        info = _inspect_source_root(cand)
        if info is None:
            continue
        if info["source_root"] in seen_resolved:
            continue
        seen_resolved.add(info["source_root"])
        sources.append(info)

    if sources:
        msg = (
            f"Found {len(sources)} optional drive or old-OS folder(s) you can preview. "
            "Nothing is copied unless you ask, and you can skip this anytime."
        )
    else:
        msg = (
            "No other OS drives detected right now. You can start fresh immediately, "
            "or enter a folder path later if you plug in an old drive."
        )

    return {
        "ok": True,
        "optional": True,
        "skippable": True,
        "source_readonly": True,
        "sources": sources,
        "source_count": len(sources),
        "message": msg,
    }


def _scan_category_entries(
    category: str,
    targets: Sequence[Path],
    source_root: Path,
    max_file_bytes: int,
    safe_files: list[dict[str, Any]],
) -> tuple[int, int, int, int]:
    """Return (safe_count, safe_bytes, excluded_secret_count, skipped_large_count)."""
    safe_count = 0
    safe_bytes = 0
    excluded_count = 0
    skipped_large = 0

    def _consider_file(fpath: Path, rel_base: Path) -> None:
        nonlocal safe_count, safe_bytes, excluded_count, skipped_large
        excluded, _why = _is_excluded_migration_file(fpath, source_root)
        if excluded:
            excluded_count += 1
            return
        if category == "Bookmarks" and fpath.name.lower() not in _SAFE_BOOKMARK_NAMES:
            excluded_count += 1
            return
        try:
            st = fpath.lstat()
        except OSError:
            excluded_count += 1
            return
        if not os.path.isfile(fpath) or fpath.is_symlink():
            excluded_count += 1
            return
        size = int(st.st_size)
        if size > max_file_bytes:
            skipped_large += 1
            return
        try:
            rel_sub = str(fpath.relative_to(rel_base))
        except ValueError:
            rel_sub = fpath.name
        safe_count += 1
        safe_bytes += size
        if len(safe_files) < MAX_PLAN_FILE_ENTRIES:
            safe_files.append(
                {
                    "category": category,
                    "source_path": str(fpath),
                    "rel_path": rel_sub,
                    "size_bytes": size,
                }
            )

    for target in targets:
        try:
            if target.is_symlink():
                excluded_count += 1
                continue
        except OSError:
            excluded_count += 1
            continue

        if target.is_file():
            _consider_file(target, target.parent)
            continue

        if target.is_dir():
            for dirpath, dirnames, filenames in os.walk(target, topdown=True, followlinks=False):
                cur_dir = Path(dirpath)
                kept_dirs: list[str] = []
                for dname in sorted(dirnames):
                    dpath = cur_dir / dname
                    if dpath.is_symlink() or dname.lower() in _EXCLUDED_DIR_NAMES:
                        excluded_count += 1
                        continue
                    kept_dirs.append(dname)
                dirnames[:] = kept_dirs

                for fname in sorted(filenames):
                    _consider_file(cur_dir / fname, target)

    return safe_count, safe_bytes, excluded_count, skipped_large


def _free_disk_mb_for_dest(dest_folder: Path) -> float:
    probe = dest_folder
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
        return round(usage.free / (1024.0 * 1024.0), 2)
    except OSError:
        return 0.0


def plan_optional_import(
    source_root: Path | str,
    categories: Sequence[str] | None = None,
    dest_root: Path | str | None = None,
    max_file_mb: float = DEFAULT_MAX_FILE_MB,
    *,
    save: bool = True,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Build a calm, preview-only import plan without copying or modifying anything."""
    raw_src = Path(source_root).expanduser()
    try:
        if raw_src.is_symlink() or not raw_src.is_dir():
            return {
                "ok": False,
                "preview_only": True,
                "optional": True,
                "skippable": True,
                "source_readonly": True,
                "message": "That source folder was not found or cannot be read safely.",
            }
        resolved_src = raw_src.resolve(strict=True)
    except OSError:
        return {
            "ok": False,
            "preview_only": True,
            "optional": True,
            "skippable": True,
            "source_readonly": True,
            "message": "Could not inspect that source folder.",
        }

    os_type = _classify_os_root(resolved_src)
    profile_dir = _pick_user_profile_dir(resolved_src, os_type)
    cat_map = _category_paths_for_profile(profile_dir, os_type)

    if categories is not None:
        wanted_low = {str(c).strip().lower() for c in categories if str(c).strip()}
        selected_cats = [c for c in SAFE_CATEGORIES if c.lower() in wanted_low and c in cat_map]
    else:
        selected_cats = [c for c in SAFE_CATEGORIES if c in cat_map]

    max_bytes = max(1, int(float(max_file_mb) * 1024 * 1024))
    safe_files: list[dict[str, Any]] = []
    per_category: dict[str, dict[str, Any]] = {}
    total_safe_files = 0
    total_bytes = 0
    excluded_secret_count = 0
    skipped_large_count = 0

    for cat in selected_cats:
        c_count, c_bytes, c_excl, c_large = _scan_category_entries(
            cat,
            cat_map[cat],
            resolved_src,
            max_bytes,
            safe_files,
        )
        per_category[cat] = {
            "file_count": c_count,
            "total_bytes": c_bytes,
            "total_mb": round(c_bytes / (1024.0 * 1024.0), 2),
        }
        total_safe_files += c_count
        total_bytes += c_bytes
        excluded_secret_count += c_excl
        skipped_large_count += c_large

    try:
        for entry in sorted(profile_dir.iterdir(), key=lambda x: x.name.lower()):
            if entry.is_symlink():
                excluded_secret_count += 1
            elif entry.is_file():
                excl, _ = _is_excluded_migration_file(entry, resolved_src)
                if excl:
                    excluded_secret_count += 1
            elif entry.is_dir() and entry.name.lower() in _EXCLUDED_DIR_NAMES:
                excluded_secret_count += 1
    except OSError:
        pass

    base_dest = Path(dest_root).expanduser().resolve() if dest_root is not None else Path.home().resolve()
    dest_folder = base_dest / f"Imported from {os_type}"
    total_mb = round(total_bytes / (1024.0 * 1024.0), 2)
    free_disk_mb = _free_disk_mb_for_dest(dest_folder)
    disk_ok = free_disk_mb >= round(total_mb * 1.1 + 50.0, 2)

    plan_id = f"mig-{uuid.uuid4().hex[:8]}"
    created_at = _utc_now()
    rollback_note = (
        "Your old OS stays strictly read-only and untouched. Every imported file is copied into "
        f"'{dest_folder}' with collision-safe names and can be removed in one click from Rewind Hub."
    )
    summary = (
        f"Preview ready for {os_type}: {total_safe_files} safe file(s) ({total_mb:.2f} MB) across "
        f"{len(selected_cats)} category(ies). {excluded_secret_count} secret, credential, or symlink "
        "item(s) were automatically excluded. Nothing has been copied yet."
    )

    plan_record: dict[str, Any] = {
        "ok": True,
        "plan_id": plan_id,
        "preview_only": True,
        "optional": True,
        "skippable": True,
        "source_readonly": True,
        "os_type": os_type,
        "source_root": str(resolved_src),
        "profile_dir": str(profile_dir),
        "dest_folder": str(dest_folder),
        "categories": selected_cats,
        "per_category": per_category,
        "total_safe_files": total_safe_files,
        "total_bytes": total_bytes,
        "total_mb": total_mb,
        "excluded_secret_count": excluded_secret_count,
        "skipped_large_count": skipped_large_count,
        "free_disk_mb": free_disk_mb,
        "disk_ok": disk_ok,
        "rollback_note": rollback_note,
        "summary": summary,
        "created_at": created_at,
        "planned_files": safe_files,
    }

    if save:
        state = _load_state(sios_home)
        state["plans"].append(plan_record)
        _save_state(state, sios_home)

    public_plan = dict(plan_record)
    public_plan["planned_file_count"] = len(safe_files)
    return public_plan


def _collision_safe_dest(dest: Path) -> Path:
    """Return a non-colliding destination path using name (2).ext numbering."""
    if not dest.exists() and not dest.is_symlink():
        return dest
    stem = dest.stem
    suffix = dest.suffix
    parent = dest.parent
    idx = 2
    while True:
        cand = parent / f"{stem} ({idx}){suffix}"
        if not cand.exists() and not cand.is_symlink():
            return cand
        idx += 1


def execute_safe_import(
    plan_id: str,
    confirm: bool = False,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Copy ONLY the allowlisted non-secret files from a saved plan (fail-closed)."""
    if confirm is not True:
        return {
            "ok": False,
            "executed": False,
            "requires_confirm": True,
            "plan_id": str(plan_id),
            "source_readonly": True,
            "message": (
                "Import is preview-only until confirmed. Pass confirm=True to copy the selected "
                "non-secret files. Your old OS has not been touched."
            ),
        }

    state = _load_state(sios_home)
    plan = next((p for p in reversed(state["plans"]) if p.get("plan_id") == plan_id), None)
    if plan is None:
        return {
            "ok": False,
            "executed": False,
            "plan_id": str(plan_id),
            "message": f"Import plan '{plan_id}' was not found. Create a fresh preview plan first.",
        }

    source_root = Path(str(plan.get("source_root") or ""))
    if source_root.is_symlink() or not source_root.is_dir():
        return {
            "ok": False,
            "executed": False,
            "plan_id": plan_id,
            "message": "The source drive or folder is no longer available.",
        }

    dest_folder = Path(str(plan.get("dest_folder") or ""))
    planned_files = plan.get("planned_files")
    if not isinstance(planned_files, list):
        planned_files = []

    copied_files: list[str] = []
    excluded_at_copy = 0
    total_copied_bytes = 0

    for item in planned_files:
        if not isinstance(item, dict):
            continue
        src_path = Path(str(item.get("source_path") or ""))
        category = str(item.get("category") or "Documents")
        rel_path = str(item.get("rel_path") or src_path.name)

        excluded, _why = _is_excluded_migration_file(src_path, source_root)
        if excluded or src_path.is_symlink() or not src_path.is_file():
            excluded_at_copy += 1
            continue

        safe_rel = Path(*[part for part in Path(rel_path).parts if part not in {"", ".", ".."}])
        if not safe_rel.parts:
            safe_rel = Path(src_path.name)
        target_path = _collision_safe_dest(dest_folder / category / safe_rel)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_path, target_path)
        copied_files.append(str(target_path))
        try:
            total_copied_bytes += int(target_path.stat().st_size)
        except OSError:
            pass

    undo_id = f"mig-undo-{uuid.uuid4().hex[:8]}"
    now = _utc_now()
    summary = (
        f"Imported {len(copied_files)} safe file(s) from {plan.get('os_type', 'Old OS')} "
        f"into {dest_folder}"
    )

    import_record = {
        "import_id": f"imp-{uuid.uuid4().hex[:8]}",
        "plan_id": plan_id,
        "undo_id": undo_id,
        "os_type": plan.get("os_type", "External Drive"),
        "source_root": str(source_root),
        "dest_folder": str(dest_folder),
        "copied_count": len(copied_files),
        "total_copied_bytes": total_copied_bytes,
        "excluded_secret_count": int(plan.get("excluded_secret_count", 0)) + excluded_at_copy,
        "timestamp": now,
    }
    undo_record = {
        "undo_id": undo_id,
        "action": "safe_import",
        "plan_id": plan_id,
        "dest_folder": str(dest_folder),
        "copied_files": copied_files,
        "summary": summary,
        "timestamp": now,
        "undone": False,
        "undone_at": None,
    }

    state["imports"].append(import_record)
    state["undo_history"].append(undo_record)
    state["skipped"] = False
    _save_state(state, sios_home)

    try:
        from sios.importer.state import record_import_receipt

        record_import_receipt(
            {
                "id": import_record["import_id"],
                "plan_id": plan_id,
                "undo_id": undo_id,
                "source": str(source_root),
                "destination": str(dest_folder),
                "os_label": str(plan.get("os_type") or "Old OS"),
                "copied_count": len(copied_files),
                "bytes_copied": total_copied_bytes,
                "excluded_secret_count": import_record["excluded_secret_count"],
                "timestamp": now,
                "summary": summary,
            },
            base_dir=Path(sios_home) if sios_home is not None else None,
        )
    except Exception:
        pass
    try:
        from sios.core.continuity_engine import record_activity_safe

        record_activity_safe(
            "file",
            summary,
            target=str(dest_folder),
            intent="old_os_migration_import",
            sios_home=sios_home,
        )
    except Exception:
        pass

    return {
        "ok": True,
        "executed": True,
        "plan_id": plan_id,
        "undo_id": undo_id,
        "dest_folder": str(dest_folder),
        "copied_count": len(copied_files),
        "copied_files": copied_files,
        "total_copied_bytes": total_copied_bytes,
        "excluded_secret_count": import_record["excluded_secret_count"],
        "source_readonly": True,
        "message": (
            f"Copied {len(copied_files)} safe file(s) into '{dest_folder}'. "
            "Your old OS was never modified, and you can undo this copy in one click."
        ),
    }


def _prune_empty_dirs(root_dir: Path) -> None:
    if not root_dir.is_dir():
        return
    for dirpath, _dirnames, _filenames in os.walk(root_dir, topdown=False, followlinks=False):
        cur = Path(dirpath)
        try:
            if not any(cur.iterdir()):
                cur.rmdir()
        except OSError:
            pass


def undo_old_os_migration_action(
    undo_id: str,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Undo a migration action cleanly, leaving the old OS and unrelated files untouched."""
    state = _load_state(sios_home)
    target = next((u for u in reversed(state["undo_history"]) if u.get("undo_id") == undo_id), None)
    if target is None:
        return {
            "ok": False,
            "undo_id": str(undo_id),
            "message": f"Migration undo record '{undo_id}' was not found.",
        }
    if target.get("undone"):
        return {
            "ok": True,
            "already_undone": True,
            "undo_id": undo_id,
            "message": "That migration action was already undone.",
        }

    action = str(target.get("action") or "safe_import")
    if action == "skip_migration":
        state["skipped"] = False
        state["skipped_at"] = None
        target["undone"] = True
        target["undone_at"] = _utc_now()
        _save_state(state, sios_home)
        return {
            "ok": True,
            "undo_id": undo_id,
            "restored": True,
            "message": "Un-skipped optional old-OS migration. You can preview an import anytime.",
        }

    dest_folder = Path(str(target.get("dest_folder") or "")).resolve()
    copied_files = target.get("copied_files") if isinstance(target.get("copied_files"), list) else []
    removed_count = 0

    for raw_path in copied_files:
        p = Path(str(raw_path))
        try:
            resolved = p.resolve(strict=False)
            resolved.relative_to(dest_folder)
        except (OSError, ValueError):
            continue
        try:
            if p.is_file() and not p.is_symlink():
                p.unlink()
                removed_count += 1
        except OSError:
            pass

    _prune_empty_dirs(dest_folder)
    target["undone"] = True
    target["undone_at"] = _utc_now()
    _save_state(state, sios_home)

    return {
        "ok": True,
        "undo_id": undo_id,
        "removed_count": removed_count,
        "source_readonly": True,
        "message": (
            f"Removed {removed_count} imported copy(ies) cleanly. "
            "Your old OS and any other files were left untouched."
        ),
    }


def skip_migration(*, sios_home: Path | str | None = None) -> dict[str, Any]:
    """Mark optional old-OS import as skipped in one click (never nags)."""
    state = _load_state(sios_home)
    now = _utc_now()
    undo_id = f"mig-skip-{uuid.uuid4().hex[:8]}"
    state["skipped"] = True
    state["skipped_at"] = now
    state["undo_history"].append(
        {
            "undo_id": undo_id,
            "action": "skip_migration",
            "summary": "Skipped optional old-OS import",
            "timestamp": now,
            "undone": False,
            "undone_at": None,
        }
    )
    _save_state(state, sios_home)
    return {
        "ok": True,
        "optional": True,
        "skippable": True,
        "skipped": True,
        "skipped_at": now,
        "undo_id": undo_id,
        "message": (
            "Skipped optional old-OS import. You can start fresh right away, "
            "or preview an import anytime later from Backup & Phone."
        ),
    }


def get_migration_status(
    *,
    extra_roots: Sequence[str | Path] | None = None,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Return calm optional migration status plus any detected read-only sources."""
    state = _load_state(sios_home)
    scan = detect_old_os_sources(extra_roots=extra_roots)
    plans_summary = [
        {
            "plan_id": p.get("plan_id"),
            "os_type": p.get("os_type"),
            "source_root": p.get("source_root"),
            "dest_folder": p.get("dest_folder"),
            "total_safe_files": p.get("total_safe_files", 0),
            "total_mb": p.get("total_mb", 0.0),
            "excluded_secret_count": p.get("excluded_secret_count", 0),
            "disk_ok": p.get("disk_ok", True),
            "created_at": p.get("created_at"),
        }
        for p in state["plans"]
    ]
    if state["skipped"]:
        summary = "Optional old-OS import is skipped. You can preview an import anytime from Backup & Phone."
    elif state["imports"]:
        last_imp = state["imports"][-1]
        summary = (
            f"Last optional import copied {last_imp.get('copied_count', 0)} safe file(s) from "
            f"{last_imp.get('os_type', 'Old OS')}. Your old OS stayed read-only."
        )
    elif scan["source_count"] > 0:
        summary = (
            f"Optional — skip anytime. Detected {scan['source_count']} drive/OS source(s) ready for a "
            "read-only preview (secrets and browser cookies are always excluded)."
        )
    else:
        summary = (
            "Optional — skip anytime. No old-OS drives detected right now; you can enter a folder path "
            "to preview a safe read-only import whenever you like."
        )

    return {
        "ok": True,
        "optional": True,
        "skippable": True,
        "source_readonly": True,
        "skipped": state["skipped"],
        "skipped_at": state["skipped_at"],
        "sources": scan["sources"],
        "source_count": scan["source_count"],
        "plans": plans_summary,
        "plan_count": len(plans_summary),
        "imports": state["imports"],
        "import_count": len(state["imports"]),
        "undo_count": len(state["undo_history"]),
        "summary": summary,
    }
