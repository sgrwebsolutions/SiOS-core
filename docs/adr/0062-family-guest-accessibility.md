# ADR 0062: Family, guest and accessibility

## Status
Accepted

## Context
One PC is often shared. SiOS needs simple profiles, a guest session, kid controls, and accessibility without claiming biometric speaker authentication.

## Decision
Profiles are separate Unix users created with `useradd`, not systemd-homed. `homectl` is not installed here, and Unix permissions already isolate homes (mode 700) without another daemon.

Each profile has its own home, Documents, personal model directory, and privacy receipt directory. A profile switch by voice or chat ("it's Leo") only starts a pending switch. The PIN or password, stored as PBKDF2-HMAC-SHA256, must confirm it. A speaker hint is a convenience label and never authorizes a switch.

Guest mode creates the temporary Unix user `sios-guest`. Exit kills that user's processes and removes the account and home with `userdel -r`.

Kid profiles default to safe DNS, parent approval for installs and purchases, and a screen-time limit (60 minutes under 13, 120 otherwise). Approval requests use the phone companion approval queue. The child is told "I asked your dad". There is no secret monitoring.

Accessibility settings cover large text, high contrast, reduced motion, Atkinson Hyperlegible, captions, keyboard/switch focus, and a longer endpointing window for slow speech (1500 ms).

## Consequences
Switching the active profile records the choice. It does not by itself start a graphical login session as that Unix user. The DNS filter is a local proxy and is not yet the system resolver unless configured. Chat-created profiles get a starter PIN of 0000 unless a PIN is supplied.
