# ADR 0073: Audit Remediation — Fail-Closed Permission Broker, Prompt-Injection Gate, Local-Only LLM & Mandatory Bubblewrap

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
An external security audit identified six critical security holes plus command-guard and SSRF bypasses across SiOS-core:
1. Self-approval bypass (`change_setting` could turn off `confirmations`), plus `run_goal` / `hive_control` auto-approving when `confirm` was `None`.
2. Prompt-injection defense (`detect_prompt_injection` / `enforce_untrusted_action_gate`) existed in `guard.py` but was not wired into the live `Agent` tool loop, and `read_file` could read `~/.ssh/id_rsa` and symlinks to private keys.
3. Un-isolated subprocess fallbacks when Bubblewrap (`bwrap`) was missing or failed in Ants verifier, goal sandbox, and Borrow Power.
4. Local mode could still fall back to OpenAI when Ollama was down and `OPENAI_API_KEY` was set.
5. Hardcoded `root:sios` / `sios:sios` passwords, auto-root login, and blanket `NOPASSWD:ALL` in `scripts/build_iso.sh`.
6. Self-reported reputation/age/ASN peer voting in Ants Chain; `cheat_mode` in Borrow Power product code, home-made XOR fallback cipher, and name-only model hash attestation.
7. Command guard missed `rm -r -f ~` / `find ~ -delete` while falsely blocking `"dd"` inside `git commit -m "add"`; SSRF guard missed integer/short IPv4 (`127.1`, `2130706433`), DNS-resolved private IPs, and redirect hops.

## Decision
1. **Single Fail-Closed Permission Broker (`src/sios/security/broker.py`):**
   - Route all `Agent._run_tool` executions through `PermissionBroker`.
   - Missing/`None`/raising `confirm` callbacks ALWAYS deny (fail-closed).
   - Permanently lock `confirmations`, `confirm_risky`, `ask_before_risky_actions`, and safety settings out of `change_setting`.
   - Pass `confirm` into `run_goal` and `hive_control` (fail-closed `lambda _: False` default; explicit confirmation required for sharing-level changes).
2. **Live Prompt-Injection Taint Gate & Secret-File Hard-Deny:**
   - `PermissionBroker.observe_tool_output` taints the turn whenever `read_file`, `browse`, `web_search`, or directory tools return untrusted data and runs `detect_prompt_injection`.
   - Once tainted, any subsequent write/shell/setting/goal/hive/network tool call must pass `enforce_untrusted_action_gate` and explicit user approval.
   - `is_secret_read_path` resolves symlinks via `os.path.realpath` and hard-denies `~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.kube`, `~/.config/gh`, `/etc/shadow`, `$SIOS_HOME/keys`, `$SIOS_HOME/sealed_keys`, `id_rsa`, `id_ed25519`, `*.pem`, `*.key`.
3. **Hard-Block Cloud LLMs in Local Mode (`src/sios/llm.py`):**
   - When `mode == "local"`, `select_backend` and `OpenAICompatLLM.complete` refuse remote cloud endpoints (returning `LocalOnlyRefusalLLM` with zero network calls), even if Ollama is down and `OPENAI_API_KEY` is set.
4. **Mandatory Fail-Closed Bubblewrap + Un-Forgeable Voting & Borrow Power:**
   - Remove all un-isolated subprocess fallbacks in `ants/verifier.py`, `goals/sandbox.py`, and `power/worker.py` — if `bwrap` is unavailable, refuse to run (`bwrap_unavailable_fail_closed`). Run with `--unshare-net --clearenv --cap-drop ALL --tmpfs /tmp`, minimal read-only system binds, no host `$HOME`, and seccomp BPF.
   - `updates/chain.py` rejects self-reported reputation/age/subnet/ASN fields and requires locally registered `trusted_peers` plus `verify_official_update_signature` for pinned maintainer root keys.
   - Delete `cheat_mode` from `power/worker.py`, delete home-made XOR cipher fallback from `power/crypto.py` (require `ChaCha20Poly1305` AEAD), and make `attest_model_hash` SHA-256 hash actual model weight files on disk (returning `""` if absent).
5. **ISO Hardening (`scripts/build_iso.sh`):**
   - Lock `root` (`passwd -l root`) and `sios` (`passwd -l sios` until first-boot setup), remove auto-root login, and replace blanket `NOPASSWD:ALL` with narrow allowlisted `/usr/local/libexec/sios-priv-helper`.
6. **Token-Aware Command Guard & DNS/Redirect-Safe SSRF Guard (`src/sios/security/guard.py`):**
   - `is_dangerous_command` blocks `rm -r -f ~`, `find ~ -delete`, and standalone `dd` while allowing `git commit -m "add feature"`.
   - `validate_safe_url` + `safe_urlopen` normalize integer/short/hex/octal/IPv6-mapped IPs, resolve DNS via `socket.getaddrinfo`, block all non-public IPs, and re-verify every HTTP redirect hop.

## Verification
- Live adversarial red-team suite: `tests/test_audit_redteam.py` (7/7 passing against real `Agent`, `tools`, `select_backend`, `bwrap`, `AntsChain`, `PowerWorkerServer`, `guard`, and `build_iso.sh`).
- Full unit test suite (`bash scripts/test.sh`) and chroot E2E suite (`bash tools/e2e/run.sh`).
