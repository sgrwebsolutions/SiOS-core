# SiOS External Audit Remediation Report (25 Dec 2026)

This report maps every finding from the 25 December 2026 external engineering & security audit (`Now`, `Next`, `Then`) to the exact files, tests, ADRs, and commits that resolved it.

---

## Pass 1 — `Now` (Critical Security & Isolation)
- **Commit:** `caebcc7` (*Fix all critical audit security holes with fail-closed PermissionBroker & bwrap*)
- **ADR:** `docs/adr/0073-audit-remediation-security-broker.md`
- **Tests:** `tests/test_audit_pass1_security.py`

| Audit Finding | Resolution | Key Files |
|---|---|---|
| Fail-open `confirm=None` & self-approving settings | Centralized fail-closed `PermissionBroker`; missing/None/raising confirm always denies; locked self-approval settings forever | `src/sios/security/broker.py`, `src/sios/agent.py` |
| Unwired prompt-injection guard & SSH key reads | Wired `detect_prompt_injection` & taint tracking into live `Agent` tool loop; blocked `~/.ssh` / private-key & symlink reads | `src/sios/security/guard.py`, `src/sios/tools.py` |
| Un-isolated subprocess fallbacks when `bwrap` fails | Removed unsandboxed fallback paths; fail closed when `bwrap` isolation is unavailable | `src/sios/goals/sandbox.py`, `src/sios/ants/verifier.py`, `src/sios/power/worker.py` |
| Local mode falling back to OpenAI | Hard-blocked cloud LLM fallback whenever `mode == "local"` | `src/sios/llm.py` |
| Hardcoded ISO passwords & blanket `NOPASSWD:ALL` | Replaced hardcoded `root:sios`/`sios:sios` and auto-root login with first-boot account setup and narrow sudoers | `scripts/build_iso.sh` |
| Self-reported Ants voting, `cheat_mode`, XOR cipher, name-only model hashes | Hardened Ants peer verification, removed production `cheat_mode` & XOR fallback cipher, enforced SHA-256 model integrity | `src/sios/ants/`, `src/sios/power/`, `src/sios/models.py` |

---

## Pass 2 — `Next` (Honest Wiring, Cryptography, Packaging & Portability)
- **Commit:** `c276890` (*Kill fake stubs, fix QR, keys and packaging*)
- **ADR:** `docs/adr/0074-honest-wiring-qr-packaging-and-portability.md`
- **Tests:** `tests/test_audit_pass2_wiring_and_qr.py`

| Audit Finding | Resolution | Key Files |
|---|---|---|
| Unscannable SHA-512 hash grid QR placeholder | Built genuine pure-Python ISO/IEC 18004 QR encoder (Versions 1–10, GF(256) RS ECC, BCH format, 8-mask selection) with independent decode tests | `src/sios/phone/qr.py`, `src/sios/phone/pairing.py` |
| Partial phone-companion E2EE coverage | Enforced AEAD E2EE (`require_e2ee=True`) across `/api/chat`, `/api/files/upload`, `/api/approvals/decide` + optional LAN TLS | `src/sios/phone/server.py` |
| Unwired `KeySealManager` & optimistic privacy receipt | Wired `KeySealManager` into Ants, backup, and phone keys; Weekly Privacy Receipt scans disk honestly for any remaining plaintext keys | `src/sios/security/key_sealing.py`, `src/sios/ants/signing.py`, `src/sios/backup/keys.py`, `src/sios/privacy/receipt.py` |
| Fake-success stubs in `web_shell.py` | Stripped fake stubs and wired real local subsystems | `src/sios/ui/web_shell.py` |
| Unsigned default in USB Maker | Fail-closed signature verification by default in Go USB Maker | `tools/usb-maker/` |
| Missing-import crash paths & Python 3.10 compat | Fixed missing imports, ensured 100% Python 3.10 AST compatibility across `src/sios/` | `src/sios/` |
| Packaging, license, portability & precompiled `.so` | Added `pyproject.toml`, MIT `LICENSE`, portable test paths, removed tracked precompiled `.so` binary | `pyproject.toml`, `LICENSE`, `tests/` |

