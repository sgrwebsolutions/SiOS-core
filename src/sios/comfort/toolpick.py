"""Pass only relevant tools to the model, to cut prompt time on weak PCs.

A small keyword map picks the tool groups that match the user's request.
Core tools are always included, and when nothing matches clearly the full
catalog is sent, so capability is never silently lost. Tools already used
in this turn are kept too.
"""

from __future__ import annotations

import os
import re
from typing import Any

CORE = {"undo", "remember"}

GROUPS: dict[str, tuple[set[str], str]] = {
    "files": (
        {"list_dir", "find_files", "count_files", "read_file", "file_info", "write_file", "make_folder",
         "move_file", "batch_rename", "copy_file", "delete_file", "organize_folder", "disk_usage", "recent_changes"},
        r"(?:~/|\b(file|files|folder|folders|directory|fichier|dossier|файл|папк|document|documents|downloads|"
        r"read|summarize|summary|count|pdfs?|txt|list|find|search for|largest|biggest|"
        r"move|rename|copy|delete|remove|organize|sort|tidy|write|save|create|trash|disk|space|storage)\b)",
    ),
    "recipes": (
        {"personal_recipe"},
        r"\b(recipe|recipes|workflow|workflows)\b",
    ),
    "system": (
        {"hardware_info", "system_info", "disk_usage", "list_installed", "comfort_status", "hive_control"},
        r"\b(computer|machine|hardware|ram|memory|cpu|battery|uptime|specs?|ordinateur|память|компьютер|"
        r"slow|lag|performance)\b",
    ),
    "software": (
        {"search_software", "install_software", "remove_software", "list_installed", "open_anything"},
        r"\b(install|uninstall|software|app|apps|application|program|package|logiciel|installer|программ|установ)\w*",
    ),
    "web": (
        {"browse", "web_search"},
        r"(https?://|\b(web|website|internet|online|google|search|news|weather|browse|site|cherche|поиск)\b)",
    ),
    "settings": (
        {"settings", "change_setting", "set_mode", "mode_status", "recall", "forget", "recent_changes", "comfort_status"},
        r"\b(setting|settings|mode|confirm|confirmation|remember|recall|forget|preference|language|comfort|"
        r"quiet|turbo|balanced|ants|ant|hive|honey|shared|audit|réglage|настрой)\w*",
    ),
    "improve": (
        {"improve_self", "rollback", "recent_changes"},
        r"\b(improve|improvement|better|rollback|restore|previous version|upgrade yourself)\w*",
    ),
    "open": (
        {"open_anything", "search_software", "install_software", "list_installed", "read_file"},
        r"\b(open|launch|run|start|play|watch|edit|view|ouvre|ouvrir|открой|запусти|need|want)\b|\.(exe|msi|dmg|pkg|appimage|deb|pdf|docx?|xlsx?)\b",
    ),
    "commands": (
        {"run_command"},
        r"\b(command|shell|terminal|execute|commande|команд)\w*",
    ),
}


def enabled() -> bool:
    return os.environ.get("SIOS_TOOLPICK", "on") != "off"


def relevant_names(text: str, all_names: set[str]) -> set[str] | None:
    """Names to send, or None to send everything."""
    low = (text or "").lower()
    picked: set[str] = set()
    matched = False
    for names, pattern in GROUPS.values():
        if re.search(pattern, low):
            matched = True
            picked |= names
    if not matched:
        return None
    return (picked | CORE) & all_names


def last_user_text(messages: list[dict[str, Any]]) -> str:
    for m in reversed(messages):
        if m.get("role") == "user":
            return str(m.get("content") or "")
    return ""


def pick(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not enabled() or not tools:
        return tools
    names = {t["name"] for t in tools}
    chosen = relevant_names(last_user_text(messages), names)
    if chosen is None:
        return tools
    used = {m.get("name") for m in messages if m.get("role") == "tool" and m.get("name")}
    chosen |= {u for u in used if u}
    return [t for t in tools if t["name"] in chosen]
