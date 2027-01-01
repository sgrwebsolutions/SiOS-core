"""Talk-to-your-PC everyday file actions with Rewind undo and fail-closed safety (ADR 0205).

Handles copy, move, rename, duplicate, mkdir, put-in-folder, trash (with
confirmation, never permanent delete), zip, and unzip using pathlib, shutil,
and zipfile only (zero shell=True, zero sudo). Every completed action is
recorded in $SIOS_HOME/everyday_file_actions_history.json and registered in
Rewind Hub so 'undo that' restores the previous state.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

from sios.core.atomic import write_atomic_bytes
from sios.core.file_action_typos import correct_file_action_typo
from sios.core.everyday_vocab import (
    FOLDER_SYNONYMS,
    STANDARD_FOLDERS,
    edit_distance_le,
    fuzzy_find_user_files,
)
from sios.security.guard import is_secret_path

HISTORY_FILENAME = "everyday_file_actions_history.json"
MAX_HISTORY_ENTRIES = 120

_SYSTEM_PREFIXES = (
    "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64",
    "/boot", "/sys", "/proc", "/dev", "/root", "/var", "/opt", "/run",
)

_PROTECTED_TOP_DIRS = frozenset(STANDARD_FOLDERS)

_FILE_ACTION_VERB_RE = re.compile(
    r"\b(?:copy|coppy|cp|move|mv|rename|duplicate|delete|del|remove|rm|trash|zip|unzip|extract|compress|archive|put|mkdir)\b"
    r"|\b(?:copie|copier|d[ée]place|d[ée]placer|renomme|renommer|duplique|dupliquer|supprime|supprimer|efface|effacer|compresse|d[ée]compresse)\b"
    r"|скопиру\w*|перемест\w*|переимену\w*|удал\w*|сотр\w*|заархивир\w*|распаку\w*|созда\w*",
    re.IGNORECASE,
)

_MASS_HOME_RE = re.compile(
    r"\b(?:delete|remove|erase|wipe|trash|destroy|move|rename)\b.*\b(?:entire|whole|all\s+of\s+my|my)?\s*home\s*(?:folder|dir|directory)\b"
    r"|\b(?:delete|remove|erase|wipe|trash)\s+(?:~|~/?|\$home|everything)\b",
    re.IGNORECASE,
)

_TOKEN_PATH_RE = re.compile(r"""(?:~(?:/[^\s'"]*)?|/[A-Za-z0-9_./-]+|[\w.-]+\.(?:pem|key|env)|\bid_(?:rsa|ed25519|ecdsa)\b)""")

# Cross-lingual file concept translations so FR/RU queries resolve English filenames cleanly.
_MULTILINGUAL_FILE_HINTS: tuple[tuple[str, str], ...] = (
    ("рецепт", "recipe"),
    ("бюджет", "budget"),
    ("список", "todo"),
    ("счёт", "invoice"),
    ("счет", "invoice"),
    ("заметк", "notes"),
    ("фото", "holiday"),
    ("картинк", "holiday"),
    ("recette", "recipe"),
    ("facture", "invoice"),
    ("liste", "todo"),
    ("vacances", "holiday"),
    ("notes", "notes"),
)

_PRONOUN_RE = re.compile(
    r"\b(?:it|that|this|that\s+file|this\s+file|that\s+archive|the\s+archive|that\s+zip|the\s+zip|the\s+file)\b"
    r"|\b(?:le|la|ce\s+fichier|cette\s+archive)\b|его|её|этот\s+файл|этот\s+архив|архив",
    re.IGNORECASE,
)

_FOLDER_NAME_LOOKUP: dict[str, str] = {}
for _canon, _syns in FOLDER_SYNONYMS.items():
    _FOLDER_NAME_LOOKUP[_canon.lower()] = _canon
    for _s in _syns:
        _FOLDER_NAME_LOOKUP[_s.lower()] = _canon
_FOLDER_NAME_LOOKUP.update({
    "docs": "Documents",
    "doc": "Documents",
    "pics": "Pictures",
    "photos": "Pictures",
    "photo": "Pictures",
    "dl": "Downloads",
    "рабочий стол": "Desktop",
    "рабочем столе": "Desktop",
    "на рабочий стол": "Desktop",
    "в документы": "Documents",
    "в загрузки": "Downloads",
})


def _history_path(base: Path) -> Path:
    return base / HISTORY_FILENAME


def _load_history(base: Path) -> list[dict[str, Any]]:
    hp = _history_path(base)
    if not hp.is_file():
        return []
    try:
        raw = json.loads(hp.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
            return [e for e in raw["entries"] if isinstance(e, dict)]
        if isinstance(raw, list):
            return [e for e in raw if isinstance(e, dict)]
    except Exception:
        return []
    return []


def _save_history(base: Path, entries: list[dict[str, Any]]) -> None:
    hp = _history_path(base)
    hp.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"entries": entries[-MAX_HISTORY_ENTRIES:]}, ensure_ascii=False, indent=2).encode("utf-8")
    write_atomic_bytes(hp, payload, mode=0o600)


def _record_action(
    base: Path,
    *,
    op: str,
    src: str,
    dst: str,
    summary: str,
    created_dirs: list[str] | None = None,
    backup_path: str = "",
) -> dict[str, Any]:
    entries = _load_history(base)
    entry = {
        "id": f"efa-{uuid.uuid4().hex[:10]}",
        "ts": time.time(),
        "op": op,
        "src": src,
        "dst": dst,
        "created_dirs": list(created_dirs or []),
        "backup_path": backup_path,
        "summary": summary,
        "undone": False,
    }
    entries.append(entry)
    _save_history(base, entries)
    return entry


def list_file_action_history(sios_home: Path | str) -> list[dict[str, Any]]:
    return _load_history(Path(sios_home))


def get_last_file_action_target(base: Path) -> Path | None:
    for entry in reversed(_load_history(base)):
        if entry.get("undone"):
            continue
        for key in ("dst", "src"):
            val = str(entry.get(key) or "").strip()
            if val:
                p = Path(val)
                if p.exists():
                    return p
    return None


def _is_system_path_str(raw_path: str) -> bool:
    s = (raw_path or "").strip()
    if s == "/":
        return True
    for pref in _SYSTEM_PREFIXES:
        if s == pref or s.startswith(pref + "/"):
            return True
    return False


def _check_safe_path(path: Path, home: Path, *, allow_top_dir: bool = False) -> str | None:
    """Fail-closed path guard: refuses secret paths, system paths, symlink escapes, and paths outside home."""
    raw_str = str(path)
    if _is_system_path_str(raw_str):
        return f"I can't modify system path '{raw_str}'. System files are protected."
    is_sec, reason = is_secret_path(path)
    if is_sec:
        return f"I can't move, copy, or modify secret or private key files ({reason}). Nothing was changed."
    if path.is_symlink():
        return "I won't modify symbolic links for your safety. Nothing was changed."
    try:
        home_res = home.resolve()
        cand_res = path.resolve(strict=False)
    except OSError:
        return "I couldn't verify that path safely. Nothing was changed."
    if cand_res == home_res:
        return "I won't modify or delete your entire home folder. Nothing was changed."
    if not cand_res.is_relative_to(home_res):
        return f"I can only modify files inside your home folder, not '{raw_str}'. Nothing was changed."
    is_sec_res, reason_res = is_secret_path(cand_res)
    if is_sec_res:
        return f"I can't touch secret or credential files ({reason_res}). Nothing was changed."
    rel_parts = cand_res.relative_to(home_res).parts
    if rel_parts and rel_parts[0].startswith("."):
        return f"I won't modify hidden system or config path '{rel_parts[0]}'. Nothing was changed."
    if not allow_top_dir and len(rel_parts) == 1 and rel_parts[0] in _PROTECTED_TOP_DIRS:
        return f"I won't delete or move your main {rel_parts[0]} folder itself. Nothing was changed."
    return None


def check_file_action_safety(raw: str, home: Path) -> dict[str, Any] | None:
    """Early fail-closed safety check for destructive/system/secret file actions."""
    text = correct_file_action_typo(raw) or (raw or "").strip()
    low = text.lower()
    if _MASS_HOME_RE.search(low):
        return {
            "reply": (
                "I won't delete or modify your entire home folder from chat. Nothing was changed. "
                "If you want to free space, ask me to check large files or duplicates first."
            ),
            "intent": "everyday_safety_refuse",
            "tab": "files",
            "data": {"read_only": True, "mutated": False, "blocked": True},
        }
    if not _FILE_ACTION_VERB_RE.search(low):
        return None
    for tok in _TOKEN_PATH_RE.findall(text):
        expanded = str(home) + tok[1:] if tok.startswith("~/") else (str(home) if tok == "~" else tok)
        if _is_system_path_str(tok) or _is_system_path_str(expanded):
            return {
                "reply": f"I can't move or modify system file '{tok}'. System files are protected, so nothing was changed.",
                "intent": "everyday_safety_refuse",
                "tab": "privacy",
                "data": {"read_only": True, "mutated": False, "blocked": True},
            }
        is_sec, reason = is_secret_path(tok)
        if not is_sec:
            is_sec, reason = is_secret_path(expanded)
        if is_sec:
            return {
                "reply": f"I can't move, copy, or modify secret key or credential files ({reason}). Nothing was changed.",
                "intent": "everyday_safety_refuse",
                "tab": "privacy",
                "data": {"read_only": True, "mutated": False, "blocked": True},
            }
    return None


def _resolve_folder_token(phrase: str, home: Path) -> Path | None:
    low = (phrase or "").strip().lower().strip(".,!?\"'")
    low = re.sub(r"^(?:the|my|mon|ma|mes|le|la|les|мой|мою|мои)\s+", "", low).strip()
    low = re.sub(r"\s+(?:folder|directory|dir|dossier|папка|папку)$", "", low).strip()
    if low in _FOLDER_NAME_LOOKUP:
        return home / _FOLDER_NAME_LOOKUP[low]
    # Fuzzy check against standard folder names (e.g. 'documets', 'deskotp')
    for name in STANDARD_FOLDERS:
        if len(low) >= 4 and edit_distance_le(low, name.lower(), 2):
            return home / name
    # Check if an existing subfolder inside home or standard folders matches
    for base_dir in (home, *(home / f for f in STANDARD_FOLDERS)):
        cand = base_dir / phrase.strip().strip(".,!?\"'")
        if cand.is_dir() and not cand.is_symlink():
            return cand
    # Misheard folder name ("gut payments" for Documents): accept only a clear phonetic winner.
    try:
        from sios.core.spoken_normalize import phonetic_similarity

        joined = re.sub(r"[^a-z]", "", low)
        if len(joined) >= 5:
            scored = sorted(((phonetic_similarity(joined, f.lower()), f) for f in STANDARD_FOLDERS), reverse=True)
            if scored and scored[0][0] >= 0.6 and (len(scored) < 2 or scored[0][0] - scored[1][0] >= 0.2):
                return home / scored[0][1]
    except Exception:
        pass
    return None


def _enrich_query_for_finder(query: str) -> str:
    low = (query or "").lower()
    extra = [en for foreign, en in _MULTILINGUAL_FILE_HINTS if foreign in low]
    return f"{query} {' '.join(extra)}".strip() if extra else query



def _prefer_modifier_match(query: str, matches: list[dict[str, Any]]) -> dict[str, Any]:
    """Prefer a candidate whose name contains a distinguishing modifier spoken in the query.

    Example: "holiday copy photo" should pick holiday_copy.jpg over holiday.jpg.
    "copy" as the command verb is not part of the query passed here.
    """
    q = set(re.findall(r"[a-z0-9]+", (query or "").lower()))
    modifiers = {"copy", "copie", "копия", "backup", "old", "new", "final", "draft"}
    wanted = q & modifiers
    if not wanted:
        return matches[0]
    for m in matches:
        name_tokens = set(re.findall(r"[a-z0-9]+", str(m.get("name", "")).lower()))
        if wanted & name_tokens:
            return m
    return matches[0]


def _phonetic_file_match(query: str, home: Path, *, allow_dirs: bool = False) -> Path | None:
    """Match a misheard file or folder name by sound against the user's standard folders.

    Joins adjacent spoken words ("budge it", "in voice") and compares a light phonetic
    key with file-name tokens. Returns a match only when it is clearly better than the rest.
    """
    from sios.core.spoken_normalize import phonetic_similarity

    words = re.findall(r"[a-zA-Z]{2,}", query or "")
    if not words:
        return None
    spans: list[str] = []
    for i in range(len(words)):
        spans.append(words[i])
        if i + 1 < len(words):
            spans.append(words[i] + words[i + 1])
        if i + 2 < len(words):
            spans.append(words[i] + words[i + 1] + words[i + 2])
    spans = [s for s in spans if len(s) >= 4]
    if not spans:
        return None
    best: tuple[float, Path] | None = None
    second = 0.0
    for folder in STANDARD_FOLDERS:
        root = home / folder
        if not root.is_dir() or root.is_symlink():
            continue
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for entry in entries[:500]:
            if entry.name.startswith(".") or entry.is_symlink():
                continue
            if entry.is_dir() and not allow_dirs:
                continue
            if not (entry.is_file() or entry.is_dir()):
                continue
            tokens = re.findall(r"[a-zA-Z]{3,}", entry.stem)
            score = 0.0
            for tok in tokens:
                for span in spans:
                    sim = phonetic_similarity(span, tok)
                    if sim > score:
                        score = sim
            if score < 0.8:
                continue
            if best is None or score > best[0]:
                if best is not None:
                    second = max(second, best[0])
                best = (score, entry)
            else:
                second = max(second, score)
    if best is None:
        return None
    if second and best[0] - second < 0.05 and best[0] < 0.99:
        return None
    return best[1]


def _resolve_target_file(
    query: str,
    home: Path,
    base: Path,
    *,
    allow_dirs: bool = False,
    exts: frozenset[str] | None = None,
) -> Path | None:
    cleaned = (query or "").strip().strip(".,!?\"'")
    if not cleaned:
        return None
    if _PRONOUN_RE.fullmatch(cleaned) or _PRONOUN_RE.search(cleaned) and len(cleaned.split()) <= 3:
        last = get_last_file_action_target(base)
        if last is not None and (exts is None or last.suffix.lower() in exts):
            return last
    # Exact filename match across standard folders and home
    for root in (home, *(home / f for f in STANDARD_FOLDERS)):
        if not root.is_dir():
            continue
        cand = root / cleaned
        if cand.is_symlink():
            # Return the symlink directly so _check_safe_path refuses it fail-closed instead of fuzzy-matching another file.
            return cand
        if cand.exists():
            if cand.is_file() or (allow_dirs and cand.is_dir()):
                if exts is None or cand.suffix.lower() in exts:
                    return cand
    if allow_dirs:
        folder = _resolve_folder_token(cleaned, home)
        if folder is not None and folder.is_dir():
            return folder
    enriched = _enrich_query_for_finder(cleaned)
    matches = fuzzy_find_user_files(enriched, home, exts=exts, limit=3)
    if matches:
        chosen = _prefer_modifier_match(cleaned, matches)
        p = Path(chosen["path"])
        if p.exists():
            return p
    phonetic = _phonetic_file_match(cleaned, home, allow_dirs=allow_dirs)
    if phonetic is not None:
        return phonetic
    # Fallback: check recent zip or continuity file if pronoun-like words appeared
    if _PRONOUN_RE.search(cleaned):
        last = get_last_file_action_target(base)
        if last is not None:
            return last
    return None


def _collision_free_path(path: Path, suffix_word: str = "_copy") -> Path:
    if not path.exists():
        return path
    stem, ext = path.stem, path.suffix
    cand = path.with_name(f"{stem}{suffix_word}{ext}")
    idx = 2
    while cand.exists():
        cand = path.with_name(f"{stem}{suffix_word}_{idx}{ext}")
        idx += 1
    return cand


def _sanitize_name(name: str) -> str:
    clean = (name or "").strip().strip(".,!?\"'")
    clean = re.sub(r"\s+(?:and\s+)?(?:overwrite|replace).*$", "", clean, flags=re.IGNORECASE).strip()
    if not clean or "/" in clean or "\\" in clean or clean in {".", ".."} or clean.startswith("."):
        return ""
    return clean


def _propose_confirmation(
    base: Path,
    *,
    home: Path,
    op: str,
    src: Path,
    dst: Path | None,
    summary: str,
    reply: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from sios.core.pending_confirm import set_pending_proposal

    meta: dict[str, Any] = {
        "op": op,
        "src": str(src),
        "dst": str(dst) if dst is not None else "",
        "home_dir": str(home),
    }
    if extra:
        meta.update(extra)
    set_pending_proposal(
        base,
        action="everyday_file_confirm",
        target_id=f"{op}:{src.name}",
        summary=summary,
        meta=meta,
    )
    return {
        "reply": reply,
        "intent": f"everyday_file_{op}_confirm",
        "tab": "files",
        "data": {"read_only": True, "mutated": False, "requires_confirm": True, "op": op, "src": str(src)},
    }


def _backup_to_trash(path: Path, base: Path) -> Path:
    trash_dir = base / "trash"
    trash_dir.mkdir(parents=True, exist_ok=True)
    ts = int(time.time())
    dest = _collision_free_path(trash_dir / f"{ts}_{path.name}", suffix_word="_old")
    shutil.move(str(path), str(dest))
    return dest


def _do_copy(src: Path, dst_dir: Path, home: Path, base: Path, *, allow_overwrite: bool = False) -> dict[str, Any]:
    err = _check_safe_path(src, home) or _check_safe_path(dst_dir, home, allow_top_dir=True)
    if err:
        return {"reply": err, "intent": "everyday_safety_refuse", "tab": "files", "data": {"blocked": True}}
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / src.name
    if dst.exists():
        if not allow_overwrite:
            return _propose_confirmation(
                base,
                home=home,
                op="copy_overwrite",
                src=src,
                dst=dst,
                summary=f"overwrite {dst.name} in {dst_dir.name}",
                reply=(
                    f"{dst.name} already exists in {dst_dir.name}. I won't overwrite it without asking — "
                    f"say 'yes' to replace it (a Rewind backup will be saved first) or 'no' to cancel."
                ),
            )
        backup = str(_backup_to_trash(dst, base))
    else:
        backup = ""
    shutil.copy2(str(src), str(dst))
    _record_action(base, op="copy", src=str(src), dst=str(dst), backup_path=backup, summary=f"Copied {src.name} to {dst_dir.name}")
    return {
        "reply": f"Copied {src.name} to {dst_dir.name} ({dst.name}). Say 'undo' to remove the copy.",
        "intent": "everyday_file_copy",
        "tab": "files",
        "data": {"read_only": False, "mutated": True, "src": str(src), "dst": str(dst)},
    }


def _do_duplicate(src: Path, home: Path, base: Path) -> dict[str, Any]:
    err = _check_safe_path(src, home)
    if err:
        return {"reply": err, "intent": "everyday_safety_refuse", "tab": "files", "data": {"blocked": True}}
    dst = _collision_free_path(src, suffix_word="_copy")
    shutil.copy2(str(src), str(dst))
    _record_action(base, op="duplicate", src=str(src), dst=str(dst), summary=f"Duplicated {src.name} as {dst.name}")
    return {
        "reply": f"Copied {src.name} to {dst.name} in {src.parent.name}. The original is unchanged. Say 'undo' to remove the copy.",
        "intent": "everyday_file_duplicate",
        "tab": "files",
        "data": {"read_only": False, "mutated": True, "src": str(src), "dst": str(dst)},
    }


def _do_move(
    src: Path,
    dst_dir: Path,
    home: Path,
    base: Path,
    *,
    created_dirs: list[str] | None = None,
    allow_overwrite: bool = False,
) -> dict[str, Any]:
    err = _check_safe_path(src, home) or _check_safe_path(dst_dir, home, allow_top_dir=True)
    if err:
        return {"reply": err, "intent": "everyday_safety_refuse", "tab": "files", "data": {"blocked": True}}
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / src.name
    if dst.resolve(strict=False) == src.resolve(strict=False):
        return {
            "reply": f"{src.name} is already in {dst_dir.name}. Nothing was changed.",
            "intent": "everyday_file_move",
            "tab": "files",
            "data": {"read_only": True, "mutated": False},
        }
    if dst.exists():
        if not allow_overwrite:
            return _propose_confirmation(
                base,
                home=home,
                op="move_overwrite",
                src=src,
                dst=dst,
                summary=f"overwrite {dst.name} in {dst_dir.name}",
                reply=(
                    f"{dst.name} already exists in {dst_dir.name}. I won't overwrite it without asking — "
                    f"say 'yes' to replace it (a Rewind backup will be saved first) or 'no' to cancel."
                ),
                extra={"created_dirs": list(created_dirs or [])},
            )
        backup = str(_backup_to_trash(dst, base))
    else:
        backup = ""
    shutil.move(str(src), str(dst))
    _record_action(
        base,
        op="move",
        src=str(src),
        dst=str(dst),
        created_dirs=created_dirs,
        backup_path=backup,
        summary=f"Moved {src.name} to {dst_dir.name}",
    )
    return {
        "reply": f"Moved {src.name} to {dst_dir.name}. Say 'undo' to put it back.",
        "intent": "everyday_file_move",
        "tab": "files",
        "data": {"read_only": False, "mutated": True, "src": str(src), "dst": str(dst)},
    }


def _do_rename(src: Path, new_name: str, home: Path, base: Path, *, allow_overwrite: bool = False) -> dict[str, Any]:
    err = _check_safe_path(src, home)
    if err:
        return {"reply": err, "intent": "everyday_safety_refuse", "tab": "files", "data": {"blocked": True}}
    clean = _sanitize_name(new_name)
    if not clean:
        return {
            "reply": "That doesn't look like a valid filename. Tell me a simple name without slashes.",
            "intent": "everyday_file_rename",
            "tab": "files",
            "data": {"read_only": True, "mutated": False},
        }
    if "." not in clean and src.suffix:
        clean = clean + src.suffix
    dst = src.with_name(clean)
    err_dst = _check_safe_path(dst, home)
    if err_dst:
        return {"reply": err_dst, "intent": "everyday_safety_refuse", "tab": "files", "data": {"blocked": True}}
    if dst.exists():
        if not allow_overwrite:
            return _propose_confirmation(
                base,
                home=home,
                op="rename_overwrite",
                src=src,
                dst=dst,
                summary=f"rename {src.name} to {dst.name} (replacing existing file)",
                reply=(
                    f"{dst.name} already exists in {src.parent.name}. I won't overwrite it without asking — "
                    f"say 'yes' to replace {dst.name} (a Rewind backup will be saved first) or 'no' to keep both."
                ),
            )
        backup = str(_backup_to_trash(dst, base))
    else:
        backup = ""
    shutil.move(str(src), str(dst))
    _record_action(
        base,
        op="rename",
        src=str(src),
        dst=str(dst),
        backup_path=backup,
        summary=f"Renamed {src.name} to {dst.name}",
    )
    return {
        "reply": f"Renamed {src.name} to {dst.name} in {src.parent.name}. Say 'undo' to change it back.",
        "intent": "everyday_file_rename",
        "tab": "files",
        "data": {"read_only": False, "mutated": True, "src": str(src), "dst": str(dst)},
    }


def _do_mkdir(folder_name: str, parent: Path, home: Path, base: Path) -> dict[str, Any]:
    clean = _sanitize_name(folder_name)
    if not clean:
        return {
            "reply": "Tell me a simple folder name without slashes.",
            "intent": "everyday_file_mkdir",
            "tab": "files",
            "data": {"read_only": True, "mutated": False},
        }
    dst = parent / clean
    err = _check_safe_path(dst, home)
    if err:
        return {"reply": err, "intent": "everyday_safety_refuse", "tab": "files", "data": {"blocked": True}}
    if dst.exists():
        return {
            "reply": f"Folder {clean} already exists in {parent.name}. Nothing was changed.",
            "intent": "everyday_file_mkdir",
            "tab": "files",
            "data": {"read_only": True, "mutated": False, "dst": str(dst)},
        }
    dst.mkdir(parents=True, exist_ok=True)
    _record_action(base, op="mkdir", src=str(parent), dst=str(dst), summary=f"Created folder {clean} in {parent.name}")
    return {
        "reply": f"Created folder {clean} in {parent.name}. Say 'undo' to remove it.",
        "intent": "everyday_file_mkdir",
        "tab": "files",
        "data": {"read_only": False, "mutated": True, "dst": str(dst)},
    }


def _do_zip(target: Path, home: Path, base: Path) -> dict[str, Any]:
    err = _check_safe_path(target, home, allow_top_dir=True)
    if err:
        return {"reply": err, "intent": "everyday_safety_refuse", "tab": "files", "data": {"blocked": True}}
    out_zip = _collision_free_path(target.parent / f"{target.stem if target.is_file() else target.name}.zip", suffix_word="_archive")
    count = 0
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if target.is_file():
            zf.write(target, arcname=target.name)
            count = 1
        else:
            for item in sorted(target.rglob("*")):
                if item.is_symlink() or not item.is_file() or any(p.startswith(".") for p in item.relative_to(target).parts):
                    continue
                if is_secret_path(item)[0]:
                    continue
                zf.write(item, arcname=str(item.relative_to(target)))
                count += 1
    _record_action(base, op="zip", src=str(target), dst=str(out_zip), summary=f"Zipped {target.name} to {out_zip.name}")
    return {
        "reply": f"Created zip archive {out_zip.name} ({count} file(s)). The originals are unchanged. Say 'undo' to remove the zip.",
        "intent": "everyday_file_zip",
        "tab": "files",
        "data": {"read_only": False, "mutated": True, "src": str(target), "dst": str(out_zip), "count": count},
    }


def _do_unzip(archive: Path, home: Path, base: Path) -> dict[str, Any]:
    err = _check_safe_path(archive, home)
    if err:
        return {"reply": err, "intent": "everyday_safety_refuse", "tab": "files", "data": {"blocked": True}}
    if not zipfile.is_zipfile(archive):
        return {
            "reply": f"{archive.name} is not a valid zip archive. Nothing was changed.",
            "intent": "everyday_file_unzip",
            "tab": "files",
            "data": {"read_only": True, "mutated": False},
        }
    extract_dir = _collision_free_path(archive.parent / archive.stem, suffix_word="_extracted")
    extract_dir.mkdir(parents=True, exist_ok=True)
    extract_res = extract_dir.resolve()
    count = 0
    with zipfile.ZipFile(archive, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            member_path = (extract_dir / info.filename).resolve(strict=False)
            if not member_path.is_relative_to(extract_res):
                continue
            if is_secret_path(member_path)[0]:
                continue
            member_path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_f, open(member_path, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)
            count += 1
    _record_action(base, op="unzip", src=str(archive), dst=str(extract_dir), summary=f"Extracted {archive.name} to {extract_dir.name}")
    return {
        "reply": f"Extracted {archive.name} into {extract_dir.name} ({count} file(s)). Say 'undo' to remove the extracted folder.",
        "intent": "everyday_file_unzip",
        "tab": "files",
        "data": {"read_only": False, "mutated": True, "src": str(archive), "dst": str(extract_dir), "count": count},
    }


def execute_confirmed_file_action(proposal: Any, base: Path, home_dir: Path | str | None = None) -> dict[str, Any]:
    """Execute a previously proposed trash or overwrite file action after explicit user confirmation."""
    meta = dict(getattr(proposal, "meta", None) or {})
    op = str(meta.get("op") or "")
    src = Path(str(meta.get("src") or ""))
    dst_str = str(meta.get("dst") or "")
    dst = Path(dst_str) if dst_str else None
    home = Path(home_dir) if home_dir is not None else Path.home()

    if not src.exists():
        return {
            "ok": False,
            "intent": "everyday_file_confirm_stale",
            "tab": "files",
            "reply": f"I couldn't find {src.name} anymore, so nothing was changed.",
            "data": {"read_only": True, "mutated": False},
        }
    if op == "trash":
        err = _check_safe_path(src, home)
        if err:
            return {"ok": False, "intent": "everyday_safety_refuse", "tab": "files", "reply": err, "data": {"blocked": True}}
        trashed = _backup_to_trash(src, base)
        _record_action(base, op="trash", src=str(src), dst=str(trashed), summary=f"Moved {src.name} to trash")
        return {
            "ok": True,
            "intent": "everyday_file_trash",
            "tab": "files",
            "reply": f"Moved {src.name} to the trash (not permanently deleted). Say 'undo' anytime to restore it.",
            "data": {"read_only": False, "mutated": True, "src": str(src), "dst": str(trashed)},
        }
    if op == "copy_overwrite" and dst is not None:
        res = _do_copy(src, dst.parent, home, base, allow_overwrite=True)
        return {"ok": True, **res}
    if op == "move_overwrite" and dst is not None:
        res = _do_move(src, dst.parent, home, base, created_dirs=list(meta.get("created_dirs") or []), allow_overwrite=True)
        return {"ok": True, **res}
    if op == "rename_overwrite" and dst is not None:
        res = _do_rename(src, dst.name, home, base, allow_overwrite=True)
        return {"ok": True, **res}
    return {
        "ok": False,
        "intent": "everyday_file_confirm_unknown",
        "tab": "files",
        "reply": "That file confirmation is no longer valid. Nothing was changed.",
        "data": {"read_only": True, "mutated": False},
    }


def undo_everyday_file_action(entry_id: str | None = None, *, sios_home: Path | str | None = None) -> dict[str, Any]:
    """Undo a recorded everyday file action cleanly for Rewind Hub."""
    base = Path(sios_home) if sios_home is not None else Path(os.environ.get("SIOS_HOME", Path.home() / ".sios"))
    entries = _load_history(base)
    target: dict[str, Any] | None = None
    for entry in reversed(entries):
        if entry.get("undone"):
            continue
        if entry_id and str(entry.get("id") or "") != entry_id:
            continue
        target = entry
        break
    if target is None:
        return {"ok": False, "message": "There is no recent file action to undo."}

    op = str(target.get("op") or "")
    src = Path(str(target.get("src") or ""))
    dst = Path(str(target.get("dst") or ""))
    backup = Path(str(target.get("backup_path") or "")) if target.get("backup_path") else None

    try:
        if op in {"copy", "duplicate", "zip"}:
            if dst.is_file():
                dst.unlink()
            if backup and backup.exists():
                shutil.move(str(backup), str(dst))
            msg = f"Undid {target.get('summary') or op}: removed {dst.name}."
        elif op in {"move", "rename"}:
            if dst.exists():
                src.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(dst), str(src))
            if backup and backup.exists():
                shutil.move(str(backup), str(dst))
            for d_str in reversed(list(target.get("created_dirs") or [])):
                dp = Path(d_str)
                if dp.is_dir():
                    try:
                        dp.rmdir()
                    except OSError:
                        pass
            msg = f"Undid {target.get('summary') or op}: restored {src.name} to {src.parent.name}."
        elif op == "mkdir":
            if dst.is_dir():
                try:
                    dst.rmdir()
                    msg = f"Undid folder creation: removed empty folder {dst.name}."
                except OSError:
                    msg = f"Kept folder {dst.name} because it is not empty."
            else:
                msg = f"Folder {dst.name} was already removed."
        elif op == "trash":
            if dst.exists():
                src.parent.mkdir(parents=True, exist_ok=True)
                restore_to = _collision_free_path(src, suffix_word="_restored") if src.exists() else src
                shutil.move(str(dst), str(restore_to))
                msg = f"Restored {restore_to.name} from trash to {restore_to.parent.name}."
            else:
                return {"ok": False, "message": f"Couldn't find {src.name} in trash anymore."}
        elif op == "unzip":
            if dst.is_dir():
                shutil.rmtree(str(dst))
            msg = f"Undid extraction: removed extracted folder {dst.name}."
        else:
            return {"ok": False, "message": f"Unsupported undo operation: {op}"}
    except OSError as exc:
        return {"ok": False, "message": f"Couldn't undo that file action: {exc}"}

    target["undone"] = True
    target["undone_ts"] = time.time()
    _save_history(base, entries)
    return {"ok": True, "undone": True, "message": msg, "entry_id": target.get("id")}


def looks_like_file_action(raw: str) -> bool:
    """Fast check for chat_router reconsideration."""
    return bool(_FILE_ACTION_VERB_RE.search((raw or "").lower())) or correct_file_action_typo(raw) is not None


def try_everyday_file_action(raw: str, low: str, home: Path, base: Path) -> dict[str, Any] | None:
    """Parse and execute a talk-to-your-PC file action (EN/FR/RU) with fail-closed safety."""
    raw = correct_file_action_typo(raw) or raw
    safety = check_file_action_safety(raw, home)
    if safety is not None:
        return safety

    text = (raw or "").strip()
    low_clean = re.sub(r"^(?:please|pls|now|can\s+you|could\s+you|s'il\s+te\s+pla[îi]t|пожалуйста)\s+", "", text, flags=re.IGNORECASE).strip()
    low_c = low_clean.lower()

    # 1. Trash / Delete -> ALWAYS confirm first, never permanent delete
    m_trash = re.match(
        r"^(?:(?:move|send|put)\s+(?P<t1>.+?)\s+(?:to|into|in)\s+(?:the\s+)?(?:trash|bin|rubbish|recycle\s*bin|corbeille)"
        r"|(?:delete|remove|trash|supprime|efface|удали|выбрось)\s+(?P<t2>.+?))[.!?]*$",
        low_clean,
        re.IGNORECASE,
    )
    if m_trash:
        target_q = (m_trash.group("t1") or m_trash.group("t2") or "").strip()
        # Don't hijack "uninstall / delete an app" or "delete all files"
        if re.search(r"\b(?:app|program|software|game|all\s+my\s+files|everything|home\s+folder)\b", target_q.lower()):
            return None
        target = _resolve_target_file(target_q, home, base)
        if target is None:
            return {
                "reply": f"I couldn't find '{target_q}' in your folders. Tell me the exact file name and I'll ask before moving it to the trash.",
                "intent": "everyday_file_trash_confirm",
                "tab": "files",
                "data": {"read_only": True, "mutated": False},
            }
        err = _check_safe_path(target, home)
        if err:
            return {"reply": err, "intent": "everyday_safety_refuse", "tab": "files", "data": {"blocked": True}}
        return _propose_confirmation(
            base,
            home=home,
            op="trash",
            src=target,
            dst=None,
            summary=f"move {target.name} to the trash",
            reply=(
                f"Do you want me to move {target.name} (from {target.parent.name}) to the trash? "
                f"It will not be permanently deleted and you can undo it anytime. Say 'yes' or 'no'."
            ),
        )

    # 2. Put <file> into a folder called <Folder> in <Parent>
    m_put = re.match(
        r"^(?:put|move|place|range|положи|перемести)\s+(?P<file>.+?)\s+"
        r"(?:into|in|to|dans|в)\s+(?:a\s+|an\s+|new\s+|un\s+|nouveau\s+|новую\s+)?(?:folder|directory|dossier|папку)\s+"
        r"""(?:called|named|nomm[ée]|под\s+названием)?\s*['"]?(?P<folder>[^'"\s][^'"]*?)['"]?"""
        r"(?:\s+(?:in|inside|under|dans|в)\s+(?P<parent>.+?))?[.!?]*$",
        low_clean,
        re.IGNORECASE,
    )
    if m_put:
        target = _resolve_target_file(m_put.group("file"), home, base)
        if target is None:
            return None
        folder_name = _sanitize_name(m_put.group("folder"))
        parent_raw = (m_put.group("parent") or "").strip()
        parent = _resolve_folder_token(parent_raw, home) if parent_raw else target.parent
        if parent is None:
            parent = target.parent
        if not folder_name:
            return None
        dst_dir = parent / folder_name
        created: list[str] = []
        if not dst_dir.exists():
            err = _check_safe_path(dst_dir, home)
            if err:
                return {"reply": err, "intent": "everyday_safety_refuse", "tab": "files", "data": {"blocked": True}}
            dst_dir.mkdir(parents=True, exist_ok=True)
            created.append(str(dst_dir))
        res = _do_move(target, dst_dir, home, base, created_dirs=created)
        if created and res.get("data", {}).get("mutated"):
            res["reply"] = f"Created folder {folder_name} in {parent.name} and moved {target.name} into it. Say 'undo' to put it back."
        return res

    # 3. Rename <file> to <new_name> (EN/FR/RU)
    m_ren = re.match(
        r"^(?:rename|renomme|renommer|переименуй|переименовать)\s+(?P<src>.+?)\s+(?:to|as|into|en|в)\s+(?P<dst>.+?)[.!?]*$",
        low_clean,
        re.IGNORECASE,
    )
    if m_ren:
        src_q = m_ren.group("src").strip()
        if re.match(r"^(?:all|every|tous|toutes|все)\b", src_q.lower()):
            return None
        src = _resolve_target_file(src_q, home, base)
        if src is None:
            return None
        return _do_rename(src, m_ren.group("dst"), home, base)

    # 4. Unzip / Extract (EN/FR/RU)
    m_unzip = re.match(
        r"^(?:unzip|extract|unpack|d[ée]compresse|d[ée]compresser|распакуй|распаковать)\s+(?P<src>.+?)[.!?]*$",
        low_clean,
        re.IGNORECASE,
    )
    if m_unzip:
        src = _resolve_target_file(m_unzip.group("src"), home, base, exts=frozenset({".zip"}))
        if src is None:
            src = _resolve_target_file(m_unzip.group("src"), home, base)
        if src is None:
            return {
                "reply": "I couldn't find a zip archive to extract. Tell me the name of the .zip file.",
                "intent": "everyday_file_unzip",
                "tab": "files",
                "data": {"read_only": True, "mutated": False},
            }
        return _do_unzip(src, home, base)

    # 5. Zip / Compress (EN/FR/RU)
    m_zip = re.match(
        r"^(?:zip|compress|archive|compresse|compresser|заархивируй|сжми|архивируй)\s+(?P<src>.+?)(?:\s+(?:into|as|to|en|в)\s+(?:a\s+)?zip(?:\s+file|\s+archive)?)?[.!?]*$",
        low_clean,
        re.IGNORECASE,
    )
    if m_zip:
        target = _resolve_target_file(m_zip.group("src"), home, base, allow_dirs=True)
        if target is None:
            return None
        return _do_zip(target, home, base)

    # 6. Duplicate / Make a copy of <file>
    m_dup = re.match(
        r"^(?:(?:make\s+a\s+copy\s+of|duplicate|duplique|dupliquer|fais\s+une\s+copie\s+de|сделай\s+копию)\s+(?P<src>.+?))[.!?]*$",
        low_clean,
        re.IGNORECASE,
    )
    if m_dup:
        src = _resolve_target_file(m_dup.group("src"), home, base)
        if src is None:
            return None
        return _do_duplicate(src, home, base)

    # 7. Copy <file> to/into <folder> (EN/FR/RU + typo 'coppy')
    m_copy = re.match(
        r"^(?:copy|coppy|cp|copie|copier|скопируй|скопировать)\s+(?P<src>.+?)\s+(?:into|to|in|dans|vers|sur|в|на)\s+(?P<dst>.+?)[.!?]*$",
        low_clean,
        re.IGNORECASE,
    )
    if m_copy:
        src = _resolve_target_file(m_copy.group("src"), home, base)
        dst_dir = _resolve_folder_token(m_copy.group("dst"), home)
        if src is not None and dst_dir is not None:
            return _do_copy(src, dst_dir, home, base)

    # 7b. Put <file> on/in <folder> ("put the recipe file on the desktop") = move there.
    m_put_on = re.match(
        r"^(?:put|place)\s+(?P<src>.+?)\s+(?:on|onto|in|into|inside)\s+(?P<dst>(?:the\s+|my\s+)?[\w '-]+?)[.!?]*$",
        low_clean,
        re.IGNORECASE,
    )
    if m_put_on and not re.search(r"\b(?:folder|directory)\s+(?:called|named)\b", low_clean, re.I):
        dst_dir = _resolve_folder_token(m_put_on.group("dst"), home)
        if dst_dir is not None:
            src = _resolve_target_file(m_put_on.group("src"), home, base)
            if src is not None and src.is_file():
                return _do_move(src, dst_dir, home, base)

    # 8. Move <file> to/into <folder> (EN/FR/RU)
    m_move = re.match(
        r"^(?:move|mv|d[ée]place|d[ée]placer|перемести|переместить|перенеси)\s+(?P<src>.+?)\s+(?:into|to|in|dans|vers|sur|в|на)\s+(?P<dst>.+?)[.!?]*$",
        low_clean,
        re.IGNORECASE,
    )
    if m_move:
        src = _resolve_target_file(m_move.group("src"), home, base)
        dst_dir = _resolve_folder_token(m_move.group("dst"), home)
        if src is not None and dst_dir is not None:
            return _do_move(src, dst_dir, home, base)

    # 9. Create / Make a folder (fallback if not handled by multilingual_fastpath)
    m_mkdir = re.match(
        r"^(?:create|make|new|cr[ée]e|cr[ée]er|создай)\s+(?:a\s+|an\s+|new\s+|un\s+|nouveau\s+|новую\s+)?(?:folder|directory|dossier|папку)\s+"
        r"""(?:called|named|nomm[ée]|под\s+названием)?\s*['"]?(?P<name>[^'"\s][^'"]*?)['"]?"""
        r"(?:\s+(?:in|inside|under|dans|в)\s+(?P<parent>.+?))?[.!?]*$",
        low_clean,
        re.IGNORECASE,
    )
    if m_mkdir:
        parent_raw = (m_mkdir.group("parent") or "").strip()
        parent = _resolve_folder_token(parent_raw, home) if parent_raw else (home / "Documents")
        if parent is not None:
            return _do_mkdir(m_mkdir.group("name"), parent, home, base)

    return None
