# First-Run Onboarding (ADR 0059)

The first minutes after install use the Breath evolved glass form. Every step is skippable and can be answered by mouse, keyboard, or voice.

## Steps
1. **Hardware scan** — "Your PC: 8 cores, 16 GB. I'll run in Strong mode." Uses the existing weak / mid / strong perf tiers.
2. **Language** — auto-detected from the locale (EN/FR/RU). Skip keeps the detected language.
3. **Voice** — Male M5 or female blend, with Preview male / Preview female. Text only remains available. Skip keeps male.
4. **Wi-Fi** — only if the PC is offline and a wireless interface is present. Skip stays offline-ready.
5. **Connection** — Local only (default) or Connected.
6. **Ants** — separate opt-in, off by default, with "How you can verify this" pointing at `sios privacy receipt`.
7. **Old-OS import** — optional, alongside installs only, copy-only, with a size and time estimate when files can be measured.
8. **Ready** — "What do you want to do today?" plus 3 chips for the hardware tier, and a tip that hands-free "Hey SiOS" stays off until enabled.

## Resume and redo
Each step is saved to `first_boot_progress.json`. After a power cut, setup continues at the saved step. `sios redo-setup` or saying "redo setup" starts setup again.

## Timing and memory
Defaults path on this box: 0.037 s, about 35 MB max RSS.
GTK under Xvfb: home about 271 MB PSS, onboarding ready about 406 MB PSS (software rendering).

## Accessibility
Keyboard: Tab moves between choices, Escape skips the current step. `SIOS_LARGE_TEXT=1` enlarges titles and buttons. Controls expose screen-reader labels.

## Memory, Wi-Fi and automatic first boot

| Screen | Before PSS | After PSS |
|---|---|---|
| Weak, onboarding ready | 402 MB | 122 MB |
| Strong, onboarding ready | 405 MB | 292 MB |
| Weak, home | 276 MB | 115 MB |
| Strong, home | 276 MB | 269 MB |

Weak stays under 140 MB because glass_lite keeps one still frame and uses Cairo. Strong keeps animated glass.

Wi-Fi join uses NetworkManager. The password field is masked. Tests used a mocked nmcli because this box has no NetworkManager and no virtual radio.

On a fresh install, the graphical session opens setup by itself. After setup is completed, later starts open the home screen.

Verified later in a QEMU serial boot of the existing live ISO and in the clean chroot: a fresh home should run setup, and the session command starts the UI. The graphical screen itself was checked under Xvfb, not inside the VM.
