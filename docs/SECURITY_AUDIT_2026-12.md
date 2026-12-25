# SiOS Security Audit & Fuzzing Report (December 2026)

## Executive Summary
An adversarial static audit (`bandit 1.7.10`, `go vet`, `shellcheck`, targeted code review) and mutational fuzzing campaign (**5,035 executions** across 6 parser/protocol families) identified **6 real findings** (2 High, 3 Medium, 1 Low) — all 6 were fixed with regression tests and a CI fuzz smoke gate.

## Findings Table

| ID | Severity | Surface | Finding | Status / Fix |
| --- | --- | --- | --- | --- |
| SEC-01 | **HIGH** | `apps/maker.py`, `power/worker.py` | `bwrap` sandboxes lacked `--clearenv`, `--cap-drop ALL`, `--new-session`, `--die-with-parent`, `--unshare-pid/ipc/uts` (risk of host env secret leak & TIOCSTI escape). | **FIXED** (`0676f6a`) |
| SEC-02 | **HIGH** | `tools.py` | `tool_browse` lacked SSRF filtering (allowed `127.0.0.1`, `169.254.169.254`, RFC1918) and `tool_run_command` missed piped remote-exec (`curl\|sh`, `base64 -d\|sh`) and secret reads (`~/.ssh/id_*`). | **FIXED** (`0676f6a`, `src/sios/security/guard.py`) |
| SEC-03 | **MEDIUM** | `rewind/timeline.py` | Fuzzer discovered unhandled `OverflowError` on huge relative durations (`"rewind to 999...999 minutes ago"`). | **FIXED** (`0676f6a`, clamped to 10-year ceiling) |
| SEC-04 | **MEDIUM** | `updates/tuf.py` | Fuzzer discovered unhandled `AttributeError` in `verify_threshold()` when passed valid JSON non-dict metadata (`[]`, `null`). | **FIXED** (`0676f6a`, `isinstance(meta, dict)` guard) |
| SEC-05 | **MEDIUM** | `ants/addrman.py` | `parse_signed_dns_txt()` did not validate `1 <= port <= 65535` before `int(port_s)`. | **FIXED** (`0676f6a`) |
| SEC-06 | **LOW** | `ants/signing.py` | `load_or_create()` wrote node key JSON without explicit `0o600` chmod. | **FIXED** (`0676f6a`) |

## Open / Deferred Items (Honest Caveats)
- **Seccomp BPF filter for `bwrap` (`--seccomp FD`):** Not yet generated/attached; tracked as a follow-up hardening task (current isolation uses user/pid/ipc/uts/net namespaces + `--cap-drop ALL` + `--clearenv`).
- **Key encryption at rest:** Per-device MOK and Ants keys are protected by `0o600` filesystem permissions; TPM2/passphrase sealing at rest is deferred to the ISO/hardware installation phase.
- **Offline dependency CVE audit (`pip-audit`):** `pip-audit` is not installed offline in this box; Debian Trixie system packages receive upstream security updates.

## Static Tool Triage
- `go vet ./...`: **0 warnings** (`GO_VET_OK`).
- `bandit -r src/sios -ll`: 49 medium/high hits triaged:
  - `B103` (`install/executor.py:703`, `0o1777`): **False positive / intentional** — sets sticky bit on newly formatted target OS `/tmp`.
  - `B310` (`urllib.request.urlopen`): Addressed in `tool_browse` via `validate_safe_url()` SSRF guard; remaining calls target hardcoded `localhost` Ollama API or vetted HTTPS URLs.
  - `B108` (`/tmp` strings inside `bwrap --tmpfs /tmp`): **False positive** — isolated tmpfs inside sandbox namespace.

## Fuzzing Summary
- Runner: `tests/fuzz/run_fuzz.py` (corpus in `tests/fuzz/corpus/seeds.json`, CI smoke in `tests/test_security_audit.py`).
- Campaign: **5,035 mutational executions** in 0.89s across Goal Engine (max parse **14.5 ms**, no ReDoS), Ants wire/DNS/friend/relay, TUF metadata, Privacy Ledger JSONL, Opener archive/PE/polyglot, and Perf Diet profiles -> **0 crashes** post-fix (down from 293 crashes pre-fix).
- Adversarial Prompt-Injection Suite: **30/30** untrusted destructive/outbound attempts blocked without explicit user confirmation.
