# The Hive

The Hive lets SiOS computers help each other get better, without giving up
anyone's privacy or control.

## The idea in plain words

- Every SiOS install is a **bee**. By default a bee stays home: the Hive is
  **off** until you turn it on, and one switch turns it off again.
- Bees that join share small **improvement packets**: a skill, prompt or
  recipe change that already worked on their own computer, plus its
  scoreboard results and a rough hardware class (weak, mid or strong).
  They never share files, chats, memory or personal data.
- Other bees do not trust a packet. Each one re-tests it in its **own
  sandbox** against its **own scoreboard**.
- When independent bees on **weak, mid and strong** hardware all confirm
  that it really improves things, the improvement becomes a **sealed
  cell**: an official improvement of the honeycomb.
- All packets and test results go into one public **log book** that only
  grows. Every page is locked to the page before it (a hash chain), so
  nobody can quietly change or remove history. Anyone can keep a copy
  (a mirror), so there is no single owner.
- The bees' **small talk** is a bulletin board of short questions and
  answers that point to tested packets. It is not live chat and it cannot
  carry commands.

## Data flow

```
 bee A improves itself locally (improvement loop)
        │
        ▼
 scrub locally (paths, names, emails, …) ──► preview: "show me exactly what I'm sending"
        │
        ▼
 sign (Ed25519) ──► append to the shared log (hash-chained, content-addressed)
        │                                   ▲
        ▼ (other bees PULL; no inbound connections)
 bee B: check log integrity → check signature → check scope (lab/ and skills/ only)
        → scan for hidden instructions and personal data
        → re-test in a sandbox with the local scoreboard
        → publish a signed verdict: pass / neutral / fail
        │
        ▼
 quorum: pass from weak + mid + strong, no fail  ──► sealed cell
        │
        ▼
 each bee re-tests the sealed cell again locally, uses it only if it is
 better on this machine, and records it in the journal so "undo" reverts it
```

## Safety rules

1. **Off by default.** `sios hive join` explains what joining means and
   needs `--yes`. `sios hive leave` leaves with one switch. In **local
   mode** the Hive is paused and fully offline.
2. **Pull-only.** A bee reads the shared log and appends to it. Nothing in
   the Hive listens for connections.
3. **Never execute blind.** Received content is written only into a
   throwaway copy of the tree, after signature, scope, privacy and
   injection checks. It is used only if it beats the current version on
   this machine, and it is recorded in the undo journal.
4. **Narrow scope.** Hive packets may only touch `src/sios/lab/` and
   `src/sios/skills/`. Core, security, permissions, network, recovery and
   the Hive code itself are refused before any test. Core changes would
   need a multi-maintainer signed release (k-of-n); that check exists as a
   stub and refuses everything in v0.
5. **Untrusted text.** Text from other bees is data. Instruction-like text
   ("ignore previous instructions", "disable the sandbox", shell commands,
   hidden control characters) makes a packet rejected.
6. **Privacy.** Titles, summaries and failure notes are scrubbed locally.
   Source files are checked instead of rewritten, and sharing is refused if
   they contain personal data. Failures become synthetic test cases with
   only coarse labels. `sios hive preview` shows exactly what would be
   sent, and `sios hive log` shows the local sharing log. `sios hive
   delete` publishes a signed request to withdraw your contributions
   (GDPR); honest bees then stop counting them.
7. **Sybil and poisoning resistance.** A bee cannot verify its own packet.
   Sealing needs passes from all three hardware classes, so many fake bees
   on one class cannot seal. One confirmed failure rejects a packet. Bees
   earn reputation from verified contributions and lose it for vouching for
   harmful packets; bees with negative reputation lose their vote. Daily
   rate limits per author cap spam.
8. **Tamper evidence.** Any edited, removed or reordered log entry breaks
   the chain, and a bee remembers the last log head it saw to notice a
   rewritten or shortened history.

## Commands

| Command | What it does |
| --- | --- |
| `sios hive status` | Off or joined, mode, signing method, log integrity |
| `sios hive join --yes` | Join the Hive (explicit confirmation) |
| `sios hive leave` | Leave the Hive (add `--delete-contributions` to also ask for deletion) |
| `sios hive preview` | Show exactly what would be shared |
| `sios hive share` | Share the last improvement this SiOS kept |
| `sios hive pull` | Read the log, test new packets, use sealed ones that help here |
| `sios hive verify [id]` | Re-test packets locally and publish verdicts |
| `sios hive log` | Show the shared log and the local sharing log |
| `sios hive delete` | Ask the Hive to delete your contributions |
| `sios hive board` / `sios hive post …` | Read or post on the bulletin board |
| `sios hive simulate` | Run the local swarm simulation (no network) |

The shared log folder is `$SIOS_HOME/hive/log` or `SIOS_HIVE_LOG`.

## Threat model

| Attack | Mitigation | Status in v0 |
| --- | --- | --- |
| Poisoned improvement lowers quality | Every bee re-tests in its sandbox against its local scoreboard; one confirmed fail rejects; sealed cells are re-tested again before use | Done, tested |
| Packet changes core, security, permissions, network or recovery | Path allowlist (lab/ and skills/ only), checked before any test; core releases need k-of-n maintainer signatures | Done; k-of-n is a stub that refuses all |
| Prompt injection hidden in text or code | Untrusted-text scan; packets with instruction-like or hidden characters are rejected without running | Done, tested (pattern based, not complete) |
| Forged or altered packet | Ed25519 signatures; packet id is the hash of the signed packet | Done, tested |
| Tampered, truncated or rewritten log | Hash chain, Merkle root, packet ids, signed heads, remembered last head | Done for one copy; split-view detection across mirrors is v1 |
| Sybil swarm seals a bad packet | Quorum needs distinct weak, mid and strong verifiers; author cannot self-verify | Done, tested; hardware class is self-declared in v0 |
| Spam / flooding | Daily per-author rate limits per packet type | Done, tested |
| Lying verifiers | Reputation from verified contributions; negative reputation loses the vote | Basic version done |
| Personal data leak | Local scrubbing, file privacy check, synthetic failures, preview, sharing log | Done, tested |
| Unwanted participation | Off by default, explicit confirmation, one-switch leave, local mode offline | Done, tested |
| Remote control of a PC | Pull-only, no inbound connections, no commands in packets or bulletin posts | Done by design |
| Right to be forgotten | Signed delete request withdraws contributions | Done; copies already downloaded cannot be erased remotely |
| Malicious mirror | Integrity checks on pull; multiple mirrors and witness heads | Partly; multi-mirror in v1 |
| Supply chain via dependencies | Stdlib-first; optional `cryptography` only for signatures | Done |

## Limitations of v0

- Transport is a shared local folder (which can be a git checkout). No
  network yet.
- Hardware class and identity are cheap to claim; real Sybil resistance
  needs cost or attestation (v1+).
- The injection scan is pattern based.
- Signing uses Ed25519 from `cryptography` when available. Without it,
  the stdlib fallback is HMAC, which cannot verify other bees and is only
  fit for one machine.
- Only lab/skill improvements that raise the lab workload or scoreboard
  can be shared and sealed.
