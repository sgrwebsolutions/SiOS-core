# SiOS Secret-Safe Clipboard, Workspaces, Focus Modes & Local Automations

All clipboard history, workspace snapshots, focus modes, and local automations run **100% locally** with zero cloud egress, `KeySealManager` sealing at rest, and **Rewind** undo protection.

## CLI Quick Reference

```bash
# Secret-safe clipboard (auto-skips passwords, credit cards, keys, JWTs, API tokens)
sios clipboard add "https://example.org/project-alpha-guide"
sios clipboard search "what was that link I copied?"
sios clipboard pin
sios clipboard clear

# Named workspaces (linked to SiOS Resume) & Focus / Gaming modes
sios workspace save "ProjectAlpha setup" --apps firefox libreoffice --folder ~/ProjectAlpha
sios workspace switch "ProjectAlpha setup"
sios workspace focus --minutes 45
sios workspace gaming
sios workspace exit-mode

# Plain-language safe local automations (EN/FR/RU, allowlist-only, Rewind-backed)
sios auto add "Every time a PDF lands in Downloads, move it to Documents/PDFs"
sios auto add "Every Friday at 18:00, back up my ProjectAlpha folder"
sios auto list
sios auto pause PDF
sios auto resume PDF
```
