"""Everyday tools: files, disk space, packages, system info, web search.

State-changing tools write to the journal (sios.journal) so `sios undo`
can reverse them. Deletions go to a trash folder, never straight to rm.
"""

from __future__ import annotations


class _LazySubprocess:
    """Load subprocess on first attribute access (ADR 0202)."""

    def __getattr__(self, name: str):
        import subprocess as _mod

        return getattr(_mod, name)


subprocess = _LazySubprocess()

import fnmatch
import json
import os
import re
import shutil
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from sios import journal
from sios.protected import agent_may_write

FILE_TYPES: dict[str, tuple[str, ...]] = {
    "Images": (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".svg", ".heic", ".tiff"),
    "Documents": (".pdf", ".doc", ".docx", ".odt", ".txt", ".md", ".rtf", ".xls", ".xlsx", ".ods", ".ppt", ".pptx", ".csv"),
    "Videos": (".mp4", ".mkv", ".avi", ".mov", ".webm", ".wmv", ".flv"),
    "Music": (".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac"),
    "Archives": (".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar"),
    "Programs": (".deb", ".rpm", ".appimage", ".exe", ".msi", ".sh", ".run"),
    "Code": (".py", ".js", ".ts", ".c", ".cpp", ".h", ".java", ".go", ".rs", ".html", ".css", ".json", ".yml", ".yaml"),
}

# Friendly names people use -> Debian package names.
PACKAGE_ALIASES = {
    "vlc": "vlc",
    "vlc media player": "vlc",
    "firefox": "firefox-esr",
    "chrome": "chromium",
    "chromium": "chromium",
    "libreoffice": "libreoffice",
    "gimp": "gimp",
    "vscode": "code",
    "htop": "htop",
    "git": "git",
    "curl": "curl",
    "thunderbird": "thunderbird",
    "audacity": "audacity",
    "obs": "obs-studio",
    "steam": "steam-installer",
    "7zip": "p7zip-full",
    "zip": "zip",
}


def user_home() -> Path:
    """The user's home folder. SIOS_USER_HOME overrides it (used by the bench sandbox)."""
    env = os.environ.get("SIOS_USER_HOME")
    return Path(env).expanduser().resolve() if env else Path.home().resolve()


def resolve_path(raw: str | None, default: str = ".") -> Path:
    text = str(raw or "").strip() or default
    lowered = text.lower().rstrip("/")
    home = user_home()
    special = {
        "downloads": home / "Downloads",
        "my downloads": home / "Downloads",
        "download folder": home / "Downloads",
        "documents": home / "Documents",
        "my documents": home / "Documents",
        "desktop": home / "Desktop",
        "pictures": home / "Pictures",
        "home": home,
        "my home": home,
        "my files": home,
        "~": home,
    }
    if lowered in special:
        return special[lowered].resolve()
    if text.startswith("~/"):
        return (home / text[2:]).resolve()
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve()


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024 or unit == "TB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def _check_write(path: Path) -> str | None:
    allowed, reason = agent_may_write(path)
    if not allowed:
        return f"I will not change that: {reason}."
    resolved = path.resolve()
    if resolved == Path("/etc") or str(resolved).startswith("/etc/"):
        return "I will not change that: it is a system settings file."
    if not os.access(resolved if resolved.exists() else resolved.parent, os.W_OK):
        return f"I will not change {resolved}: you don't have permission to change it."
    try:
        path.resolve().relative_to(journal.trash_root().resolve())
        return "I will not change the undo trash directly."
    except ValueError:
        pass
    return None


# ---------------------------------------------------------------- files


