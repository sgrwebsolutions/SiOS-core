# ADR 0098: Ants Hive Chain Explorer, Privacy Proof and Test Temp-Dir Hygiene

## Status
Accepted

## Context
The local Ants blockchain (`SIOS_HOME/ants/sync/chain.json`, written by
`sios.ants.sync.AntsSyncNode`), the outgoing privacy ledgers, honey/reputation from the
Hive log and the Borrow Power fair-share credits (`SIOS_HOME/power/credits.json`) could
only be inspected from the command line. The Breath Evolved Control Center had no
read-only place to see the chain height, recent blocks and whether the chain and the
privacy record still verify.

Separately, `tests/helpers.py` created `/tmp/sios-home-*` and `/tmp/sios-proj-*`
directories that were never removed, so repeated full-suite runs filled `/tmp` with
tens of thousands of directories and exhausted inodes.

## Decision

### Backend: `src/sios/ui/hive_explorer_api.py`
- `GET /api/ants/chain/live` reads the chain file, `sync_peers.json`, the Hive log and
  `power/credits.json` directly. It never instantiates `AntsSyncNode` (which writes a
  genesis block, sync state and an identity key), never calls `ensure_home`,
  `hive_dir` or `power_root` (which create directories), never uses the auto-healing
  JSON reader, never loads or unseals keys and never opens a socket.
  It returns `chain` (`initialized`, `height`, `block_count`, `tip_hash`,
  `genesis_hash`, `chain_valid`, `issues`, up to 10 newest `recent_blocks` with
  `height`/`index`, short `hash`, short `prev_hash`, `timestamp`, `tx_count`/
  `entries_count`, `kind` and `summary`), `reputation` (local honey, Hive reputation,
  rank, verified contributions, peer and quarantined-peer counts), `credits` (balance,
  free baseline, earned and spent totals) and
  `privacy_guarantee: "100% local verification — zero personal data on-chain"`.
  A missing chain file is reported as an uninitialized chain at height 0 that is valid.
- `POST /api/ants/chain/verify` re-checks the canonical genesis block and, for every
  later block, `sios.ants.blockchain.verify_block_structure` (height order, `prev_hash`
  link, transaction Merkle root, block hash, proposer Ed25519 signature, transaction
  sandbox and attestation signatures). It then audits every existing outgoing privacy
  ledger with `PrivacyLedger.verify_chain` and scans ledger lines and chain blocks with
  `sios.ants.verify_privacy.scan_outbound_for_pii`. It returns `ok`, `chain_valid`,
  `privacy_clean`, `blocks_checked`, `issues` and `verified_at`. The request body is
  ignored. Nothing is broadcast, uploaded or written.
- Both routes are registered in `web_shell.py` through small lazy-import handlers, so
  `do_GET`/`do_POST` stay under 250 lines and the CLI import path does not load UI code.

### Control Center
- A **Hive Chain & Privacy Proof** card is added to the existing Ants & Power tab
  (tab id `ants`): chain-valid badge, height, truncated tip hash, honey/reputation and
  Borrow Power credit pills, a summary, the recent blocks list and a
  **Verify Chain & Privacy Proof** button that shows the live result.
  All API data is rendered with `document.createElement` and `textContent`.
- The card loads only when the Ants & Power tab loads while the drawer is open. No new
  top-level tab is added and the initial page load makes no Control Center fetches.

### Offline chat
- Read-only intent `hive_chain_status` matches "ants blockchain", "hive chain",
  "ants chain", "blockchain", "privacy proof", "borrow power credits", "honey points"
  and "ants ledger". It replies with the height, integrity, honey and credits summary,
  adds the local verification result when the phrase asks to verify, check, audit or
  prove, and suggests the allowlisted `ants` tab for the deep-link pill.
  "I wanna use the pc manually" still switches to Manual Mode unchanged.

### Test temp-dir hygiene
- `tests/helpers.py` records every root created by `isolate_home()` and
  `copy_project()` (the `sios-proj-*` parent of the copied tree) and registers one
  `atexit` handler that removes them with `shutil.rmtree(..., ignore_errors=True)`.
  Directories stay available for the whole test process and disappear when it exits.
  No existing test depends on these directories surviving process exit.

### Shared SIOS_HOME binding lock
- The Control Center loads the cards of a tab in parallel. Six UI API modules
  (`games_clipboard_api`, `helper_recipes_api`, `models_voice_api`,
  `perf_recovery_api`, `quick_journal_api`, `self_improve_api`) each bound
  `SIOS_HOME` to the shell base dir under their own lock, so parallel requests did
  not exclude each other: one request could restore `SIOS_HOME` while another was
  still reading, and that reader then saw a different home (for example the
  Goal Recipes card intermittently showed the self-written count of another home).
  All six now share one re-entrant lock from `src/sios/ui/home_scope.py`.

## Consequences
- Users can inspect and verify the local Hive chain and privacy record from the
  Ants & Power tab or offline chat without any network traffic or state change.
- Full test runs no longer leak `sios-home-*`/`sios-proj-*` directories into `/tmp`.
