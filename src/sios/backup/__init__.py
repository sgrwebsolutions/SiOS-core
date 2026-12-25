"""Encrypted, deduplicated, resumable backups for SiOS (ADR 0061)."""

from sios.backup.engine import (
    BackupEngine,
    BackupReport,
    RestoreDrillReport,
    RestoreReport,
    backup_privacy_receipt_section,
)
from sios.backup.erasure import Shard, decode_shards, encode_shards
from sios.backup.intents import handle_backup_text, parse_backup_intent
from sios.backup.keys import (
    BackupKeyMaterial,
    decode_recovery_phrase,
    derive_subkeys,
    encode_recovery_phrase,
    format_recovery_card,
    generate_master_key,
)

__all__ = [
    "BackupEngine",
    "BackupKeyMaterial",
    "BackupReport",
    "RestoreDrillReport",
    "RestoreReport",
    "Shard",
    "backup_privacy_receipt_section",
    "decode_recovery_phrase",
    "decode_shards",
    "derive_subkeys",
    "encode_recovery_phrase",
    "encode_shards",
    "format_recovery_card",
    "generate_master_key",
    "handle_backup_text",
    "parse_backup_intent",
]
