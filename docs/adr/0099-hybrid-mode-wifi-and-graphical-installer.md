# ADR 0099: First-Class Talk / Hybrid / Manual Mode, First-Boot Wi-Fi Picker, Graphical Installer & Reusable QEMU ISO Proof

- **Date:** 2026-12-27
- **Status:** Accepted

## Context

SiOS aims for minimal technical complexity on any PC: users should be able to talk to their computer like a human, switch effortlessly into a familiar manual desktop, or stay in a **Hybrid** mode where desktop files and apps sit alongside an always-ready floating Breath bar. In addition, Audit 4 surfaced three real-OS usability and verification additions: a first-boot Wi-Fi picker, a graphical two-choice "Install SiOS" wizard gated to the live ISO, and a reusable QEMU live-ISO install-to-desktop proof script.

## Decision

1. **First-Class 3-Mode Experience (`Talk` / `Hybrid` / `Manual`):**
   - Persist the user's interaction mode in `SIOS_HOME/ui_mode.json` via `src/sios/core/workspace_mode.py` without modifying `sios mode` (`local` / `connected`) confirmation rules.
   - Expose `sios interface [talk|hybrid|manual] [--json]`, offline chat router intents in `src/sios/core/chat_router.py`, `GET/POST /api/interface/mode` in Breath Evolved, a topbar 3-way pill toggle + floating Hybrid Breath bar (`Ctrl+Space`), and a shared mode pill hook in the GTK4 shell.
2. **First-Boot Wi-Fi Picker & Graphical "Install SiOS" Wizard:**
   - Add `src/sios/ui/live_setup_api.py` wired under existing `X-SiOS-Token` + Origin/Host checks:
     - `GET /api/setup/wifi/scan` and `POST /api/setup/wifi/connect` using `nmcli` with safe list arguments (no `shell=True`, no direct `sudo`) and deterministic offline fallback.
     - `GET /api/setup/install/status`, `POST /api/setup/install/plan` (two-choice dry-run: *"Alongside your current OS"* vs *"Replace everything with SiOS only"*), and `POST /api/setup/install/run` strictly refused (`403`) outside the live ISO and requiring two-step confirmation + user account password passed securely to `sios-priv-helper install-disk`.
   - Render both inside the existing Quick Settings card in the `Games & Devices` tab (zero new top-level Control Center tabs, zero eager fetches on page load, zero `innerHTML`) and surface a lightweight first-boot Wi-Fi & Install bar in the GTK4 shell.
3. **Reusable Automated QEMU ISO Proof:**
   - Add `tools/e2e/qemu_iso_proof.py` and `scripts/test_iso_qemu.sh` parameterized with unique temporary workdirs so live-ISO boot, networking, disk install, installed-disk reboot, `/home/sios` ownership, live-marker removal, `install-disk` refusal, and desktop startup can be verified reproducibly.

## Security & Quality Invariants

- All Audit 1–4 security invariants remain enforced (`X-SiOS-Token`, Host/Origin, `127.0.0.1` bind, fail-closed two-step confirmation, SHA-256 protected-core manifest).
- Passwords are never logged, persisted, or echoed in API responses.
- 100% Python 3.10 AST compatibility across `src/sios/**/*.py`, CLI import <= 80 ms, zero personal data.
