# ADR 0062: Family, guest and accessibility

## Status
Accepted

## Context
One PC is often shared. SiOS needs simple profiles, a guest session, kid controls, and accessibility without claiming biometric speaker authentication.

## Decision
Profiles are separate Unix users created with `useradd`, not systemd-homed. `homectl` is not installed here, and Unix permissions already isolate homes (mode 700) without another daemon.

Each profile has its own home, Documents, personal model directory, and privacy receipt directory. A profile switch by voice or chat ("it's Leo") only starts a pending switch. The PIN or password must confirm it. A speaker hint is a convenience label and never authorizes a switch.

A confirmed switch starts a dedicated seat process as that Unix user. systemd is not PID 1 here (`systemctl is-system-running` reports offline), so `systemd --user` and a display-manager seat switch are not available. The seat process is started with `sudo -u`. Its shell, files, apps and personal model run under that UID. The previous seat process is locked with SIGSTOP, and `/proc/<pid>/stat` shows state `T`.

PINs are hashed with scrypt (N=2^14, r=8, p=1). Creating a profile by chat without a PIN generates a 6-digit PIN and shows it once. The owner can change it with "set Leo's PIN to ...", including from the phone companion chat. Five wrong PINs lock that profile for 5 minutes. There is no default PIN 0000.

Guest mode creates the temporary Unix user `sios-guest`. Exit kills that user's processes and removes the account and home with `userdel -r`.

Kid profiles default to safe DNS, parent approval for installs and purchases, and a screen-time limit (60 minutes under 13, 120 otherwise). Approval requests use the phone companion approval queue. The child is told "I asked your dad". There is no secret monitoring.

Kid DNS is enforced per UID with nftables. Output DNS (UDP/TCP port 53) from kid UIDs is redirected to a local filtering resolver on port 5354. DNS-over-TLS (port 853) and HTTPS to known DoH resolver addresses are dropped for those UIDs. The owner is not matched by these rules.

Accessibility settings cover large text, high contrast, reduced motion, Atkinson Hyperlegible, captions, keyboard/switch focus, and a longer endpointing window for slow speech (1500 ms).

## Consequences
The seat process is a dedicated per-user process, not a full graphical login managed by a display manager.
DoH blocking covers known public resolver addresses, not every possible DoH host.