def tool_find_files(args: dict[str, Any]) -> str:
    from sios.security.guard import is_secret_path

    query = str(args.get("query") or args.get("name") or args.get("pattern") or "").strip()
    raw_root = args.get("path")
    if raw_root:
        blocked_raw, why_raw = is_secret_path(str(raw_root))
        if blocked_raw:
            return f"Refused: {why_raw}."
    root = resolve_path(raw_root, default=str(user_home()) if "path" not in args else ".")
    blocked_root, why_root = is_secret_path(root)
    if blocked_root:
        return f"Refused: {why_root}."
    if not query:
        return "What file name should I look for?"
    if not root.is_dir():
        return f"I can't look in {root} because that folder does not exist."
    pattern = query if any(ch in query for ch in "*?[") else f"*{query}*"
    matches: list[Path] = []
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if not d.startswith(".")
            and d not in {"node_modules", "__pycache__"}
            and not is_secret_path(Path(dirpath) / d)[0]
        ]
        for name in filenames + dirnames:
            scanned += 1
            if fnmatch.fnmatch(name.lower(), pattern.lower()):
                cand = Path(dirpath) / name
                if not is_secret_path(cand)[0]:
                    matches.append(cand)
        if scanned > 200_000 or len(matches) >= 200:
            break
    if not matches:
        return f"I couldn't find anything named like '{query}' in {root}."
    matches.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    lines = []
    for p in matches[:20]:
        try:
            size = "folder" if p.is_dir() else human_size(p.stat().st_size)
        except OSError:
            size = "?"
        lines.append(f"- {p} ({size})")
    more = f"\n… and {len(matches) - 20} more" if len(matches) > 20 else ""
    return f"Found {len(matches)} match(es) for '{query}':\n" + "\n".join(lines) + more


def tool_file_info(args: dict[str, Any]) -> str:
    from sios.security.guard import is_secret_path

    raw_p = args.get("path")
    if raw_p:
        blocked_raw, why_raw = is_secret_path(str(raw_p))
        if blocked_raw:
            return f"Refused: {why_raw}."
    path = resolve_path(raw_p)
    blocked_res, why_res = is_secret_path(path)
    if blocked_res:
        return f"Refused: {why_res}."
    if not path.exists():
        return f"{path} does not exist."
    from datetime import datetime

    st = path.stat()
    kind = "folder" if path.is_dir() else "file"
    size = _dir_size(path) if path.is_dir() else st.st_size
    return (
        f"{path} is a {kind}, {human_size(size)}, "
        f"last changed {datetime.fromtimestamp(st.st_mtime).strftime('%d %b %Y %H:%M')}."
    )


def _dir_size(path: Path) -> int:
    total = 0
    if str(path) in {"/proc", "/sys", "/dev", "/run"}:
        return 0
    for dirpath, dirnames, filenames in os.walk(path, onerror=lambda _e: None):
        # Skip kernel file systems and other mounted drives: only this disk counts.
        dirnames[:] = [
            d for d in dirnames
            if os.path.join(dirpath, d) not in {"/proc", "/sys", "/dev", "/run"}
            and not os.path.ismount(os.path.join(dirpath, d))
        ]
        for name in filenames:
            try:
                total += (Path(dirpath) / name).lstat().st_size
            except OSError:
                continue
    return total


def tool_disk_usage(args: dict[str, Any]) -> str:
    from sios.security.guard import is_secret_path

    raw = args.get("path")
    if raw:
        blocked_raw, why_raw = is_secret_path(str(raw))
        if blocked_raw:
            return f"Refused: {why_raw}."
    root = resolve_path(raw, default=str(user_home()))
    blocked_root, why_root = is_secret_path(root)
    if blocked_root:
        return f"Refused: {why_root}."
    if not root.exists():
        return f"{root} does not exist."
    usage = shutil.disk_usage(root if root.is_dir() else root.parent)
    lines = [
        f"Disk: {human_size(usage.used)} used of {human_size(usage.total)} "
        f"({human_size(usage.free)} free)."
    ]
    if root.is_dir():
        sizes: list[tuple[int, Path]] = []
        try:
            children = list(root.iterdir())
        except OSError:
            children = []
        for child in children:
            try:
                if str(child) in {"/proc", "/sys", "/dev", "/run"} or is_secret_path(child)[0]:
                    continue
                size = _dir_size(child) if child.is_dir() and not child.is_symlink() else child.lstat().st_size
            except OSError:
                continue
            sizes.append((size, child))
        sizes.sort(reverse=True)
        if sizes:
            lines.append(f"Biggest items in {root}:")
            for size, child in sizes[:8]:
                lines.append(f"- {child.name}{'/' if child.is_dir() else ''}: {human_size(size)}")
    return "\n".join(lines)


def tool_make_folder(args: dict[str, Any]) -> str:
    path = resolve_path(args.get("path"))
    problem = _check_write(path)
    if problem:
        return problem
    if path.exists():
        return f"{path} already exists."
    # Record which parents are new so undo can remove them.
    created = []
    p = path
    while not p.exists():
        created.append(str(p))
        p = p.parent
    path.mkdir(parents=True)
    journal.record(
        "make_folder",
        f"Created folder {path}",
        {"type": "restore_trash", "items": [], "created": created, "message": "The folder was removed."},
    )
    return f"Created the folder {path}."


