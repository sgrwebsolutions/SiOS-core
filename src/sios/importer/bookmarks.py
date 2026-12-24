"""Browser bookmark importer for Chrome, Edge, and Firefox (read-only, ADR 0027)."""

from __future__ import annotations

import html
import json
import shutil
import sqlite3
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass
class BookmarkEntry:
    browser: str
    title: str
    url: str
    folder: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _walk_chromium_node(node: dict[str, Any], browser: str, folder: str, out: list[BookmarkEntry]) -> None:
    ntype = node.get("type")
    if ntype == "url" and node.get("url"):
        out.append(BookmarkEntry(browser=browser, title=str(node.get("name") or node["url"]), url=str(node["url"]), folder=folder))
    elif ntype == "folder":
        sub_folder = f"{folder}/{node.get('name', '')}".strip("/")
        for child in node.get("children") or []:
            _walk_chromium_node(child, browser, sub_folder, out)


def parse_chromium_bookmarks(bookmarks_file: Path, browser: str) -> list[BookmarkEntry]:
    if not bookmarks_file.is_file():
        return []
    try:
        data = json.loads(bookmarks_file.read_text(encoding="utf-8", errors="ignore"))
    except (OSError, json.JSONDecodeError):
        return []
    out: list[BookmarkEntry] = []
    for root_name, root_node in (data.get("roots") or {}).items():
        if isinstance(root_node, dict):
            _walk_chromium_node(root_node, browser, root_name, out)
    return out


def parse_firefox_bookmarks(places_sqlite: Path) -> list[BookmarkEntry]:
    if not places_sqlite.is_file():
        return []
    out: list[BookmarkEntry] = []
    # Copy to a temp file so we never touch or lock the read-only source DB
    with tempfile.TemporaryDirectory() as td:
        tmp_db = Path(td) / "places.sqlite"
        shutil.copy2(places_sqlite, tmp_db)
        try:
            conn = sqlite3.connect(f"file:{tmp_db}?mode=ro", uri=True)
            cur = conn.execute(
                "SELECT b.title, p.url FROM moz_bookmarks b JOIN moz_places p ON b.fk = p.id "
                "WHERE b.type = 1 AND p.url LIKE 'http%'"
            )
            for title, url in cur.fetchall():
                out.append(BookmarkEntry(browser="Firefox", title=str(title or url), url=str(url), folder="Firefox"))
            conn.close()
        except sqlite3.Error:
            return []
    return out


def collect_bookmarks(user_home: Path) -> list[BookmarkEntry]:
    """Discover and parse Chrome, Edge, and Firefox bookmarks under an old OS user home."""
    entries: list[BookmarkEntry] = []
    chromium_paths = [
        ("Chrome", user_home / "AppData/Local/Google/Chrome/User Data/Default/Bookmarks"),
        ("Chrome", user_home / ".config/google-chrome/Default/Bookmarks"),
        ("Chrome", user_home / "Library/Application Support/Google/Chrome/Default/Bookmarks"),
        ("Edge", user_home / "AppData/Local/Microsoft/Edge/User Data/Default/Bookmarks"),
        ("Edge", user_home / ".config/microsoft-edge/Default/Bookmarks"),
    ]
    for browser, path in chromium_paths:
        entries.extend(parse_chromium_bookmarks(path, browser))

    ff_roots = [
        user_home / "AppData/Roaming/Mozilla/Firefox/Profiles",
        user_home / ".mozilla/firefox",
        user_home / "Library/Application Support/Firefox/Profiles",
    ]
    for ff_root in ff_roots:
        if ff_root.is_dir():
            for places in sorted(ff_root.glob("*/places.sqlite")):
                entries.extend(parse_firefox_bookmarks(places))
    return entries


def export_bookmarks_html(entries: list[BookmarkEntry], dest: Path) -> Path:
    """Export collected bookmarks as a standard Netscape HTML file importable by any browser."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "<!DOCTYPE NETSCAPE-Bookmark-file-1>",
        '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">',
        "<TITLE>Imported Bookmarks from Old OS</TITLE>",
        "<H1>Imported Bookmarks</H1>",
        "<DL><p>",
    ]
    for e in entries:
        t = html.escape(e.title)
        u = html.escape(e.url, quote=True)
        lines.append(f'    <DT><A HREF="{u}">[{html.escape(e.browser)}] {t}</A>')
    lines.append("</DL><p>")
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dest
