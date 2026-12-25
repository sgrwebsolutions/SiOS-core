"""Natural-language EN/FR/RU intents for encrypted backups (ADR 0061)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from sios.backup.engine import BackupEngine

_PATTERNS: list[tuple[str, str]] = [
    ("backup_drill", r"restore drill|verify (my )?backups?|test (my )?backups?|vérifie (mes )?sauvegardes|проверь (мои )?бэкапы"),
    ("backup_phrase", r"recovery phrase|backup key|phrase de récupération|фраза восстановления"),
    ("backup_status", r"backup status|statut (des )?sauvegardes|статус (бэкап|резервн)"),
    ("backup_restore", r"(get back|restore|recover) .*(from |backup|last |yesterday|tuesday|monday|week)|récupère .* (de |mardi|hier|sauvegarde)|верни .* (за |вторник|вчера|бэкап)"),
    ("backup_now", r"back ?up (my )?(stuff|files|data|pc|documents)|sauvegarde (mes )?(fichiers|données)|сделай (бэкап|резервную копию)"),
]


def parse_backup_intent(text: str) -> tuple[str, str] | None:
    raw = (text or "").strip()
    lower = raw.lower()
    if not lower:
        return None
    lang = "en"
    if re.search(r"[а-яё]", lower):
        lang = "ru"
    elif re.search(r"[àâçéèêëîïôùûü]|\b(sauvegarde|récupère|mardi)\b", lower):
        lang = "fr"
    for name, pat in _PATTERNS:
        if re.search(pat, lower):
            return name, lang
    return None


def handle_backup_text(
    text: str,
    *,
    engine: BackupEngine | None = None,
    source_dirs: list[Path] | None = None,
    restore_dir: Path | None = None,
) -> dict[str, Any] | None:
    parsed = parse_backup_intent(text)
    if parsed is None:
        return None
    intent, _lang = parsed
    eng = engine or BackupEngine()
    if intent == "backup_now":
        dirs = source_dirs or [Path.home() / "Documents"]
        dirs = [d for d in dirs if d.exists()]
        if not dirs:
            return {"ok": True, "intent": intent, "message": "No source folder found yet. Create ~/Documents or pick a folder to back up."}
        rep = eng.backup(dirs, label="chat")
        return {"ok": rep.ok, "intent": intent, "message": rep.message, "report": rep.to_dict()}
    if intent == "backup_restore":
        dest = restore_dir or (Path.home() / "Restored")
        rep = eng.restore_by_chat_query(text, dest)
        return {"ok": rep.ok, "intent": intent, "message": rep.message, "report": rep.to_dict()}
    if intent == "backup_drill":
        rep = eng.run_restore_drill()
        return {"ok": rep.ok, "intent": intent, "message": rep.message, "report": rep.to_dict()}
    if intent == "backup_phrase":
        return {"ok": True, "intent": intent, "message": eng.recovery_card()}
    if intent == "backup_status":
        cfg = eng.load_config()
        snaps = eng.list_snapshots()
        return {
            "ok": True,
            "intent": intent,
            "message": f"Backups: {len(snaps)} snapshot(s). Latest: {cfg.get('last_snapshot_id') or 'none'}. Ants peer shards: {'on' if cfg.get('ants_peers_enabled') else 'off'}. Last drill: {cfg.get('last_drill_ok')}.",
            "status": cfg,
        }
    return None