def tool_move_file(args: dict[str, Any]) -> str:
    from sios.security.guard import check_user_file_access, is_secret_path

    raw_src = args.get("source") or args.get("src") or args.get("from")
    raw_dst = args.get("destination") or args.get("dst") or args.get("to")
    confirmed = bool(args.get("_confirmed"))
    for raw_p in (raw_src, raw_dst):
        if raw_p:
            ok_raw, _, why_raw = check_user_file_access(str(raw_p), operation="move", confirmed=confirmed)
            if not ok_raw:
                return f"Refused: {why_raw}."
    src = resolve_path(raw_src)
    dst = resolve_path(raw_dst)
    for p in (src, dst):
        ok_p, _, why_p = check_user_file_access(p, operation="move", confirmed=confirmed)
        if not ok_p:
            return f"Refused: {why_p}."
    if not src.exists():
        return f"I can't find {src}."
    if dst.is_dir():
        dst = dst / src.name
    blocked_dst, why_dst = is_secret_path(dst)
    if blocked_dst:
        return f"Refused: {why_dst}."
    for p in (src, dst):
        problem = _check_write(p)
        if problem:
            return problem
    if src == dst:
        return "The source and destination are the same."
    entry_id = journal.new_id()
    items = []
    if dst.exists():
        items.append({"original": str(dst), "trash": str(journal.move_to_trash(dst, entry_id))})
    created_dirs = []
    p = dst.parent
    while not p.exists():
        created_dirs.append(str(p))
        p = p.parent
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    undo: dict[str, Any] = {"type": "move_back", "moves": [{"from": str(src), "to": str(dst)}], "created_dirs": created_dirs}
    if items:
        # Replaced file: after moving back, restore the replaced one.
        undo = {
            "type": "restore_trash",
            "items": items,
            "created": [],
            "message": "",
            "then_move_back": [{"from": str(src), "to": str(dst)}],
        }
    journal.record("move", f"Moved {src.name} to {dst.parent}", undo, entry_id=entry_id)
    return f"Moved {src.name} to {dst}."


def tool_copy_file(args: dict[str, Any]) -> str:
    from sios.security.guard import check_user_file_access, is_secret_path

    raw_src = args.get("source") or args.get("src")
    raw_dst = args.get("destination") or args.get("dst")
    confirmed = bool(args.get("_confirmed"))
    for raw_p in (raw_src, raw_dst):
        if raw_p:
            ok_raw, _, why_raw = check_user_file_access(str(raw_p), operation="copy", confirmed=confirmed)
            if not ok_raw:
                return f"Refused: {why_raw}."
    src = resolve_path(raw_src)
    dst = resolve_path(raw_dst)
    for p in (src, dst):
        ok_p, _, why_p = check_user_file_access(p, operation="copy", confirmed=confirmed)
        if not ok_p:
            return f"Refused: {why_p}."
    if not src.exists():
        return f"I can't find {src}."
    if dst.is_dir():
        dst = dst / src.name
    blocked_dst, why_dst = is_secret_path(dst)
    if blocked_dst:
        return f"Refused: {why_dst}."
    problem = _check_write(dst)
    if problem:
        return problem
    entry_id = journal.new_id()
    items = []
    if dst.exists():
        items.append({"original": str(dst), "trash": str(journal.move_to_trash(dst, entry_id))})
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(src, dst)
    else:
        shutil.copy2(src, dst)
    journal.record(
        "copy",
        f"Copied {src.name} to {dst.parent}",
        {"type": "restore_trash", "items": items, "created": [str(dst)]},
        entry_id=entry_id,
    )
    return f"Copied {src.name} to {dst}."


def tool_delete_file(args: dict[str, Any]) -> str:
    from sios.security.guard import is_secret_path

    raw_p = args.get("path")
    if raw_p:
        blocked_raw, why_raw = is_secret_path(str(raw_p))
        if blocked_raw:
            return f"Refused: {why_raw}."
    path = resolve_path(raw_p)
    blocked_res, why_res = is_secret_path(path)
    if blocked_res:
        return f"Refused: {why_res}."
    if not path.exists():
        return f"I can't find {path}."
    problem = _check_write(path)
    if problem:
        return problem
    if path in {user_home(), Path("/")} or path in user_home().parents:
        return "I will not delete your whole home folder."
    entry_id = journal.new_id()
    trash = journal.move_to_trash(path, entry_id)
    journal.record(
        "delete",
        f"Deleted {path.name} (kept in trash)",
        {"type": "restore_trash", "items": [{"original": str(path), "trash": str(trash)}], "created": []},
        entry_id=entry_id,
    )
    return f"Deleted {path.name}. It is in the SiOS trash, so you can say 'undo' to get it back."