---

## Pass 3 — `Then` (Refactoring, Hygiene, Preview Before Doing & Kernel Privacy Monitor)
- **Commit:** *(Pass 3 commit on `main`)*
- **ADR:** `docs/adr/0075-refactor-preview-before-doing-and-kernel-privacy-monitor.md`
- **Tests:** `tests/test_audit_pass3_cleanup_and_monitors.py`

| Audit Finding | Resolution | Key Files |
|---|---|---|
| ~2,230-line `launch_breath_ui` in `src/sios/ui/app.py` | Hoisted `BreathApp` methods into top-level `_BreathAppMixin` with explicit state context and PyGObject `do_activate` bridge; `launch_breath_ui` reduced to ~45 lines; max function length is **221 lines** | `src/sios/ui/app.py` |
| >500-line functions in `src/sios/goals/` | Split `_match_single_generic_clause` (721L → 219L max), `parse_goal_intent` (631L → 172L max), `probe_and_select` (848L → 237L max), `GoalEngine.execute` (347L → 249L max), and both `execute_action` methods in `system.py` (459L/548L → 228L max). Every function in `ui/app.py` and `goals/` is now ≤ 250 lines | `src/sios/goals/capabilities.py`, `intents.py`, `registry.py`, `engine.py`, `system.py` |
| Broad silent `except Exception:` handlers | Narrowed 85 high-risk handlers across 27 modules (`security/`, `privacy/`, `phone/`, `backup/`, `updates/`, `ants/`, `rewind/`, `goals/`, `agent.py`, `llm.py`, `models.py`) to concrete exception tuples or debug logging; kept intentional top-level crash/rollback boundaries clearly documented | `src/sios/` |
| Unreachable install code & unused imports | Removed unreachable `SIOS_ALLOW_INSTALL` block in `src/sios/tools.py`; eliminated all unused top-level imports across `src/sios/` (**0 remaining**, enforced by AST test) | `src/sios/tools.py`, 23 modules across `src/sios/` |
| `src/sios/hive/` redirect wrapper | Audited all 16 references (including `test_ants_rename_compat.py`, `test_hive.py`, `test_hive_v1.py`); kept thin alias shim with explicit `DEPRECATED_SHIM = True` marker | `src/sios/hive/__init__.py` |
| 384 PNG frames in `src/sios/ui/assets/glass/frames/` | Audited code & test references: actively loaded by `GlassFormView` non-GPU software renderer (`src/sios/ui/glasswidget.py`) and verified by `tests/test_glassform_stage5b.py`; preserved intact | `src/sios/ui/glasswidget.py`, `tests/test_glassform_stage5b.py` |
| Legacy plaintext phone key wipe | Added zero-overwrite + `fsync` + `unlink` (`_wipe_plaintext`) during migration of `pc_x25519.json` and `paired_devices.json` | `src/sios/phone/pairing.py` |
| Preview Before Doing (dry-run diff before risky changes) | Added read-only `build_file_preview` (unified diff, byte delta, risk level, Rewind readiness) and fail-closed `apply_preview` (requires `PermissionBroker` or explicit `confirm`, creates Rewind checkpoint before mutating); wired `/api/preview` in `web_shell.py` | `src/sios/core/preview.py`, `src/sios/core/__init__.py`, `src/sios/ui/web_shell.py` |
| Honest kernel-level network privacy monitor | Added Linux `/proc/net/{tcp,tcp6,udp,udp6}` + `/proc/<pid>/fd` socket inspector reporting real active non-loopback outbound endpoints and listeners; wired into Weekly Privacy Receipt, HTML export, and `sios --receipt` CLI | `src/sios/privacy/kernel_monitor.py`, `src/sios/privacy/receipt.py`, `src/sios/privacy/cli.py`, `src/sios/cli.py` |
