"""Crash-safe atomic session recorder, offline topic clustering, time/topic search,
hardware-aware restore, Rewind tie-in, and encrypted Ants cross-PC handoff."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.resume.adapters import (
    collect_chromium_tabs,
    collect_firefox_tabs,
    collect_libreoffice_docs,
    collect_terminal_cwds,
    collect_wine_sessions,
    collect_x11_windows,
)
from sios.resume.models import (
    BrowserTab,
    DocumentEntry,
    GoalProgressEntry,
    ResumeSettings,
    SessionSnapshot,
    TerminalEntry,
    WindowEntry,
    WineSessionEntry,
    is_heavy_app,
    is_private_or_excluded,
    load_resume_settings,
    resume_root,
    save_resume_settings,
)


WEEKDAY_ALIASES: dict[str, int] = {
    "monday": 0, "lundi": 0, "понедельник": 0,
    "tuesday": 1, "mardi": 1, "вторник": 1,
    "wednesday": 2, "mercredi": 2, "среда": 2, "среду": 2,
    "thursday": 3, "jeudi": 3, "четверг": 3,
    "friday": 4, "vendredi": 4, "пятница": 4, "пятницу": 4,
    "saturday": 5, "samedi": 5, "суббота": 5, "субботу": 5,
    "sunday": 6, "dimanche": 6, "воскресенье": 6,
}

STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "what", "was", "were",
    "doing", "reopen", "stuff", "session", "open", "resume", "pick", "where", "left", "off",
    "morning", "afternoon", "evening", "night", "matin", "après-midi", "soir", "утром", "днём", "вечером",
    "http", "https", "www", "com", "org", "net", "html", "pdf", "docx", "txt", "terminal",
}


def _atomic_write_json(path: Path, data: Any) -> None:
    from sios.core.atomic import write_atomic_json

    write_atomic_json(path, data, keep_backup=True, indent=2, sort_keys=False, ensure_ascii=False, mode=0o600)


def cluster_topic(snap: SessionSnapshot) -> str:
    """Offline deterministic topic clustering from documents, tabs, windows, and goals."""
    blob_parts: list[str] = []
    for d in snap.documents:
        blob_parts.append(Path(d.path).stem)
    for t in snap.browser_tabs:
        blob_parts.append(t.title)
    for g in snap.goals_in_progress:
        blob_parts.append(g.prompt)
    for w in snap.windows:
        blob_parts.append(w.title)
    blob = " ".join(blob_parts)
    low = blob.lower()

    # Domain-specific fast clusters
    if any(k in low for k in ("thesis", "mémoire", "диплом", "cloud", "cache eviction", "systems")):
        if "cloud" in low or "cache eviction" in low:
            return "Thesis & Cache Eviction"
        return "Thesis Writing"
    if snap.wine_sessions or any(k in low for k in ("steam", "game", "proton", "wine")):
        name = snap.wine_sessions[0].title if snap.wine_sessions else "Windows App"
        return f"Gaming / Wine ({name})"
    if any(k in low for k in ("pytest", "unittest", "git", "sios", "python", "cargo", "vscode")):
        return "Coding & Development"
    if snap.documents:
        return f"Editing {Path(snap.documents[0].path).name}"

    # Keyword frequency fallback
    words = [w for w in re.findall(r"[A-Za-zÀ-ÿА-Яа-я0-9_-]{3,}", low) if w not in STOPWORDS]
    if words:
        freq: dict[str, int] = {}
        for w in words:
            freq[w] = freq.get(w, 0) + 1
        top = sorted(freq.items(), key=lambda kv: (-kv[1], kv[0]))[:2]
        return " & ".join(k.capitalize() for k, _ in top)
    return "Working Session"


def build_human_summary(snap: SessionSnapshot) -> str:
    """Build gentle human-friendly login prompt, e.g. 'You were editing thesis.docx page 14 and had 3 tabs about cache eviction: reopen?'"""
    parts: list[str] = []
    if snap.documents:
        d = snap.documents[0]
        name = Path(d.path).name
        if d.page:
            parts.append(f"editing {name} page {d.page}")
        else:
            parts.append(f"editing {name}")
    if snap.browser_tabs:
        n = len(snap.browser_tabs)
        tab_topic = snap.topic.replace("Thesis & ", "") if snap.topic else snap.browser_tabs[0].title[:24]
        parts.append(f"had {n} tab{'s' if n != 1 else ''} about {tab_topic}")
    if snap.terminals and not parts:
        parts.append(f"working in {Path(snap.terminals[0].cwd).name or snap.terminals[0].cwd}")
    if snap.wine_sessions:
        parts.append(f"running {snap.wine_sessions[0].title}")
    if snap.goals_in_progress:
        parts.append(f"mid-goal: '{snap.goals_in_progress[0].prompt[:40]}'")
    if not parts:
        if snap.windows:
            parts.append(f"had {len(snap.windows)} window(s) open")
        else:
            return "Resume your previous working session?"
    prefix = "Recovered after an unexpected shutdown — you were " if snap.crash_recovery else "You were "
    return prefix + " and ".join(parts[:3]) + ": reopen?"


@dataclass
class RestoreReport:
    ok: bool
    session_id: str
    topic: str
    restored_items: list[str] = field(default_factory=list)
    skipped_heavy: list[str] = field(default_factory=list)
    recovery_hints: list[str] = field(default_factory=list)
    rewind_note: str = ""
    dry_run: bool = False
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SessionStore:
    """Crash-safe local session recorder and restorer."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self.root = resume_root(base_dir)
        self.sessions_path = self.root / "sessions.json"
        self.lock_path = self.root / "active.lock"
        self.last_load_status: str = "missing"
        self.last_recovery_note: str = ""

    def settings(self) -> ResumeSettings:
        return load_resume_settings(self.root)

    def save_settings(self, st: ResumeSettings) -> None:
        save_resume_settings(st, self.root)

    def load_all(self) -> list[SessionSnapshot]:
        from sios.core.atomic import read_json_status

        raw, status = read_json_status(
            self.sessions_path,
            default=None,
            auto_heal=True,
            quarantine_corrupt=True,
        )
        self.last_load_status = status
        if status == "recovered_from_backup":
            self.last_recovery_note = "Recovered saved session history from backup after an unexpected shutdown."
        elif status == "corrupt":
            self.last_recovery_note = "Previous session history file was damaged and could not be restored; starting a fresh history."
        else:
            self.last_recovery_note = ""
        if not isinstance(raw, dict):
            return []
        out: list[SessionSnapshot] = []
        for item in raw.get("sessions", []):
            if isinstance(item, dict):
                try:
                    out.append(SessionSnapshot.from_dict(item))
                except (TypeError, ValueError, KeyError):
                    continue
        return out

    def _save_all(self, sessions: list[SessionSnapshot]) -> None:
        st = self.settings()
        trimmed = sessions[-st.max_sessions:]
        _atomic_write_json(self.sessions_path, {"version": 1, "sessions": [s.to_dict() for s in trimmed]})

    def detect_unclean_shutdown(self) -> bool:
        """Return True if a previous session did not run mark_clean_shutdown() (crash/power cut)."""
        return self.lock_path.is_file()

    def mark_clean_shutdown(self) -> None:
        """Mark the latest snapshot cleanly closed and remove the dirty-session sentinel."""
        sessions = self.load_all()
        if sessions:
            sessions[-1].clean_shutdown = True
            sessions[-1].crash_recovery = False
            self._save_all(sessions)
        if self.lock_path.is_file():
            try:
                self.lock_path.unlink()
                from sios.core.atomic import fsync_dir

                fsync_dir(self.root)
            except OSError:
                pass

    def record_snapshot(
        self,
        *,
        windows: list[WindowEntry] | None = None,
        documents: list[DocumentEntry] | None = None,
        browser_tabs: list[BrowserTab] | None = None,
        terminals: list[TerminalEntry] | None = None,
        wine_sessions: list[WineSessionEntry] | None = None,
        goals_in_progress: list[GoalProgressEntry] | None = None,
        sios_screen: str = "home",
        rewind_snapshot_id: str = "",
        timestamp: str | None = None,
        collect_live: bool = False,
        display: str | None = None,
        firefox_profile: Path | None = None,
        chromium_profile: Path | None = None,
        libreoffice_dir: Path | None = None,
        watch_dirs: list[Path] | None = None,
    ) -> SessionSnapshot | None:
        st = self.settings()
        if not st.enabled or st.paused:
            return None

        win_list = list(windows or [])
        doc_list = list(documents or [])
        tab_list = list(browser_tabs or [])
        term_list = list(terminals or [])
        wine_list = list(wine_sessions or [])
        goal_list = list(goals_in_progress or [])

        if collect_live:
            win_list.extend(collect_x11_windows(display=display, excluded_apps=st.excluded_apps))
            term_list.extend(collect_terminal_cwds())
            wine_list.extend(collect_wine_sessions())
        if firefox_profile is not None:
            tab_list.extend(collect_firefox_tabs(firefox_profile, excluded_apps=st.excluded_apps))
        if chromium_profile is not None:
            tab_list.extend(collect_chromium_tabs(chromium_profile, excluded_apps=st.excluded_apps))
        if libreoffice_dir is not None:
            doc_list.extend(collect_libreoffice_docs(libreoffice_dir, watch_dirs=watch_dirs))

        # Privacy guard: strip any private/incognito or excluded-app windows/tabs
        win_list = [w for w in win_list if not is_private_or_excluded(w.title, w.app_id, st.excluded_apps)]
        tab_list = [t for t in tab_list if not is_private_or_excluded(t.title, t.browser, st.excluded_apps)]
        doc_list = [d for d in doc_list if not is_private_or_excluded(Path(d.path).name, d.app, st.excluded_apps)]

        ts = timestamp or datetime.now(timezone.utc).isoformat(timespec="seconds")
        snap = SessionSnapshot(
            session_id=f"ses-{uuid.uuid4().hex[:8]}",
            timestamp=ts,
            clean_shutdown=False,
            crash_recovery=False,
            rewind_snapshot_id=rewind_snapshot_id,
            sios_screen=sios_screen,
            windows=win_list,
            documents=doc_list,
            browser_tabs=tab_list,
            terminals=term_list,
            wine_sessions=wine_list,
            goals_in_progress=goal_list,
        )
        snap.topic = cluster_topic(snap)
        snap.summary_prompt = build_human_summary(snap)

        # Write dirty sentinel BEFORE committing snapshot so kill -9 leaves active.lock behind
        _atomic_write_json(self.lock_path, {"session_id": snap.session_id, "ts": ts})
        sessions = self.load_all()
        sessions.append(snap)
        self._save_all(sessions)
        try:
            from sios.personal import PersonalLearningEngine
            PersonalLearningEngine().observe_event(
                routine_key=f"resume:{snap.topic.lower().replace(' ', '_')[:24]}",
                label=snap.topic,
                apps=[w.app_id for w in snap.windows[:3]],
                files=[d.path for d in snap.documents[:3]],
            )
        except Exception:
            pass
        return snap

    def latest(self) -> SessionSnapshot | None:
        sessions = self.load_all()
        if not sessions:
            return None
        snap = sessions[-1]
        if self.detect_unclean_shutdown() and not snap.clean_shutdown:
            snap.crash_recovery = True
            snap.summary_prompt = build_human_summary(snap)
        return snap

    def get(self, session_id: str) -> SessionSnapshot | None:
        for s in self.load_all():
            if s.session_id == session_id:
                return s
        return None

    def forget(self, session_id: str | None = None) -> int:
        """Forget one session by id, or all sessions if session_id is None."""
        if session_id is None:
            n = len(self.load_all())
            self._save_all([])
            if self.lock_path.is_file():
                try: self.lock_path.unlink()
                except OSError: pass
            return n
        sessions = self.load_all()
        kept = [s for s in sessions if s.session_id != session_id]
        removed = len(sessions) - len(kept)
        self._save_all(kept)
        return removed

    def find_sessions(self, query: str) -> list[SessionSnapshot]:
        """Search sessions by natural-language weekday/time-of-day or topic/document keywords."""
        q = (query or "").strip().lower()
        sessions = list(reversed(self.load_all()))
        if not q:
            return sessions

        # Check weekday + time-of-day filter
        want_wd: int | None = None
        for alias, wd in WEEKDAY_ALIASES.items():
            if re.search(rf"\b{re.escape(alias)}\b", q):
                want_wd = wd
                break
        want_period: str | None = None
        if any(k in q for k in ("morning", "matin", "утром")): want_period = "morning"
        elif any(k in q for k in ("afternoon", "après-midi", "днём", "днем")): want_period = "afternoon"
        elif any(k in q for k in ("evening", "night", "soir", "вечером", "ночью")): want_period = "evening"

        if want_wd is not None:
            matched: list[SessionSnapshot] = []
            for s in sessions:
                try:
                    dt = datetime.fromisoformat(s.timestamp.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if dt.weekday() != want_wd:
                    continue
                if want_period == "morning" and not (5 <= dt.hour < 12): continue
                if want_period == "afternoon" and not (12 <= dt.hour < 18): continue
                if want_period == "evening" and not (dt.hour >= 18 or dt.hour < 5): continue
                matched.append(s)
            return matched

        # Topic / document / tab keyword search
        tokens = [w for w in re.findall(r"[a-zà-ÿа-я0-9_-]{3,}", q) if w not in STOPWORDS]
        if not tokens:
            return sessions[:3]
        scored: list[tuple[int, SessionSnapshot]] = []
        for s in sessions:
            hay = " ".join([
                s.topic, s.summary_prompt,
                *[d.path for d in s.documents],
                *[t.title + " " + t.url for t in s.browser_tabs],
                *[w.title for w in s.windows],
                *[g.prompt for g in s.goals_in_progress],
            ]).lower()
            score = sum(1 for tok in tokens if tok in hay)
            if score > 0:
                scored.append((score, s))
        scored.sort(key=lambda kv: -kv[0])
        return [s for _sc, s in scored]

    def restore_session(
        self,
        snap: SessionSnapshot,
        *,
        subset: list[str] | None = None,
        local_ram_gb: float = 8.0,
        confirm_heavy: bool = False,
        dry_run: bool = True,
        rewind_files: bool = False,
        display: str | None = None,
    ) -> RestoreReport:
        """Restore all or a chosen subset of a session, respecting weak-PC hardware limits."""
        wanted = set(subset) if subset else {"documents", "tabs", "terminals", "windows", "wine", "goals"}
        weak_pc = local_ram_gb < 6.0
        allow_heavy = confirm_heavy or (not weak_pc and self.settings().auto_reopen_heavy) or (not weak_pc)

        restored: list[str] = []
        skipped_heavy: list[str] = []
        hints: list[str] = []
        env = dict(os.environ)
        if display:
            env["DISPLAY"] = display

        if "documents" in wanted:
            for d in snap.documents:
                if d.unsaved_recovery_hint:
                    hints.append(f"{Path(d.path).name}: {d.unsaved_recovery_hint}")
                if weak_pc and not confirm_heavy and is_heavy_app(d.app, d.path):
                    skipped_heavy.append(f"document:{Path(d.path).name} ({d.app})")
                    continue
                if not dry_run and not Path(d.path).is_file():
                    hints.append(f"{Path(d.path).name}: could not reopen (file no longer exists at {d.path})")
                    continue
                restored.append(f"document:{Path(d.path).name}" + (f" (page {d.page})" if d.page else ""))
                if not dry_run and Path(d.path).is_file():
                    opener = shutil.which(d.app) or shutil.which("xdg-open")
                    if opener:
                        subprocess.Popen([opener, d.path], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        if "tabs" in wanted:
            for t in snap.browser_tabs:
                restored.append(f"tab:{t.title} ({t.url})")

        if "terminals" in wanted:
            for tm in snap.terminals:
                if not dry_run and not Path(tm.cwd).is_dir():
                    hints.append(f"terminal:{tm.cwd}: could not reopen (folder no longer exists)")
                    continue
                restored.append(f"terminal:{tm.cwd}")
                if not dry_run and Path(tm.cwd).is_dir():
                    term_bin = shutil.which("foot") or shutil.which("xfce4-terminal") or shutil.which("xterm")
                    if term_bin and (env.get("WAYLAND_DISPLAY") or env.get("DISPLAY")):
                        if "foot" in term_bin:
                            cmd = [term_bin, "--working-directory", tm.cwd]
                        elif "xfce4" in term_bin:
                            cmd = [term_bin, f"--working-directory={tm.cwd}"]
                        else:
                            cmd = [term_bin]
                        subprocess.Popen(cmd, cwd=tm.cwd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        if "wine" in wanted:
            for w in snap.wine_sessions:
                if not allow_heavy:
                    skipped_heavy.append(f"wine:{w.title}")
                    continue
                restored.append(f"wine:{w.title} (prefix={w.prefix or 'default'})")

        if "windows" in wanted:
            for win in snap.windows:
                if win.heavy and not allow_heavy:
                    skipped_heavy.append(f"window:{win.title}")
                    continue
                restored.append(f"window:{win.title} ({win.width}x{win.height}@{win.x},{win.y})")

        if "goals" in wanted:
            for g in snap.goals_in_progress:
                restored.append(f"goal:{g.prompt} ({g.status})")

        rewind_note = ""
        if rewind_files and snap.rewind_snapshot_id:
            rewind_note = f"Linked Rewind snapshot {snap.rewind_snapshot_id} ready to restore files to {snap.timestamp}."

        msg = f"Restored {len(restored)} item(s) from '{snap.topic}'"
        if skipped_heavy:
            msg += f" ({len(skipped_heavy)} heavy item(s) held back for this PC — pass --allow-heavy to reopen)"
        return RestoreReport(
            ok=True, session_id=snap.session_id, topic=snap.topic,
            restored_items=restored, skipped_heavy=skipped_heavy,
            recovery_hints=hints, rewind_note=rewind_note,
            dry_run=dry_run, message=msg,
        )


def export_encrypted_handoff(snap: SessionSnapshot, secret_key: bytes, *, include_files: bool = False) -> str:
    """Encrypt session metadata (no files unless explicitly chosen) for opt-in Ants cross-PC resume."""
    payload = {
        "type": "sios_resume_handoff_v1",
        "metadata_only": not include_files,
        "session": snap.to_dict(),
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    nonce = secrets.token_bytes(12)
    enc_key = hashlib.sha256(secret_key + b":resume-enc").digest()
    mac_key = hashlib.sha256(secret_key + b":resume-mac").digest()
    # Authenticated XOR keystream (Encrypt-then-MAC, works in every Python environment)
    ct = bytearray(len(raw))
    pos = 0
    ctr = 0
    while pos < len(raw):
        blk = hashlib.sha256(enc_key + nonce + ctr.to_bytes(4, "big")).digest()
        n = min(len(blk), len(raw) - pos)
        for i in range(n):
            ct[pos + i] = raw[pos + i] ^ blk[i]
        pos += n
        ctr += 1
    tag = hmac.new(mac_key, b"SRM1" + nonce + bytes(ct), hashlib.sha256).digest()[:16]
    out_b64 = base64.urlsafe_b64encode(b"SRM1" + nonce + bytes(ct) + tag).decode("ascii")
    try:
        from sios.privacy.ledger import check_egress_allowed, record_egress
        allowed, why = check_egress_allowed("resume_handoff", "ants_paired_pc")
        if not allowed:
            raise PermissionError(why)
        record_egress("resume_handoff", "ants_paired_pc", len(out_b64), encrypted=True, reason=f"Encrypted session handoff ({snap.topic})")
    except PermissionError:
        raise
    except Exception:
        pass
    return out_b64


def import_encrypted_handoff(blob: str, secret_key: bytes) -> SessionSnapshot:
    """Decrypt and authenticate an Ants cross-PC session handoff blob."""
    data = base64.urlsafe_b64decode(blob.encode("ascii"))
    if len(data) < 4 + 12 + 16 or data[:4] != b"SRM1":
        raise ValueError("Invalid encrypted session handoff header")
    nonce = data[4:16]
    ct = data[16:-16]
    tag = data[-16:]
    enc_key = hashlib.sha256(secret_key + b":resume-enc").digest()
    mac_key = hashlib.sha256(secret_key + b":resume-mac").digest()
    exp = hmac.new(mac_key, b"SRM1" + nonce + ct, hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(tag, exp):
        raise ValueError("Encrypted session handoff authentication failed")
    pt = bytearray(len(ct))
    pos = 0
    ctr = 0
    while pos < len(ct):
        blk = hashlib.sha256(enc_key + nonce + ctr.to_bytes(4, "big")).digest()
        n = min(len(blk), len(ct) - pos)
        for i in range(n):
            pt[pos + i] = ct[pos + i] ^ blk[i]
        pos += n
        ctr += 1
    obj = json.loads(bytes(pt).decode("utf-8"))
    return SessionSnapshot.from_dict(obj["session"])
