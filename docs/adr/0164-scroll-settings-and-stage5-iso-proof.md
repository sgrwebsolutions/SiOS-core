# ADR 0164 — Scroll-Safe Breath Settings Drawer & Fresh Stage-5 ISO QEMU Proof (Upgrade 88)

- **Status:** Accepted
- **Date:** 2026-12-28

## Context
As Upgrades 85–87 added live voice controls, Ants privacy proof & consent toggles, Borrow Power controls, Self-Improvement loop controls, and Weekly Privacy Receipt actions to the native Breath GTK4 Settings drawer (`src/sios/ui/app.py`), the drawer's vertical content outgrew short viewports (1024×768 and 800×600), pushing against the top bar and risking clipping when inline confirmation boxes opened. Additionally, a fresh Stage-5 hybrid live/install ISO rebuild and full QEMU install-to-desktop proof was needed to verify Upgrades 85–88 on a clean installed system.

## Decision
1. **Scroll-Safe Breath GTK4 Settings Drawer (`src/sios/ui/app.py`):**
   - Keep a fixed header row (`SiOS Settings` title + explicit `Close` button) at the top of `.sios-settings-drawer`.
   - Wrap all settings sections inside a `Gtk.ScrolledWindow` (`.sios-settings-scroll`) configured with `PolicyType.NEVER` horizontally, `PolicyType.AUTOMATIC` vertically, `propagate_natural_height(True)`, `propagate_natural_width(True)`, and `vexpand(True)`.
   - Compute a viewport-aware `max_content_height` via `_compute_settings_max_height()` (`max(220, min(480, win_h - 230))`) and enforce `margin_top=76` alongside `margin_bottom=78` so the drawer never overlaps the top clock, segmented `Talk | Hybrid | Manual` mode pill, or bottom dock on 1280×800, 1024×768, or 800×600 viewports.
   - Add dedicated scrollbar styling for `.sios-settings-scroll` across Default, Dark, Warm (Light & Dark), and High-Contrast theme overlays.
   - Add `tests/test_settings_drawer_scroll_u88.py` verifying CSS theme coverage, viewport max-height scaling, live headless GTK4 `Gtk.ScrolledWindow` policies, presence of all settings sections, and Close button behavior at 1024×768.
   - Capture and visually inspect `/workspace/sios-proof/settings_u88_1024.png`.

2. **Fresh Stage-5 ISO Rebuild & Live QEMU Install Proof (`tools/e2e/qemu_iso_proof.py`):**
   - Rebuild `/workspace/sios-proof/sios-0.2.0-stage5-amd64.iso` from the updated working tree:
     - **Exact size:** `1,186,701,312` bytes (1,131 MiB; passes < 2 GB budget)
     - **SHA-256:** `2fed8f081b628c6a27dfacd927d71c3370a5cdf131bb99b12b4f416a822a474d`
   - Extend `tools/e2e/qemu_iso_proof.py` with live VM probes for Upgrades 85–88:
     - `u85_welcome_voice_ok`: voice preview texts, voice settings defaults, First-boot Ants Off by default.
     - `u86_si_ants_borrow_ok`: Ants Off by default + `what did Ants send?` privacy proof, Self-Improvement status, Borrow Power Off by default.
     - `u87_signature_features_ok`: Continuity resume preview, Offline catch-up status, Weekly Privacy Receipt view & Markdown export.
     - `u88_settings_scroll_ok`: viewport-bounded Settings drawer max-height scaling for 1024×768 and 800×600.
   - Execute full QEMU proof: boot live ISO -> verify live networking, `apt-update`, and unauthenticated firewall rejection -> install onto `/workspace/sios-proof/installed-u88.qcow2` -> reboot disk-only without ISO -> verify 598 protected core files (0 mismatches, 0 missing), all live feature probes passing (`ok: true`), and visually inspect `installed_desktop_u88.png` (Welcome OOBE) and `installed_home_u88.png` (Breath Home).

## Consequences
- Every Settings section (Display/Theme, Sound/Voice, Wake word, Goal preferences, Local AI, Ants, Borrow Power, Self-Improvement, Weekly Privacy Receipt) remains cleanly reachable with zero clipping or overlap even on compact laptop displays.
- The Stage-5 ISO and live QEMU install proof confirm Upgrades 85–88 work end-to-end on a clean installed SiOS system.