def _category(path: Path) -> str:
    ext = path.suffix.lower()
    for name, exts in FILE_TYPES.items():
        if ext in exts:
            return name
    return "Other"


def tool_organize_folder(args: dict[str, Any]) -> str:
    from sios.security.guard import is_secret_path

    raw_root = args.get("path")
    if raw_root:
        blocked_raw, why_raw = is_secret_path(str(raw_root))
        if blocked_raw:
            return f"Refused: {why_raw}."
    root = resolve_path(raw_root, default="Downloads")
    blocked_root, why_root = is_secret_path(root)
    if blocked_root:
        return f"Refused: {why_root}."
    if not root.is_dir():
        return f"I can't find the folder {root}."
    problem = _check_write(root)
    if problem:
        return problem
    moves: list[dict[str, str]] = []
    created_dirs: list[str] = []
    counts: dict[str, int] = {}
    for child in sorted(root.iterdir()):
        if not child.is_file() or child.name.startswith("."):
            continue
        if is_secret_path(child)[0]:
            continue
        if child.name.endswith((".part", ".crdownload", ".tmp")):
            continue  # unfinished downloads
        category = _category(child)
        folder = root / category
        if not folder.exists():
            folder.mkdir()
            created_dirs.append(str(folder))
        target = folder / child.name
        counter = 1
        while target.exists():
            target = folder / f"{child.stem} ({counter}){child.suffix}"
            counter += 1
        shutil.move(str(child), str(target))
        moves.append({"from": str(child), "to": str(target)})
        counts[category] = counts.get(category, 0) + 1
    if not moves:
        return f"{root} is already tidy. There were no loose files to sort."
    journal.record(
        "organize",
        f"Organized {root.name} by type ({len(moves)} files)",
        {"type": "move_back", "moves": moves, "created_dirs": created_dirs},
    )
    summary = ", ".join(f"{n} to {c}" for c, n in sorted(counts.items()))
    return f"I sorted {len(moves)} files in {root.name} by type: {summary}. Say 'undo' to put everything back."


def tool_undo(args: dict[str, Any]) -> str:
    goal = str(args.get("goal") or "").strip()
    if goal:
        return journal.undo_goal(goal)
    return journal.undo_last()


def tool_recent_changes(args: dict[str, Any]) -> str:
    return journal.format_recent(int(args.get("limit") or 10))


# ---------------------------------------------------------------- packages


def _sim_path() -> Path:
    from sios.paths import ensure_home, sios_home

    ensure_home()
    return sios_home() / "packages-sim.json"


def simulated_packages() -> bool:
    return os.environ.get("SIOS_PACKAGES") == "simulate"


def _sim_state() -> dict[str, Any]:
    path = _sim_path()
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"installed": [], "available": ["vlc", "htop", "gimp", "firefox-esr", "libreoffice", "git", "curl", "audacity"]}


def _sim_save(state: dict[str, Any]) -> None:
    _sim_path().write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def normalize_package(name: str) -> str:
    raw = (name or "").strip().strip("'\"").lower()
    if raw in PACKAGE_ALIASES:
        return PACKAGE_ALIASES[raw]
    raw = re.sub(r"\b(the|app|application|program|media player|player)\b", " ", raw).strip()
    raw = re.sub(r"\s+", " ", raw)
    return PACKAGE_ALIASES.get(raw, raw.replace(" ", "-"))


def _valid_package(pkg: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9.+_-]*", pkg))


def _apt(args: list[str], timeout: int = 900) -> subprocess.CompletedProcess[str]:
    from sios.security.priv_helper import has_priv_helper, run_priv_helper

    if os.geteuid() != 0 and has_priv_helper() and args and args[0] == "apt-get":
        if "install" in args and len(args) >= 3:
            return run_priv_helper("apt-install", args[-1], timeout=timeout)
        if "remove" in args and len(args) >= 3:
            return run_priv_helper("apt-remove", args[-1], timeout=timeout)
        if "update" in args:
            return run_priv_helper("apt-update", timeout=timeout)
    prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    return subprocess.run(prefix + args, check=False, capture_output=True, text=True, timeout=timeout, env=env)


