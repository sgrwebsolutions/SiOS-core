# SiOS Local File Intelligence & Everyday Organizer

SiOS indexes and organizes your personal files **100% locally** — zero cloud egress, zero background CPU spin, and full **Rewind** undo protection before any file moves.

## CLI Quick Reference

```bash
# Incrementally index a folder (SQLite FTS5, 0600 perms)
sios files index ~/Documents

# Natural-language search in English, French, or Russian
sios files search "find that invoice PDF from last month"
sios files search "trouve ma facture PDF"
sios files search "найди счёт PDF"

# Smart Downloads cleanup (dry-run by default; --apply creates a Rewind snapshot first)
sios files clean ~/Downloads
sios files clean ~/Downloads --apply

# 3-stage duplicate finder (size -> 4KB partial SHA-256 -> full SHA-256)
sios files dedup ~/Downloads
sios files dedup ~/Downloads --confirm

# Collision-safe EXIF/mtime photo rename (Rewind-backed)
sios files rename ~/Photos --apply

# Safe zip / tar.gz compression (no symlink escapes)
sios files compress ~/Photos ~/photos_backup.zip --format zip
```

## Privacy & Safety Guarantees
- **Zero cloud egress:** The index lives in `$SIOS_HOME/files/index.db` with `0600` permissions and is reported in your signed Weekly Privacy Receipt under `file_intelligence`.
- **Sensitive directories never indexed:** `.ssh`, `.gnupg`, `keys`, `sealed_keys`, `private`, `family_private`, hidden dotfiles, symlinks, and any pattern in `.siosignore`.
- **Rewind-first organization:** Every cleanup, dedup-to-trash, or batch rename creates a Rewind checkpoint before moving a single byte.
