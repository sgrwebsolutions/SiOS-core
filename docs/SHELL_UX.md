# SiOS Breath Evolved Shell UX

## Visual Identity
- **Glass Form:** Original glossy, multi-lobed, iridescent glass orb (`/assets/glass/home.png`, `ready.png`, `work_shell.png`) on a daylight-warm frosted-glass canvas.
- **Central Bar:** Asks **"What do you want to do today?"** (EN), **"Que veux-tu faire aujourd'hui ?"** (FR), or **"Что ты хочешь сделать сегодня?"** (RU).
- **Manual Mode:** Saying or clicking **"I wanna use the pc manually"** switches smoothly to a clean Linux-like desktop with proper SVG folder/file/system icons (`/assets/icons/*.svg`) and a one-click **"Back to Breath"** return.

## Wired Capabilities (Zero Dead Stubs)
- **Self-Improvement Log & Rollback:** `GET /api/self-improve`, `POST /api/self-improve/rollback`
- **Model Scout & Brain:** `GET /api/brain`, `POST /api/brain/upgrade`
- **Proton Games & Readiness:** `POST /api/games/check`
- **Universal Open Anything:** `POST /api/open-anything` (`.dmg`, `.exe`, `.AppImage`, etc.)
- **Manual Mode Struggle Helper:** `POST /api/helper/trigger` -> `"Do you want some help?"` -> `POST /api/helper/respond` -> `"<X> — is this what you wanted to do?"` -> executes with Rewind checkpoint
- **Ants Hive & Verify My Privacy:** Strictly OFF by default (`GET /api/ants/status`, `POST /api/ants/toggle`, `GET /api/ants/verify-privacy`)
- **System & 6 Signature Features:** Rewind, Pick up where I left off, Borrow Power, App Maker, Offline Catch-Up, Weekly Privacy Receipt, Peripherals, Encrypted Backup & Phone QR, Family/Guest switch, Accessibility (Large Text, High Contrast, Reduced Motion, Weak-PC Glass-Lite).

## Automated Visual & A11y Audit
```bash
PYTHONPATH=src python3 tools/breath_shell_audit.py
```

## Follow-ups in the glass bar (Upgrade 118 / ADR 0192)

The web shell chat resolves corrections and references ("actually make it 30%", "undo that", "the second one", "open it") with the same short-term context as desktop chat and voice. See VOICE.md.
