# ADR 0194: Send files to people

## Status

Accepted (Upgrade 121).

## Context

After Upgrade 119 (ADR 0193), "send that to Alex" stored a real pending confirmation, but a following "yes" could only say that SiOS had no way to send files to other people. Safe Share (ADR 0113) prepares private local copies and bundles, but it does not deliver anything and there was no PC-to-PC file transport.

## Decision

1. **Local contacts.** Contacts are added only by the user, by chat or voice ("add Alex as a contact, email alex@example.com", French and Russian equivalents) or in the Control Center section "Contacts & Sending Files" inside the existing Privacy & Kernel tab (12 tabs, loaded only when the user presses "Show Contacts"). They live in `SIOS_HOME/contacts.json` (mode 0600), are never synced, and can be listed, edited, paired with a nearby device and removed by voice, chat or UI.
2. **Channels, chosen automatically and named before anything happens.**
   1. A nearby SiOS device on the LAN, if the contact is paired with one ("pair Alex with nearby device 192.168.1.20"). The file is POSTed to the other PC's inbox, which is off by default ("start receiving files from nearby devices"), accepts only local-network peers, sanitizes file names and saves into `Downloads/SiOS Received`.
   2. The user's desktop mail app through `xdg-email --attach <file> --subject <name> <email>`, run as an argument list without a shell. SiOS opens the draft; the user presses Send in the mail app, and the reply says so.
   3. A one-time share link served by this PC on the local network: random token (only its SHA-256 is stored), 30 minute expiry, single use, and the file is re-checked when downloaded. A QR code SVG for the link is saved privately under `SIOS_HOME/share_qr`.
   If the chosen channel fails after "yes", SiOS says so and does not silently switch to another channel.
3. **Always confirm.** The U119 pending action now stores the chosen channel, and the question names recipient, file and channel: "Send gamma_report.pdf to Alex by email to alex@example.com, using your mail app? yes/no". Nothing is sent before "yes". Files are checked with the Safe Share path validation (six standard user folders, no secrets, hidden files or symlinks) both when asking and again when sending. If the last opened file was protected, SiOS remembers only that fact, not its path, and refuses to send it.
4. **Receipt.** Each send, hand-off, link creation, refusal, failure and received file is written to `SIOS_HOME/send_to_people_log.json` (0600). The weekly privacy receipt includes a `send_to_people` section built from that log.
5. **Everywhere.** Typed chat, desktop voice and web voice share the logic through the conversation follow-up hook, in English, French and Russian. "send gamma_report.pdf to Alex" (named file) also asks first.

## Consequences

- "send that to Alex" followed by "yes" now does something real and says exactly what happened.
- Contacts and send logs stay on the PC. The link server and inbox listen on the local network only while needed; the inbox only when the user turns it on.
- Nearby-device delivery is plain HTTP on the LAN in this version; it is not encrypted end to end.
