"""Action journal and trash: every state change is recorded and undoable where possible.

The journal lives in $SIOS_HOME/journal.jsonl. Deleted or overwritten files go
to $SIOS_HOME/trash/<entry-id>/ so "undo" can bring them back.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from sios.paths import ensure_home, sios_home


def journal_path() -> Path:
    ensure_home()
    return sios_home() / "journal.jsonl"


def trash_root() -> Path:
    root = sios_home() / "trash"
    root.mkdir(parents=True, exist_ok=True)
    return root


def read_entries() -> list[dict[str, Any]]:
    path = journal_path()
    if not path.is_file():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries


def _write_entries(entries: list[dict[str, Any]]) -> None:
    path = journal_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(e, sort_keys=True) + "\n" for e in entries), encoding="utf-8")
    os.replace(tmp, path)


def new_id() -> str:
    return datetime.now().strftime("%Y%m%dT%H%M%S") + f"-{time.time_ns() % 1_000_000:06d}"


def record(
    action: str,
    description: str,
    undo: dict[str, Any] | None,
    *,
    entry_id: str | None = None,
    request: str = "",
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append a journal entry. `undo` is None when the action cannot be undone."""
    entry: dict[str, Any] = {
        "id": entry_id or new_id(),
        "time": datetime.now().isoformat(timespec="seconds"),
        "action": action,
        "description": description,
        "undo": undo,
        "undone": False,
        "request": request,
    }
    if meta:
        entry.update(meta)
    
    with journal_path().open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")
    return entry


def move_to_trash(path: Path, entry_id: str) -> Path:
    """Move a file or folder into the trash for this entry and return its trash path."""
    dest_dir = trash_root() / entry_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / path.name
    counter = 1
    while dest.exists():
        dest = dest_dir / f"{counter}-{path.name}"
        counter += 1
    shutil.move(str(path), str(dest))
    return dest


def _restore_from_trash(trash: str, original: str) -> None:
    src = Path(trash)
    dst = Path(original)
    if not src.exists():
        raise FileNotFoundError(f"the saved copy of {dst.name} is missing")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        # Something new sits where the old file was; keep it aside in trash.
        move_to_trash(dst, new_id())
    shutil.move(str(src), str(dst))


def _wine_space_processes(target: Path) -> list[int]:
    """Find this user's processes that run inside one managed Wine space."""
    proc = Path("/proc")
    if not proc.is_dir():
        return []
    names = {str(target.absolute()), str(target.resolve())}
    prefixes = {os.path.join(n, "prefix").encode() for n in names}
    excluded = {os.getpid()}
    pid = os.getppid()
    while pid > 0 and pid not in excluded:
        excluded.add(pid)
        try:
            stat_fields = (proc / str(pid) / "stat").read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()
            pid = int(stat_fields[1])
        except (OSError, ValueError, IndexError):
            break
    found: list[int] = []
    try:
        entries = list(proc.iterdir())
    except OSError:
        return found
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid in excluded:
            continue
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            state = (entry / "stat").read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()[0]
            if state in {"Z", "X"}:
                continue
            env = (entry / "environ").read_bytes().split(b"\x00")
            wine_prefix = next((kv[len(b"WINEPREFIX="):] for kv in env if kv.startswith(b"WINEPREFIX=")), b"")
            if wine_prefix in prefixes:
                found.append(pid)
                continue
            cmd = (entry / "cmdline").read_bytes().decode("utf-8", errors="replace").split("\x00")
            if cmd and os.path.basename(cmd[0]) == "bwrap":
                for i in range(len(cmd) - 2):
                    if cmd[i] == "--bind" and cmd[i + 1] in names and cmd[i + 2] == cmd[i + 1]:
                        found.append(pid)
                        break
        except (OSError, IndexError):
            continue
    return found


