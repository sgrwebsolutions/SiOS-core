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

## Round 3 — Voice, Onboarding, Peripherals, Backups, Phone, Family (2026-12-25)

Scope: changes since round 2 (ADR 0057/0058, 0059, 0060, 0061, 0062).

| ID | Severity | Surface | Finding | Status |
| --- | --- | --- | --- | --- |
| SEC-08 | **HIGH** | Phone relay SSE/poll/respond | Anyone who knew the PC node id could subscribe to or poll the relay and drain queued envelopes, or race a response. Payloads stayed encrypted, but delivery could be dropped or replaced. | **FIXED**: PC subscribe, poll, and respond require `X-SiOS-Relay-Token`. |
| SEC-09 | **MEDIUM** | Pairing | A bad pairing proof consumed the single-use QR challenge before the proof was checked, so an attacker who learned the nonce could burn pairing. | **FIXED**: challenge is consumed only after a valid proof, under the pairing lock. |
| SEC-10 | **MEDIUM** | Phone PWA approvals | Approval titles were inserted with `innerHTML`, so a crafted title could run script in the paired PWA. | **FIXED**: titles are set with `textContent`. |
| SEC-11 | **MEDIUM** | DNS filter | `query_name` raised `IndexError` on a truncated compression pointer. Found by atheris. | **FIXED**: bounds check and pointer-loop limit. |
| SEC-12 | **MEDIUM** | Backup restore | Path check used string prefix, so `/restore-evil` could pass for destination `/restore`. Symlink parents were not rejected explicitly. | **FIXED**: reject `..` and absolute paths, reject symlink components, use `relative_to`. |
| SEC-13 | **MEDIUM** | Backup rollback | Snapshot epoch is outside the signed ciphertext, so a storage attacker could reorder snapshots. | **FIXED**: latest restore prefers the locally recorded `last_snapshot_id` and refuses if that snapshot is missing. |
| SEC-14 | **LOW** | Backup chunks | `zlib.decompress` had no output limit. A valid encrypted bomb would need the chunk key. | **FIXED**: decompression capped at 8 MiB. |
| SEC-15 | **MEDIUM** | Guest wipe | Guest files in `/tmp`, `/var/tmp`, and `/dev/shm` survived `userdel -r`. | **FIXED**: those paths owned by the guest UID are deleted and checked. |
| SEC-16 | **MEDIUM** | Kid DNS | Per-UID redirect covered IPv4 only, so IPv6 DNS could bypass the filter. | **FIXED**: IPv6 UDP/TCP port 53 from kid UIDs is redirected too. DoQ (UDP 853) was already dropped. |
| SEC-17 | **MEDIUM** | Voice confirmation | A plain "yes" from nearby playback could confirm a risky action. | **FIXED**: confirmation requires a one-time challenge word, and echoing the prompt is rejected. |
| SEC-18 | **LOW** | Captions | `captions.txt` was written with the process umask. | **FIXED**: mode 0600. |
| SEC-19 | **LOW** | MTP mock copy | Symlinks were followed, and a destination symlink could be overwritten. | **FIXED**: skip source and destination symlinks. |

Not findings after review:
- Pure-JS X25519 matched RFC 7748 vector 1. AES-GCM empty-message tag matched the known all-zero AES-256 vector.
- Chunk IDs are HMAC-SHA256 under the index key, not plaintext hashes.
- Recovery phrase encodes a 32-byte `os.urandom` master key.
- Session sockets are mode 0600. The 01777 socket directory is sticky, same pattern as `/tmp`.
- Kid and guest are not in sudoers.

### Fuzzing
atheris 3.1.0, coverage-guided, 180 seconds per target.

| Target | Executions | New units | Crashes after fix |
| --- | ---: | ---: | ---: |
| dns_query | 11,852,947 | 324 | 0 |
| safe_filename | 25,699,052 | 1 | 0 |
| backup_manifest_json | 45,752,342 | 0 | 0 |
| ants_shards | 44,375,037 | 1 | 0 |
| **Total** | **127,679,378** | **326** | **0** |

bandit medium/high on the new modules: B108/B103 on the sticky session socket directory (intentional), B310 on relay urllib calls to the configured relay URL.
shellcheck -S warning on `tools/e2e/run.sh` and `scripts/test.sh`: 0 warnings.

### Caveats
- DoH blocking is a list of known resolver addresses. A browser that connects to a site by hardcoded IP bypasses DNS filtering.
- Guest keyrings and browser profiles inside the guest home are removed with the home; a browser profile written outside the home, `/tmp`, `/var/tmp`, or `/dev/shm` is not searched.
- Relay token must be configured on the PC (`SIOS_RELAY_TOKEN`) when the relay is remote.
- QR pairing still trusts whoever completes a valid proof first if they can see the QR.

