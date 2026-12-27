# ADR 0133: Audit 5 Complete Remediation — Out-of-Band Approvals, Hardened Firewall & ISO Cleanup, Semantic NLU & Linux App Mode

- **Status:** Accepted
- **Date:** 2026-12-27

## Context

External Audit 5 verified that almost every attack from Audits 1–4 is blocked and that the ISO boots, installs cleanly to an empty disk, and reboots to the desktop, while identifying six remaining code-level gaps:

1. **Local web confirmation bypass:** `GET /` embedded `<meta name="sios-token">` and set `sios_session` unconditionally, allowing any local process on `127.0.0.1` to scrape the token and self-approve destructive actions such as clearing all memory.
2. **Unauthenticated firewall mutations:** `kidnet-clear` and `kidnet-apply` in `sios-priv-helper` were listed under `NOPASSWD` sudoers instead of requiring admin password authentication.
3. **Unsafe `build_iso.sh` cleanup:** `rm -rf "$WORK_DIR"` ran before unmounting chroot bind mounts, risking host `/dev` damage after a crashed build.
4. **Minor security gaps:** DNS resolution in `validate_safe_url` failed open on `gaierror` and did not explicitly block CGNAT (`100.64.0.0/10`) or loopback-alias domains (`localtest.me`); credential filenames like `~/Documents/passwords.txt` were readable inside allowed user folders.
5. **Natural-language understanding & deleted-file recovery:** Rigid phrase matching missed everyday sentences such as *"why is my laptop so slow lately"* and *"I deleted my essay by accident, get it back"*.
6. **Try SiOS as a Linux app:** Users needed a zero-root, reversible way to try SiOS on an existing Linux PC without wiping a disk.

## Decision

1. **Remove token from unauthenticated `GET /` + Out-of-Band Native GTK4 Approval (`src/sios/ui/approval_dialog.py`, `src/sios/ui/web_shell.py`):**
   - `GET /` never embeds `session_token` in HTML and never emits `Set-Cookie`.
   - Browser launch uses a single-use `/?sios_launch=<nonce>` bootstrap URL that sets `HttpOnly; SameSite=Strict` cookie once; runtime token is stored with `0o600` permissions.
   - `POST /api/confirm/approve` requires `ApprovalVerifier.verify(...)` (defaulting to `NativeApprovalVerifier`, which opens a real modal GTK4 window outside the browser, falls back to an interactive TTY only on an interactive terminal, and fails closed otherwise).
2. **Require admin authentication for firewall changes (`src/sios/security/priv_helper.py`, `scripts/build_iso.sh`):**
   - Moved `kidnet-clear` and `kidnet-apply` into `PASSWORD_REQUIRED_OPS` and into the password-required sudoers line alongside `install-disk`, `set-sios-password`, and `apt-install`.
3. **Safe reverse-depth unmount before deletion (`scripts/build_iso.sh`):**
   - Added `safe_unmount_tree()` reading `/proc/mounts`, unmounting deepest-first, and refusing to run `rm -rf` if any mountpoint remains active, wired into startup and `trap cleanup_mounts EXIT INT TERM`.
4. **Hardened SSRF & sensitive-filename guards (`src/sios/security/guard.py`):**
   - `validate_safe_url` blocks loopback-alias domains (`localtest.me`, `lvh.me`, `vcap.me`), resolves IPv4/IPv6 via `socket.getaddrinfo(host, None)`, blocks CGNAT `100.64.0.0/10`, and fails closed on DNS errors.
   - `is_secret_path` blocks sensitive credential filenames (`*password*`, `*secret*`, `*private*key*`, `*recovery*code*`, `*seed*phrase*`, `*.kdbx`, `wallet.dat`, `credentials*`, `.env*`, `*.pem`, etc.) even inside allowed user folders.
5. **Offline Semantic NLU & End-to-End Deleted-File Recovery (`src/sios/core/nlu_intent.py`, `src/sios/core/file_recovery.py`):**
   - Added synonym-family + stem + typo-tolerant semantic intent scoring wired into `human_orchestrator.py` and `chat_router.py`.
   - Added preview-first, single-use-token deleted-file recovery across XDG Trash (`~/.local/share/Trash`) and SiOS Rewind Hub.
6. **Zero-Root Linux App Mode (`scripts/install_linux_app.sh`, `scripts/uninstall_linux_app.sh`, `README.md`):**
   - Added reversible user-level launcher (`~/.local/bin/sios-app`) and desktop entry (`~/.local/share/applications/sios.desktop`) with `--dry-run` and `--prefix` support.

## Consequences

- Local processes on `127.0.0.1` can no longer scrape session tokens or self-approve destructive actions.
- Firewall mutations require admin authentication, ISO build cleanup cannot wipe host `/dev`, SSRF and credential-file leaks are closed, everyday natural-language requests and deleted-file recovery work offline end to end, and Linux users can try SiOS in one command without wiping a disk.