def _signal_processes(pids: list[int], sig: int) -> None:
    import signal

    for pid in pids:
        fd = None
        try:
            if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
                fd = os.pidfd_open(pid)
                signal.pidfd_send_signal(fd, sig)
            else:
                os.kill(pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            pass
        finally:
            if fd is not None:
                os.close(fd)


def _stop_wine_space(target: Path) -> None:
    """Stop only the processes belonging to the Wine space being removed."""
    import signal

    for sig in (signal.SIGTERM, signal.SIGKILL):
        pids = _wine_space_processes(target)
        if not pids:
            return
        _signal_processes(pids, sig)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if not _wine_space_processes(target):
                return
            time.sleep(0.05)
    if _wine_space_processes(target):
        raise OSError("the Windows compatibility space is still in use")


def _remove_opener_folder(target: Path) -> None:
    """Remove an opener folder, retrying briefly if Wine was writing to it."""
    if target.is_symlink():
        raise ValueError("refusing to remove a symbolic link as an opener folder")
    wine_root = sios_home() / "opener" / "wine"
    is_wine_space = target.absolute().parent == wine_root.absolute() or target.parent.resolve() == wine_root.resolve()
    if is_wine_space and target.name == "_bases":
        raise ValueError("refusing to remove the shared Wine base")
    if is_wine_space:
        _stop_wine_space(target)
    for attempt in range(10):
        if not target.exists():
            return
        if target.is_symlink():
            raise ValueError("refusing to remove a symbolic link as an opener folder")
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
        for dirpath, dirnames, _ in os.walk(target, topdown=True, followlinks=False):
            for d in dirnames:
                dp = os.path.join(dirpath, d)
                if not os.path.islink(dp):
                    try:
                        os.chmod(dp, 0o700)
                    except OSError:
                        pass
        shutil.rmtree(target, ignore_errors=True)
        if not target.exists():
            return
        if is_wine_space:
            _stop_wine_space(target)
        time.sleep(0.1 * (attempt + 1) if attempt < 4 else 0.3)
    raise OSError("could not completely remove the folder")


def _apply_undo(undo: dict[str, Any]) -> str:
    kind = undo.get("type")
    if kind == "restore_trash":
        # Items that were deleted or overwritten.
        for item in reversed(undo.get("items") or []):
            _restore_from_trash(item["trash"], item["original"])
        for mv in reversed(undo.get("then_move_back") or []):
            src, dst = Path(mv["to"]), Path(mv["from"])
            if src.exists() and not dst.exists():
                shutil.move(str(src), str(dst))
        # Files or folders that were newly created by the action.
        for created in undo.get("created") or []:
            p = Path(created)
            if p.is_dir() and not any(p.iterdir()):
                p.rmdir()
            elif p.is_file():
                move_to_trash(p, new_id())
        return undo.get("message") or "Restored."
    if kind == "move_back":
        done = 0
        for mv in reversed(undo.get("moves") or []):
            src, dst = Path(mv["to"]), Path(mv["from"])
            if src.exists() and not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                done += 1
        for folder in undo.get("created_dirs") or []:
            p = Path(folder)
            if p.is_dir() and not any(p.iterdir()):
                p.rmdir()
        return undo.get("message") or f"Moved {done} item(s) back."
    if kind == "config":
        from sios.config import update_config

        update_config(**(undo.get("previous") or {}))
        return undo.get("message") or "Restored the previous setting."
    if kind == "opener_sim_package":
        from sios.opener.system import SimulatedSystem

        pkg = str(undo.get("package"))
        sim = SimulatedSystem()
        state = sim._state()
        state["installed"] = [p for p in state.get("installed", []) if p != pkg]
        sim._save(state)
        return f"{pkg} was removed."
    if kind == "opener_wine_prefix":
        target = Path(str(undo.get("path", "")))
        root = sios_home() / "wine-prefixes"
        try:
            target.resolve().relative_to(root.resolve())
        except ValueError:
            raise ValueError("that Wine prefix is not managed by SiOS")
        if target == root.resolve():
            raise ValueError("refusing to remove the Wine prefix root")
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        alt = target.parent / f"{target.name}-alt"
        if alt.is_dir():
            shutil.rmtree(alt, ignore_errors=True)
        return undo.get("message") or f"Removed Wine prefix {target.name}."
    if kind == "opener_folder":
        target = Path(str(undo.get("path", "")))
        root = sios_home() / "opener"
        try:
            target.resolve().relative_to(root.resolve())
        except ValueError:
            raise ValueError("that folder is not managed by SiOS")
        if target.resolve() == root.resolve():
            raise ValueError("refusing to remove the opener root")
        if target.is_dir():
            _remove_opener_folder(target)
        return undo.get("message") or "Removed."
    if kind == "hive_snapshot":
        from sios.improve import rollback_to

        if rollback_to(str(undo.get("snapshot_id", ""))):
            return undo.get("message") or "Restored the previous version."
        raise ValueError("the saved version is missing")
    if kind == "package":
        from sios.toolkit import package_undo

        return package_undo(undo)
    if kind == "quick_setting":
        from sios.config import load_config, update_config

        key = str(undo.get("key", ""))
        prev = undo.get("previous")
        if not key or prev is None:
            raise ValueError("the previous setting was not saved")
        qs = dict(load_config().get("quick_settings") or {})
        qs[key] = prev
        if key == "bluetooth_enabled" and "previous_device" in undo:
            qs["bluetooth_device"] = undo["previous_device"]
        if key == "volume_pct" and "previous_muted" in undo:
            qs["muted"] = undo["previous_muted"]
        update_config(quick_settings=qs)
        return undo.get("message") or "Restored the previous setting."
    if kind == "goal_step":
        from sios.goals.system import undo_goal_step

        return undo_goal_step(undo)
    if kind == "task_chain":
        for item in reversed(undo.get("trash_items") or []):
            _restore_from_trash(item["trash"], item["original"])
        for mv in reversed(undo.get("moves") or []):
            src, dst = Path(mv["to"]), Path(mv["from"])
            if src.exists() and not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
        for folder in reversed(undo.get("created_dirs") or []):
            p = Path(folder)
            if p.is_dir() and not any(p.iterdir()):
                p.rmdir()
        rem_ids = list(undo.get("reminder_ids") or [])
        if rem_ids:
            from sios.core.timers_reminders import cancel_timer_or_reminder

            bdir = Path(str(undo.get("base_dir"))) if undo.get("base_dir") else None
            for rid in rem_ids:
                cancel_timer_or_reminder(item_id=str(rid), base_dir=bdir)
        return undo.get("message") or "Undid the completed task chain steps."
    raise ValueError("I do not know how to undo that.")


def undo_last() -> str:
    """Undo the most recent action that can be undone."""
    try:
        from sios.self_improve.observe import record_signal

        record_signal("user_undo", "journal.undo_last", ok=True)
    except Exception:
        pass
    entries = read_entries()
    skipped: list[str] = []
    for index in range(len(entries) - 1, -1, -1):
        entry = entries[index]
        if entry.get("undone") or entry.get("action") == "undo":
            continue
        if not entry.get("undo"):
            skipped.append(entry.get("description", "an action"))
            continue
        try:
            message = _apply_undo(entry["undo"])
        except Exception as exc:  # Keep the chat alive.
            return f"I could not undo '{entry.get('description')}': {exc}."
        entries[index]["undone"] = True
        _write_entries(entries)
        record("undo", f"Undid: {entry.get('description')}", None)
        return f"Undone: {entry.get('description')}. {message}".strip()
    if skipped:
        return "The last actions can't be undone (" + "; ".join(skipped[:3]) + ")."
    return "There is nothing to undo."


def undo_goal(goal_ref: str) -> str:
    """Roll back every journaled step tagged with a goal run id, goal_id, or target name in reverse order."""
    needle = (goal_ref or "").strip().lower()
    if not needle:
        return "Which goal should I undo?"
    entries = read_entries()
    matched_indices: list[int] = []
    for idx, entry in enumerate(entries):
        if entry.get("undone") or entry.get("action") == "undo" or not entry.get("undo"):
            continue
        run_id = str(entry.get("goal_run_id") or "").lower()
        gid = str(entry.get("goal_id") or "").lower()
        target = str(entry.get("goal_target") or "").lower()
        req = str(entry.get("request") or "").lower()
        if (
            needle == run_id
            or needle == gid
            or (target and (needle in target or target in needle))
            or (run_id and needle in req)
        ):
            matched_indices.append(idx)

    if not matched_indices:
        return f"I found no undoable changes for '{goal_ref}'."

    undone_count = 0
    errors: list[str] = []
    for idx in reversed(matched_indices):
        entry = entries[idx]
        try:
            _apply_undo(entry["undo"])
            entries[idx]["undone"] = True
            undone_count += 1
        except Exception as exc:
            errors.append(f"{entry.get('description')}: {exc}")
    _write_entries(entries)
    record("undo", f"Undid goal '{goal_ref}' ({undone_count} step(s))", None)
    if errors:
        return f"Undid {undone_count} step(s) for '{goal_ref}', with {len(errors)} issue(s): {'; '.join(errors[:2])}."
    return f"Undone: rolled back all {undone_count} step(s) for '{goal_ref}'."




def undo_entry(entry_id: str) -> tuple[bool, str]:
    """Undo a specific journal entry by its ID."""
    entries = read_entries()
    for idx, entry in enumerate(entries):
        if str(entry.get("id") or "") == str(entry_id):
            if entry.get("undone"):
                return False, "Already undone."
            if not entry.get("undo"):
                return False, "Entry is not undoable."
            try:
                msg = _apply_undo(entry["undo"])
            except Exception as exc:
                return False, f"Undo failed: {exc}"
            entries[idx]["undone"] = True
            _write_entries(entries)
            return True, msg
    return False, f"Entry '{entry_id}' not found."


def recent(limit: int = 10) -> list[dict[str, Any]]:
    return [e for e in read_entries() if e.get("action") != "undo"][-limit:]


def format_recent(limit: int = 10) -> str:
    items = recent(limit)
    if not items:
        return "I have not changed anything yet."
    lines = []
    for e in items:
        mark = " (undone)" if e.get("undone") else ""
        can = "" if e.get("undo") else " [cannot undo]"
        lines.append(f"{e.get('time')}: {e.get('description')}{mark}{can}")
    return "Recent changes:\n" + "\n".join(lines)
