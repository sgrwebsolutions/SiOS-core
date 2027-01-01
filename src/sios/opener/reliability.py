"""Open Anything reliability helpers (Upgrade 123, ADR 0196).

Small, side-effect-light helpers used by the opener and chat:
- free-disk checks before creating a Wine prefix or extracting an archive;
- offline detection before installing Wine on demand;
- archive peek: list programs inside .zip/.7z/.rar without running anything;
- recent-download lookup for "open the installer I just downloaded";
- resolving file names with spaces, parentheses or unicode in chat requests.

Nothing here launches or installs anything.
"""

from __future__ import annotations


class _LazySubprocess:
    """Load subprocess on first attribute access (ADR 0202)."""

    def __getattr__(self, name: str):
        import subprocess as _mod

        return getattr(_mod, name)


subprocess = _LazySubprocess()


class _LazyZipfile:
    """Load zipfile on first attribute access (ADR 0202)."""

    def __getattr__(self, name: str):
        import zipfile as _mod

        return getattr(_mod, name)


zipfile = _LazyZipfile()

import re
import shutil
import time
from pathlib import Path

WINE_PREFIX_MIN_FREE = 300 * 1024 * 1024
EXTRACT_MARGIN = 1024 * 1024

PROGRAM_EXTS = (
    ".exe", ".msi", ".bat", ".cmd", ".ps1", ".appimage", ".deb", ".rpm", ".jar", ".apk", ".dmg", ".pkg",
)
INSTALLER_EXTS = (".exe", ".msi", ".appimage", ".deb", ".rpm", ".dmg", ".pkg", ".flatpakref", ".apk")


def free_bytes(path: Path) -> int | None:
    """Free bytes on the filesystem holding *path* (or its nearest existing parent)."""
    probe = Path(path)
    for _ in range(6):
        try:
            return int(shutil.disk_usage(str(probe)).free)
        except OSError:
            if probe.parent == probe:
                return None
            probe = probe.parent
    return None


def human_mb(n: int) -> str:
    return f"{max(0, n) / (1024 * 1024):.0f} MB"


def low_disk_for_wine(path: Path) -> str:
    free = free_bytes(path)
    if free is None or free >= WINE_PREFIX_MIN_FREE:
        return ""
    return (
        f"There isn't enough free disk space to set up a Windows compatibility space for this program "
        f"({human_mb(free)} free, about {human_mb(WINE_PREFIX_MIN_FREE)} needed). Nothing was run. "
        "Next step: free up some space (say 'clean up storage') and ask me again."
    )


def is_offline() -> bool:
    """True when this PC is offline (overrides, NetworkManager, default route, or Connected-mode probe)."""
    from sios.offline.connectivity import is_offline as _check_offline

    return _check_offline()


def _safe_member(name: str) -> bool:
    norm = name.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        return False
    return ".." not in [p for p in norm.split("/") if p]