## Round 4 Security Audit & Fuzzing (ADRs 0063–0069, ADR 0070)

An adversarial review of all subsystems added in ADRs 0063–0069 plus a **1,000,000-execution** structured mutational fuzzing campaign (`tools/fuzz_round4.py`, `2.11s`, `473,933 execs/sec`, **0 crashes**) identified and fixed **8 real findings** (4 High, 4 Medium):

| ID | Severity | Surface | Finding | Fix |
| --- | --- | --- | --- | --- |
| SEC-R4-01 | **HIGH** | `opener/universal.py` | `7z`/`dpkg-deb` CLI argument injection on leading-`-` filenames/members & `Info.plist` XML entity expansion. | Added `--` separators, rejected leading-`-` members, blocked `<!ENTITY` & >256 KB plists. |
| SEC-R4-02 | **HIGH** | `ants/blockchain.py` | Unbounded HTTP `Content-Length` allowed OOM DoS on peer RPC socket. | Enforced 1 MB `MAX_HTTP_BODY_BYTES` cap (`413`). |
| SEC-R4-03 | **MEDIUM** | `ants/blockchain.py` | `tx_id` was not re-verified against canonical signed transaction hash. | Verified `tx_id == sha256(canonical(tx_without_txid))`. |
| SEC-R4-04 | **MEDIUM** | `ants/blockchain.py` | `verify_merkle_inclusion` accepted arbitrary proof depth and non-hex sibling strings. | Enforced `len(proof) <= 64` and strict 64-char hex validation. |
| SEC-R4-05 | **HIGH** | `ui/web_shell.py` | Localhost shell `POST` endpoints lacked CSRF `Origin`/`Host` validation, body cap, security headers, and `/assets/` symlink check. | Enforced `127.0.0.1`/`localhost` `Host` & `Origin` (`403`), 256 KB cap, `X-Frame-Options: DENY`, `nosniff`, and symlink refusal. |
| SEC-R4-06 | **MEDIUM** | `core/atomic.py` | Symlinked `.bak` or `.lock`/`.part` paths could redirect backup writes or traversal. | Unlinked symlinked `.bak` before backup and skipped symlinks in cleanup. |
| SEC-R4-07 | **HIGH** | `games/recipes.py` | Unsanitized `game_slug` allowed path traversal; `launch_options`/`env_vars` allowed shell metacharacters & `LD_PRELOAD`. | Added `sanitize_game_slug` and `validate_game_recipe_security`. |
| SEC-R4-08 | **MEDIUM** | `brain/downloader.py` | Download URL lacked SSRF scheme/private-IP/metadata validation; `.part` file lacked symlink check. | Added `validate_download_url` and refused symlinked `.part` files. |


## Audit Remediation Pass 1 (ADR 0073 — 2026-12-25)
All 6 critical audit findings and both guard bypasses have been remediated and verified by the live adversarial red-team suite (`tests/test_audit_redteam.py`):
- **Permission Broker & Self-Approval Lock:** `src/sios/security/broker.py` wired into `Agent`; fail-closed when `confirm` is `None`; `confirmations`/`confirm_risky` permanently locked out of `change_setting`; `run_goal` and `hive_control` level changes gated.
- **Live Prompt-Injection Taint Gate & Secret-File Block:** `read_file` resolves symlinks via `os.path.realpath` and blocks `~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.kube`, `~/.config/gh`, `/etc/shadow`, `$SIOS_HOME/keys`, `*.pem`, `*.key`; untrusted tool outputs taint the `Agent` turn and trigger `enforce_untrusted_action_gate`.
- **Local Mode Cloud Hard-Block:** `select_backend` and `OpenAICompatLLM` refuse remote cloud APIs in Local mode even if `OPENAI_API_KEY` is set and Ollama is down.
- **Fail-Closed Bubblewrap & Un-Forgeable Ants / Borrow Power:** Removed un-isolated subprocess fallbacks in `ants/verifier.py`, `goals/sandbox.py`, and `power/worker.py`; killed self-reported peer voting in `updates/chain.py` (requires registered `trusted_peers` + pinned maintainer root key); deleted `cheat_mode` and home-made XOR cipher fallback; real weight-file SHA-256 attestation.
- **ISO Hardening:** Removed `root:sios`, `sios:sios`, auto-root login, and blanket `NOPASSWD:ALL` from `scripts/build_iso.sh`; locked `root` and added narrow allowlisted `/usr/local/libexec/sios-priv-helper`.
- **Command & SSRF Guards:** Fixed `rm -r -f ~` / `find ~ -delete` / `"add"` false positive in `is_dangerous_command`; added integer/short/IPv6-mapped IP normalization, DNS resolution, and redirect-hop checking in `validate_safe_url` / `safe_urlopen`.
