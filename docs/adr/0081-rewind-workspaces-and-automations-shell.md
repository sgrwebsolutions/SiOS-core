# ADR 0081: Rewind Time-Machine, Workspaces/Focus Modes & Local Automations in Breath Evolved

- **Status:** Accepted
- **Date:** 2026-12-26

## Context
SiOS already ships real local Rewind checkpoints (`src/sios/rewind/`), named Workspaces and Focus/Gaming mode controllers (`src/sios/workspace/modes.py`), and allowlisted plain-language local automations (`src/sios/workspace/automations.py`). To make these everyday capabilities directly operable from Breath Evolved without cluttering the default glass orb canvas, they need a dedicated fail-closed HTTP API and an on-demand Control Center tab.

## Decision
1. **Modular Backend API (`src/sios/ui/rewind_workspace_api.py` + `src/sios/ui/web_shell.py`):**
   - `GET /api/rewind/timeline`: returns real chronological Rewind checkpoints (id, timestamp, label, file count, protected-core status) with zero disk mutation and zero synthetic data.
   - `POST /api/rewind/preview`: strictly read-only dry-run diff of restoring a checkpoint (files to restore/delete, newer files kept, protected-core status, summary) without touching disk.
   - `POST /api/rewind/restore`: fail-closed gated by `PermissionBroker` and explicit `confirmed: true`; creates a `pre_rewind` safety snapshot before restoring so even a rewind can be undone cleanly.
   - `GET /api/workspaces` & `POST /api/workspaces/switch`: lists real saved workspaces and Focus/Gaming mode state, and switches workspace and/or mode (`normal`, `focus`, `gaming`) with strict input validation and atomic persistence.
   - `GET /api/automations` & `POST /api/automations/run`: lists real saved local automations and executes them fail-closed behind `PermissionBroker` + `confirmed: true`.

2. **Breath Evolved Control Center `Rewind & Focus` Tab (`src/sios/ui/web/index.html`, `control_center.js`, `control_center.css`):**
   - Adds a 6th tab inside the on-demand frosted-glass drawer (drawer remains hidden on load; default Breath Evolved canvas stays uncluttered).
   - Strictly XSS-safe DOM rendering (`createElement`, `textContent`, `replaceChildren`; zero `innerHTML`, zero external CDNs).
   - Exposes Focus/Gaming mode pills, workspace switcher, Rewind timeline with Preview diff & Restore controls, and Local Automations with Run now & live result badges.

## Verification
- Unit, live HTTP, `PermissionBroker`, and headless Chrome viewport tests (desktop 1440×900, tablet 1024×768, mobile 390×844): `tests/test_rewind_workspaces_shell.py`.
- Full unit suite (`bash scripts/test.sh`), USB Maker Go tests (`go test ./...`), and chroot E2E harness (`bash tools/e2e/run.sh`).
