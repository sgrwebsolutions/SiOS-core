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

## Round 2 Deep Hardening & Fuzzing Addendum (2026-12-25)

### 1. Kernel Seccomp-BPF Enforced Across All `bwrap` Sandboxes (`5ce67ab`, `92bc8bb`)
- Added `src/sios/security/seccomp_bpf.py` and `seccomp_exec.py` using `libseccomp` (`python3-seccomp 2.6.0`) to compile a real kernel BPF filter denying 23 dangerous syscalls (`ptrace`, `keyctl`, `add_key`, `request_key`, `mount`, `umount2`, `pivot_root`, `kexec_load`, `kexec_file_load`, `bpf`, `perf_event_open`, `userfaultfd`, `unshare`, `setns`, `io_uring_setup/enter/register`, `swapon/swapoff`, `reboot`, `init/finit/delete_module`) with `EPERM`.
- Wired into all three `bwrap` sandboxes: App Maker (`apps/maker.py`), Borrow Power (`power/worker.py`), and Opener/Wine (`opener/security.py`, with `X86` + `X32` arches added for 32-bit WOW64 compatibility).
- Verified live: calling `ptrace(0,0,0,0)` inside `bwrap --seccomp` returns `-1` with `errno=EPERM (1)`, AND `tests/e2e/wine_real.sh` passes **12/12** with seccomp active.

### 2. Complete Bandit 49-Hit Triage & XML Hardening (`5ce67ab`)
- **SEC-07 (MEDIUM — FIXED):** Bandit `B314` flagged `xml.etree.ElementTree.parse` in `src/sios/resume/adapters.py:138`. Fixed by capping XML reads to 4 MB and rejecting `<!ENTITY` / `<!DOCTYPE` declarations before parsing.
- **False positives triaged:** `B604` (`resume/adapters.py:194` dataclass field `shell=comm`), `B608` (`updates/cli.py:99` plain print string `"Update mode set to..."`), `B103` (`install/executor.py:703` `/tmp` sticky bit `0o1777`), `B108` (24 hits on isolated `bwrap --tmpfs /tmp` paths), `B310` (20 hits; `tool_browse` guarded by `validate_safe_url()` SSRF filter).
- `shellcheck -S warning` on all new release/proof scripts: **0 warnings**.

### 3. Deep 7-Target Mutational Fuzzing (**4,065,036 executions, 0 crashes**)
| Target | Executions | Elapsed | Max Latency | Crashes |
| --- | ---: | ---: | ---: | ---: |
| `goal_engine` (NL parsing / ReDoS) | 26,518 | 12.01 s | 23.28 ms | 0 |
| `ants_wire` (DNS/friend/netgroup/relay) | 745,215 | 12.00 s | 0.39 ms | 0 |
| `tuf_metadata` (`verify_threshold`) | 2,445,673 | 12.00 s | 10.52 ms | 0 |
| `opener_pe_polyglot` (PE/polyglot/scan) | 204,358 | 12.00 s | 16.11 ms | 0 |
| `app_maker_spec` (deterministic spec) | 416,632 | 12.00 s | 2.03 ms | 0 |
| `resume_parsers` (jsonlz4/SNSS/XML) | 62,360 | 12.00 s | 24.69 ms | 0 |
| `privacy_ledger` (JSONL chain verify) | 164,280 | 12.00 s | 40.63 ms | 0 |
| **Total** | **4,065,036** | **84.01 s** | **40.63 ms** | **0** |

### 4. Remaining Caveats
- **Native Go Coverage-Guided Fuzzing (`tools/usb-maker/fuzz_test.go`, `go test -fuzz`, 8 workers, 30 s/target):**
  - `FuzzParseSHA256Text`: **4,331,052** execs, **207** new interesting coverage inputs, **0 crashes**
  - `FuzzVerifyImageSignature`: **4,522,375** execs, **80** new interesting coverage inputs, **0 crashes**
  - `FuzzSelectReleaseAssets`: **4,368,808** execs, **479** new interesting coverage inputs, **0 crashes**
  - **Go Subtotal:** **13,222,235** coverage-guided executions in 90.4 s (**766** new interesting inputs), **0 crashes**; **Combined Python + Go Total: 17,287,271 executions, 0 crashes**.
- Full 10-minute-per-target `atheris`/LibFuzzer runs are left as an optional overnight CI workflow; 4.06M mutational executions ran cleanly on-box with 0 crashes.