def list_archive_members(path: Path) -> list[tuple[str, int]]:
    """List (member, uncompressed size) for zip/7z/rar without extracting. Empty if unreadable."""
    out: list[tuple[str, int]] = []
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                for info in zf.infolist()[:5000]:
                    if not info.is_dir():
                        out.append((info.filename, int(info.file_size)))
            return out
    except (zipfile.BadZipFile, OSError):
        return []
    tool = shutil.which("7z") or shutil.which("7za") or shutil.which("bsdtar")
    if not tool:
        return out
    try:
        if Path(tool).name == "bsdtar":
            proc = subprocess.run([tool, "-tf", str(path)], capture_output=True, text=True, timeout=20, check=False)
            if proc.returncode == 0:
                out = [(ln.strip(), 0) for ln in proc.stdout.splitlines() if ln.strip() and not ln.strip().endswith("/")]
            return out
        proc = subprocess.run([tool, "l", "-slt", str(path)], capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    name = ""
    size = 0
    in_files = False
    for line in proc.stdout.splitlines():
        if line.startswith("----------"):
            in_files = True
            continue
        if not in_files:
            continue
        if line.startswith("Path = "):
            if name:
                out.append((name, size))
            name, size = line[7:].strip(), 0
        elif line.startswith("Size = "):
            try:
                size = int(line[7:].strip() or 0)
            except ValueError:
                size = 0
        elif line.startswith("Folder = +") and name:
            name = ""
    if name:
        out.append((name, size))
    return out[:5000]


def programs_in_archive(path: Path) -> tuple[list[str], int, bool]:
    """Return (program members, total uncompressed bytes, any unsafe member path)."""
    members = list_archive_members(path)
    unsafe = any(not _safe_member(n) for n, _ in members)
    total = sum(max(0, s) for _, s in members)
    progs = [n for n, _ in members if n.lower().endswith(PROGRAM_EXTS) and _safe_member(n)]

    def rank(n: str) -> tuple[int, int, str]:
        base = n.replace("\\", "/").rsplit("/", 1)[-1].lower()
        depth = n.replace("\\", "/").count("/")
        installer = 0 if re.search(r"setup|install", base) else 1
        return (installer, depth, base)

    progs.sort(key=rank)
    return progs, total, unsafe


def low_disk_for_extract(path: Path, needed: int) -> str:
    free = free_bytes(path.parent)
    if free is None or needed <= 0 or free >= needed + EXTRACT_MARGIN:
        return ""
    return (
        f"There isn't enough free disk space to extract {path.name} "
        f"({human_mb(free)} free, about {human_mb(needed + EXTRACT_MARGIN)} needed). Nothing was extracted. "
        "Next step: free up some space and ask me again."
    )


def _download_dirs() -> list[Path]:
    from sios.toolkit import user_home

    home = user_home()
    dirs = [home / "Downloads", home / "Desktop"]
    try:
        cwd = Path.cwd()
        if cwd not in dirs:
            dirs.append(cwd)
    except OSError:
        pass
    return dirs


def recent_installers(*, within_s: float = 6 * 3600, limit: int = 6) -> list[Path]:
    """Installer-like files in Downloads/Desktop, newest first, limited to recent ones."""
    from sios.security.guard import is_secret_path

    found: list[tuple[float, Path]] = []
    now = time.time()
    for folder in _download_dirs():
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for p in entries:
            try:
                if not p.is_file() or p.name.startswith("."):
                    continue
                if not p.name.lower().endswith(INSTALLER_EXTS):
                    continue
                if is_secret_path(p)[0]:
                    continue
                m = p.stat().st_mtime
            except OSError:
                continue
            found.append((m, p))
    found.sort(key=lambda x: x[0], reverse=True)
    if not found:
        return []
    recent = [p for m, p in found if now - m <= within_s]
    if not recent:
        recent = [found[0][1]]
    return recent[:limit]


_DOWNLOAD_PHRASE_RE = re.compile(
    r"\b(?:open|run|launch|start|install)\s+(?:the\s+|my\s+)?(?:installer|setup|installation\s+file|install\s+file)"
    r"(?:\s+(?:file|program))?(?:\s+(?:that\s+)?i\s+(?:just\s+)?downloaded|\s+(?:i\s+)?downloaded|\s+from\s+(?:my\s+)?downloads)\b"
    r"|\b(?:open|run|launch|start|install)\s+(?:the\s+|my\s+)?(?:just\s+)?downloaded\s+(?:installer|setup)\b",
    re.IGNORECASE,
)


def is_downloaded_installer_phrase(text: str) -> bool:
    return bool(_DOWNLOAD_PHRASE_RE.search(text or ""))


def find_named_file_in_text(text: str) -> Path | None:
    """Find an existing file whose name (possibly with spaces/unicode) appears in *text*."""
    from sios.opener.detect import _search_folders
    from sios.security.guard import is_secret_path

    raw = (text or "").strip()
    quoted = re.findall(r"[\"\u201c\u201d']([^\"\u201c\u201d']+\.[A-Za-z0-9]{1,10})[\"\u201c\u201d']", raw)
    cands: list[str] = [q.strip() for q in quoted]
    # Longest suffix of the request that ends in a known extension.
    m = re.search(
        r"(?:open|run|launch|start|install|extract)\s+(?:the\s+file\s+)?(.+?\.(?:exe|msi|dmg|pkg|appimage|deb|rpm|flatpakref|zip|7z|rar|apk|jar|bat|cmd|ps1|iso|pdf|txt))\s*[.!?]*$",
        raw,
        re.IGNORECASE,
    )
    if m:
        tail = m.group(1).strip().strip("\"'\u201c\u201d")
        words = tail.split(" ")
        for i in range(len(words)):
            cands.append(" ".join(words[i:]))
    seen: set[str] = set()
    for cand in cands:
        if not cand or cand in seen or "/" in cand:
            continue
        seen.add(cand)
        for folder in _search_folders():
            p = folder / cand
            try:
                if p.is_file() and not is_secret_path(p)[0]:
                    return p.resolve()
            except OSError:
                continue
        low = cand.lower()
        for folder in _search_folders():
            try:
                for entry in folder.iterdir():
                    if entry.name.lower() == low and entry.is_file() and not is_secret_path(entry)[0]:
                        return entry.resolve()
            except OSError:
                continue
    return None