def is_installed(pkg: str) -> bool:
    if simulated_packages():
        return pkg in _sim_state().get("installed", [])
    proc = subprocess.run(
        ["dpkg-query", "-W", "-f=${Status}", pkg], check=False, capture_output=True, text=True
    )
    return proc.returncode == 0 and "install ok installed" in proc.stdout


def tool_search_software(args: dict[str, Any]) -> str:
    query = str(args.get("query") or args.get("package") or "").strip()
    if not query:
        return "What software should I look for?"
    if simulated_packages():
        state = _sim_state()
        hits = [p for p in state.get("available", []) if query.lower() in p]
        return ("Found: " + ", ".join(hits)) if hits else f"No software found for '{query}'."
    if not shutil.which("apt-cache"):
        return "I can only search software on systems that use apt."
    proc = subprocess.run(
        ["apt-cache", "search", "--names-only", re.escape(query.lower())],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        proc = subprocess.run(["apt-cache", "search", query], check=False, capture_output=True, text=True, timeout=60)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        return f"No software found for '{query}'."
    exact = normalize_package(query)
    lines.sort(key=lambda line: (line.split(" - ")[0] != exact, len(line.split(" - ")[0])))
    out = []
    for line in lines[:8]:
        name, _, desc = line.partition(" - ")
        mark = " (installed)" if is_installed(name) else ""
        out.append(f"- {name}{mark}: {desc[:90]}")
    return f"Software matching '{query}':\n" + "\n".join(out)


def tool_install_software(args: dict[str, Any]) -> str:
    pkg = normalize_package(str(args.get("package") or args.get("name") or ""))
    if not pkg or not _valid_package(pkg):
        return "Please name one software package."
    if is_installed(pkg):
        return f"{pkg} is already installed."
    if simulated_packages():
        state = _sim_state()
        if pkg not in state.get("available", []):
            return f"I couldn't find software called '{pkg}'."
        state.setdefault("installed", []).append(pkg)
        _sim_save(state)
    elif os.environ.get("SIOS_ALLOW_INSTALL") == "0":
        return f"Installing software is turned off right now, so I did not install {pkg}."
    else:
        if not shutil.which("apt-get"):
            return "I can only install software on systems that use apt."
        try:
            proc = _apt(["apt-get", "install", "-y", "--no-install-recommends", pkg])
        except subprocess.TimeoutExpired:
            return f"Installing {pkg} took too long and was stopped."
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip().splitlines()
            hint = err[-1] if err else "unknown error"
            if "permission" in hint.lower() or "sudo" in hint.lower() or "password" in hint.lower():
                return f"I need administrator permission to install {pkg}."
            return f"I couldn't install {pkg}: {hint}"
    journal.record("install", f"Installed {pkg}", {"type": "package", "op": "remove", "package": pkg})
    return f"Installed {pkg}. Say 'undo' if you want it removed again."


def tool_remove_software(args: dict[str, Any]) -> str:
    pkg = normalize_package(str(args.get("package") or args.get("name") or ""))
    if not pkg or not _valid_package(pkg):
        return "Please name one software package."
    if pkg in {"sudo", "apt", "systemd", "bash", "python3", "grub-pc", "grub-efi-amd64", "linux-image-amd64", "dpkg"}:
        return f"I will not remove {pkg} because the system needs it."
    if not is_installed(pkg):
        return f"{pkg} is not installed."
    if simulated_packages():
        state = _sim_state()
        state["installed"] = [p for p in state.get("installed", []) if p != pkg]
        _sim_save(state)
    elif os.environ.get("SIOS_ALLOW_INSTALL") == "0":
        return f"Changing software is turned off right now, so I did not remove {pkg}."
    else:
        try:
            proc = _apt(["apt-get", "remove", "-y", pkg])
        except subprocess.TimeoutExpired:
            return f"Removing {pkg} took too long and was stopped."
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip().splitlines()
            return f"I couldn't remove {pkg}: {err[-1] if err else 'unknown error'}"
    journal.record("remove", f"Removed {pkg}", {"type": "package", "op": "install", "package": pkg})
    return f"Removed {pkg}. Say 'undo' if you want it back."


def tool_list_installed(args: dict[str, Any]) -> str:
    query = str(args.get("query") or "").strip().lower()
    if simulated_packages():
        names = _sim_state().get("installed", [])
    else:
        proc = subprocess.run(
            ["dpkg-query", "-W", "-f=${Package}\t${db:Status-Abbrev}\n"], check=False, capture_output=True, text=True
        )
        names = [line.split("\t")[0] for line in proc.stdout.splitlines() if "\tii " in line + "\n" or line.endswith("ii ")]
    if query:
        names = [n for n in names if query in n]
        return (f"Installed matching '{query}': " + ", ".join(names[:30])) if names else f"Nothing installed matches '{query}'."
    return f"{len(names)} packages are installed." + (" Examples: " + ", ".join(names[:15]) if names else "")


def package_undo(undo: dict[str, Any]) -> str:
    pkg = str(undo.get("package"))
    op = undo.get("op")
    if simulated_packages():
        state = _sim_state()
        installed = set(state.get("installed", []))
        if op == "remove":
            installed.discard(pkg)
        else:
            installed.add(pkg)
        state["installed"] = sorted(installed)
        _sim_save(state)
    else:
        cmd = ["apt-get", "remove", "-y", pkg] if op == "remove" else ["apt-get", "install", "-y", pkg]
        proc = _apt(cmd)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout).strip().splitlines()[-1])
    return f"{pkg} was {'removed' if op == 'remove' else 'installed again'}."


