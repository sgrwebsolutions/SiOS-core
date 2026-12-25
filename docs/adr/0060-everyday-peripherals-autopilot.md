# ADR 0060 — Everyday peripherals autopilot

- **Status:** Accepted
- **Date:** 2026-12-25
- **Extends:** ADR 0038 (Hardware Autopilot v2)

## Context

ADR 0038 already detects missing drivers and firmware for Bluetooth adapters, printers, scanners and webcams, and installs packages through `peripheral.modalias_install`. It does not pair devices, print, arrange displays, manage laptop power, mount removable media, or show camera/mic use.

## Decision

Add `src/sios/hw_autopilot/peripherals.py` beside the existing autopilot. Driver gaps still hand off to ADR 0038 ("fix my bluetooth"). Day-to-day actions live here and are reachable from chat through `Agent._handle`.

- Bluetooth: pair, trust, connect headphones, mice, keyboards and controllers. Headphones become the audio output. A2DP by default, hands-free profile when the mic is needed. On disconnect, restore the previous sink. Two matching devices is a real choice, so SiOS asks.
- Printing: use an existing CUPS queue, otherwise add a driverless IPP queue (`lpadmin -m everywhere`). Text is converted to PDF because the virtual IPP printer rejects plain text. Print preview is local. Scanning uses `scanimage` (SANE, including eSCL backends when installed).
- Displays: mirror, extend, external-only, internal-only, and scale. Layout is remembered per connected monitor set. If the display cannot scale (Xvfb has no RandR transform), the preference is saved and the reply says so.
- Laptops: UPower battery status, power-profile preference tied to perf tiers, lid preference, brightness via sysfs when present. Low battery records a Resume snapshot.
- USB and phones: mount and unmount through udisks2. Autorun files are listed and never executed. Phone photos copy from an MTP tree.
- Camera and mic: list and switch PulseAudio sources and V4L2 devices, short mic test, and a local in-use log included in the weekly privacy receipt as `camera_mic`.

## Consequences

No physical Bluetooth device, battery, phone, scanner or second monitor is on the build box. Those paths are proven with labelled mocks. CUPS with `ippeveprinter`, udisks2 with a loop device, real UPower (no battery present), Xvfb/xrandr, SANE listing, and PulseAudio are real.