# ---------------------------------------------------------------- system


def _read_meminfo() -> dict[str, int]:
    info: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, rest = line.partition(":")
            info[key] = int(rest.strip().split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return info


def tool_system_info(args: dict[str, Any]) -> str:
    topic = str(args.get("topic") or "all").lower()
    mem = _read_meminfo()
    lines: list[str] = []
    if topic in {"all", "memory", "ram"} and mem:
        total = mem.get("MemTotal", 0)
        avail = mem.get("MemAvailable", 0)
        lines.append(f"Memory (RAM): {human_size(total)} total, {human_size(avail)} free right now.")
    if topic in {"all", "cpu", "processor"}:
        model = ""
        try:
            for line in Path("/proc/cpuinfo").read_text().splitlines():
                if line.lower().startswith("model name"):
                    model = line.split(":", 1)[1].strip()
                    break
        except OSError:
            pass
        lines.append(f"Processor: {model or 'unknown'} with {os.cpu_count()} cores.")
    if topic in {"all", "disk", "storage"}:
        usage = shutil.disk_usage(user_home())
        lines.append(
            f"Storage: {human_size(usage.free)} free of {human_size(usage.total)}."
        )
    if topic in {"all", "battery"}:
        bats = sorted(Path("/sys/class/power_supply").glob("BAT*")) if Path("/sys/class/power_supply").exists() else []
        if bats:
            try:
                cap = (bats[0] / "capacity").read_text().strip()
                status = (bats[0] / "status").read_text().strip().lower()
                lines.append(f"Battery: {cap}% ({status}).")
            except OSError:
                pass
        elif topic == "battery":
            lines.append("This computer has no battery.")
    if topic in {"all", "uptime"}:
        try:
            secs = float(Path("/proc/uptime").read_text().split()[0])
            hours, rem = divmod(int(secs), 3600)
            lines.append(f"Running for {hours} h {rem // 60} min.")
        except (OSError, ValueError):
            pass
    if topic in {"system", "os"}:
        from sios.hardware import detect_hardware

        hw = detect_hardware()
        lines.append(f"System: {hw.os_name} {hw.os_version}, kernel {hw.kernel}, {hw.arch}.")
    if not lines:
        return tool_system_info({"topic": "all"})
    return "\n".join(lines)


def tool_change_setting(args: dict[str, Any]) -> str:
    from sios.config import load_config, update_config

    name = str(args.get("name") or args.get("setting") or "").strip().lower().replace(" ", "_")
    value = args.get("value")
    if name in {"confirmations", "confirm_risky", "ask_before_risky_actions", "permission_prompts", "safety_gate"}:
        return "Blocked: confirmation and safety settings cannot be changed by the AI."
    aliases = {
        "language_backend": "llm_backend",
        "model": "llm_backend",
        "llm_backend": "llm_backend",
    }
    key = aliases.get(name)
    if not key:
        return "I can change this setting: model (auto/mock/ollama/openai)."
    cfg = load_config()
    previous = cfg.get(key)
    if key == "confirm_risky":
        new: Any = str(value).strip().lower() in {"on", "yes", "true", "1"} if not isinstance(value, bool) else value
    else:
        new = str(value).strip().lower()
        if new not in {"auto", "mock", "ollama", "openai"}:
            return "The model setting can be auto, mock, ollama, or openai."
    update_config(**{key: new})
    journal.record(
        "setting",
        f"Changed setting {key} to {new}",
        {"type": "config", "previous": {key: previous}},
    )
    shown = ("on" if new else "off") if isinstance(new, bool) else new
    return f"Done. {key.replace('_', ' ')} is now {shown}."


# ---------------------------------------------------------------- web


class _DDGLiteParser(HTMLParser):
    """Parses DuckDuckGo lite results (result-link / result-snippet)."""

    def __init__(self) -> None:
        super().__init__()
        self.results: list[dict[str, str]] = []
        self._in_link = False
        self._in_snip = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        import urllib.parse

        a = dict(attrs)
        cls = a.get("class") or ""
        if tag == "a" and "result-link" in cls:
            href = a.get("href") or ""
            if href.startswith("//"):
                href = "https:" + href
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            self.results.append({"title": "", "url": qs.get("uddg", [href])[0], "snippet": ""})
            self._in_link = True
        elif tag == "td" and "result-snippet" in cls and self.results:
            self._in_snip = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._in_link = False
        if tag == "td":
            self._in_snip = False

    def handle_data(self, data: str) -> None:
        if not self.results:
            return
        if self._in_link:
            self.results[-1]["title"] += data
        elif self._in_snip:
            self.results[-1]["snippet"] += data


class _DDGParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.results: list[dict[str, str]] = []
        self._in_link = False
        self._in_snip = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        import urllib.parse

        a = dict(attrs)
        cls = a.get("class") or ""
        if tag == "a" and "result__a" in cls:
            href = a.get("href") or ""
            parsed = urllib.parse.urlparse(href)
            qs = urllib.parse.parse_qs(parsed.query)
            url = qs.get("uddg", [href])[0]
            self.results.append({"title": "", "url": url, "snippet": ""})
            self._in_link = True
        elif "result__snippet" in cls and self.results:
            self._in_snip = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._in_link = False
        if tag in {"a", "div", "span", "td"}:
            self._in_snip = False

    def handle_data(self, data: str) -> None:
        if not self.results:
            return
        if self._in_link:
            self.results[-1]["title"] += data
        elif self._in_snip:
            self.results[-1]["snippet"] += data


def tool_web_search(args: dict[str, Any]) -> str:
    import urllib.parse

    query = str(args.get("query") or "").strip()
    if not query:
        return "What should I search for?"
    html = ""
    reached = False
    results: list[dict[str, str]] = []
    for base, parser_cls in (
        ("https://lite.duckduckgo.com/lite/?", _DDGLiteParser),
        ("https://html.duckduckgo.com/html/?", _DDGParser),
    ):
        url = base + urllib.parse.urlencode({"q": query})
        # Loaded on first web lookup only: urllib.request pulls in ssl and http.client (ADR 0201).
        import urllib.error
        import urllib.request

        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) SiOS"})
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                html = resp.read(800_000).decode("utf-8", errors="replace")
            reached = True
        except (urllib.error.URLError, TimeoutError, OSError):
            continue
        parser = parser_cls()
        parser.feed(html)
        results = [r for r in parser.results if r["title"].strip()]
        if results:
            break
    if not reached:
        return "I couldn't reach the web search right now. Check the internet connection."
    if not results:
        return f"I found no web results for '{query}'."
    lines = []
    for r in results[:5]:
        snippet = " ".join(r["snippet"].split())[:160]
        lines.append(f"- {r['title'].strip()}\n  {r['url']}\n  {snippet}".rstrip())
    return f"Web results for '{query}':\n" + "\n".join(lines)


# ---------------------------------------------------------------- memory


def tool_remember(args: dict[str, Any]) -> str:
    from sios.memory import remember

    return remember(str(args.get("fact") or args.get("text") or args.get("value") or ""), args.get("key"))


def tool_recall(args: dict[str, Any]) -> str:
    from sios.memory import recall

    return recall(str(args.get("query") or ""))


def tool_forget(args: dict[str, Any]) -> str:
    from sios.memory import forget

    return forget(str(args.get("query") or args.get("fact") or ""))
