# Ants — SiOS's collective learning network

Every SiOS computer can help every other SiOS computer get better, without
giving up anyone's privacy or control.

## The idea in plain words

Think of an ant colony finding the best path to food (**ant colony
optimization**):

- One ant explores a new path — a recipe to open a tricky file, or a small
  skill/prompt fix that worked better on its own computer.
- Other ants do not blindly trust it. Each ant checks the path in its **own
  sandbox** against its **own scoreboard**.
- Every time independent ants on **weak, mid, and strong** hardware confirm
  that a fix truly helps, they leave a stronger **pheromone trail** (a signed
  verification). Once the trail is strong enough across all three hardware
  classes, the fix is **sealed**: an official improvement of the colony.
- Nobody owns the colony. Every fix and verification goes into an
  append-only, hash-chained **log book** that anyone can mirror.
- Your personal files, chats, passwords, and memory **never** leave your
  computer.

> **Naming note:** The network was originally built as "Hive" in v0 and is
> now called **Ants** everywhere — both user-facing and internally in
> `src/sios/ants/`. Thin backwards-compatibility aliases remain at
> `src/sios/hive/` and `sios hive` so existing scripts and imports keep working.

## Three participation levels (off by default)

You choose how much you want to take part, and you can switch anytime in one
command or one chat sentence:

| Level | Command | What it does |
| --- | --- | --- |
| **Off** (default) | `sios ants level off` | Fully private and offline. Pulls nothing, shares nothing. |
| **Just receive** | `sios ants level receive` | Pulls sealed fixes and recipes only. Shares and publishes **nothing** (not even verifications or acknowledgements). |
| **Full ant** | `sios ants level full` | Receives fixes, checks other ants' fixes in a sandbox (only when the computer is comfortable), and shares your tested fixes. |

In **local mode** (`sios mode local`), Ants is always paused and completely
offline regardless of level.

### First-boot consent screen

On first run (or anytime with `sios ants intro`), SiOS shows a plain-language
explanation with equal-weight choices and nothing preselected:

- **Full ant** / **Just receive** / **Off** / **Decide later**
- **See exactly what's shared** shows a real, scrubbed example packet before
  you decide.
- Choosing **Decide later** keeps Ants off, asks at most **once more after
  7 days**, and then never nags again.
- Your choice is recorded locally with its timestamp, consent text version,
  and hash (GDPR audit trail).

## Privacy you can verify yourself

You don't have to take our word for it:

- `sios ants shared` ("What I shared") lists every packet this computer has
  ever published in plain words. Add `--raw` to inspect the exact JSON.
- `sios ants audit` runs an independent self-check: it re-scans everything
  published for personal data or hidden instructions, and cross-checks the
  public log against your local sharing log to verify nothing left your
  machine quietly.
- `sios ants preview` shows the exact packet that would be shared before
  anything is sent.
- `sios ants delete` publishes a signed request to withdraw all your
  contributions (GDPR). Honest ants stop counting and using them.

## Proof of verification & weighted quorum

- An ant cannot verify its own packet.
- Every packet is signature-checked (Ed25519), scope-checked (`src/sios/lab/`
  and `src/sios/skills/` only — core, security, recovery, and network code
  are always refused), scrubbed, and scanned for hidden prompt/command
  injections before any sandbox runs.
- Each packet carries a cheap **self-benchmark tier proof** (a ~20 ms timing
  fingerprint plus coarse core/RAM buckets) so claimed hardware classes are
  plausibility-checked. *Honest limit: this is a cheap plausibility signal,
  not cryptographic hardware attestation (TPM/TEE).*
- **Weighted quorum per tier:** each hardware class (`weak`, `mid`, `strong`)
  counts votes weighted by reputation and honey (base weight 1, capped at 4;
  negative reputation has weight 0).
  - A tier **passes** when `pass_weight >= 1` and either `fail_weight == 0` or
    `pass_weight >= 2 * fail_weight`.
  - One bad verifier can no longer permanently veto a good fix: additional
    independent ants can re-verify (`sios ants verify --force`) and override
    an isolated malicious fail with a >= 2:1 weighted majority.
- **Comfort-budget aware:** background verification runs only when the
  computer is comfortable (see [NO_LAG.md](NO_LAG.md)).

## Impact, Honey points, Ranks & Genesis Ant

Run `sios ants impact` to see how your computer has helped the colony and how
often the colony has helped you.

**Honey points** (inspired by real honeypot ants) are earned **only** from
verified useful work in the public log:

- **+10 honey** when an improvement or recipe you authored is sealed
- **+2 honey** for each verification that agreed with the final colony outcome
- **+1 honey** for each independent Full ant that applied your sealed fix
  (optional anonymous `applied` acknowledgement, capped at +20 per fix)
- **-5 honey** for an authored packet rejected as harmful; **-3 honey** for
  vouching `pass` on a rejected packet (floored at 0)

**Ranks:**

| Honey points | Rank |
| --- | --- |
| 0 – 19 | `worker` |
| 20 – 59 | `scout` |
| 60 – 149 | `soldier` |
| 150+ | `guardian` |

**Genesis Ant badge:** permanently earned by any identity whose first
verified useful contribution sits within the first 100 log entries (or before
a configured genesis cutoff date). Because it is derived directly from the
append-only log, it is recorded permanently and cannot be forged later.

### Why there is no token or wallet

Honey points are **non-transferable**, with **no cryptocurrency token, no
wallet, and no monetary value**. Keeping them as pure reputation/impact
points avoids EU MiCA regulatory overhead, token scams, and speculative
farming that would flood the colony with low-quality noise. Points reward
genuine useful work and strengthen quorum weighting; if the community ever
wants to evolve incentives later, that decision can be made carefully on top
of a proven, clean system.

## Real transport & split-view protection (v1)

User machines are strictly **pull-only**: nothing on a user's computer ever
listens for inbound connections.

- **Mirrors:** pull from one or more **git mirrors** or **HTTP(S) mirrors**
  (`sios ants mirrors add <url>`, `sios ants mirrors sync`).
- **Submitting (Full ants only):** append signed packets via `git push` to an
  `inbox/<ant_id>` branch, or `POST /submit` to the minimal stdlib
  reference relay (`sios ants relay`), which validates signatures, scope,
  privacy, injection, and rate limits before appending.
- **Split-view & truncation detection:** when multiple mirrors are
  configured, SiOS compares their entry chains and signed heads across all
  mirrors (and against its remembered last head). If any two mirrors disagree
  at any entry, or if history was shortened, SiOS **refuses to proceed** and
  reports the conflict.

## Ants v2 — Real Serverless P2P & Verifiable Privacy Ledger

Ants now includes a real serverless peer-to-peer layer (`src/sios/ants/`, with
`src/sios/hive/` kept as a full compatibility alias):

- **Zero-server bootstrapping (4 layers):**
  1. **Persistent peer cache** (`peers.json`): reconnects directly to last-known
     healthy peers without touching seeds.
  2. **LAN UDP multicast** (`239.255.77.77:47777`): anonymous signed beacons
     discover SiOS PCs on the same Wi-Fi/LAN with no internet or servers.
  3. **Multi-signed community seed list**: anyone can run `sios ants seed`;
     official seed lists require k-of-n Ed25519 signatures.
  4. **Kademlia DHT + Peer Exchange (PEX) + NAT hole-punching**: 160-bit
     XOR-distance routing over UDP, STUN-like observed-address reflection in
     `PONG`, and serverless UDP hole-punch coordination (`PUNCH_REQ` /
     `PUNCH_NOTIFY`).
- **Verifiable Privacy Ledger ("What left my PC"):**
  - Every outgoing UDP datagram passes through a single audited choke-point
    enforcing the **Open Schema Allow-List** (`src/sios/ants/schema.py`),
    local PII/injection blocking, and an append-only SHA-256 hash-chained
    ledger (`outgoing_ledger.jsonl`) whose byte count matches actual socket
    bytes sent (`0` unlogged bytes).
  - Run `sios ants ledger [--raw] [--verify]`, `sios ants proof`, or ask in
    chat: *"What did Ants send?"* / *"Prove Ants privacy"*.
- **Incoming defense & no-lag comfort:**
  - Per-peer reputation, token-bucket rate limiting, and auto-banning of
    malicious peers.
  - Incoming goal recipes are always re-verified in the local Tier A/B sandbox.
  - Background sync pauses automatically when the PC is busy, hot, memory-tight,
    or on a metered connection, with outgoing bandwidth capped per comfort mode.

## Scaling and discovery plan

- **v1 (now):** a seed list of free mirrors (GitHub, GitLab, Codeberg) as
  meeting points; anyone can host and add a mirror.
- **v2 (planned):** direct peer-to-peer via libp2p (Kademlia DHT for
  discovery, NAT hole punching, volunteer relay ants that opt in because they
  accept connections, and mDNS LAN discovery). Everyone keeps a small
  "table of contents" index (names, content hashes, stamps, signed heads);
  recipe bodies are fetched on demand by content hash from any peer;
  checkpoints are signed by many ants so new nodes start from the latest
  state instead of replaying the full history.
- **v3 (planned):** sharded storage (each item kept by about 20 random
  peers), light ants keep almost nothing, and opt-in "archive ants" keep
  everything.
- **Rough size estimate (estimate):** about 5 KB per recipe; 1,000,000
  recipes is about 5 GB network-wide; a typical user holds only a few MB.

## Commands

| Command | What it does |
| --- | --- |
| `sios ants status` | Level, consent record, mirrors, log integrity, rank & honey |
| `sios ants level full|receive|off` | Switch participation level in one command |
| `sios ants intro` | Run the explanation and consent screen |
| `sios ants shared [--raw]` | "What I shared" privacy screen |
| `sios ants audit` | Independent personal-data and unlogged-packet self-check |
| `sios ants impact` | Impact, honey points, rank, and Genesis Ant badge |
| `sios ants preview` | Inspect the exact packet that would be shared |
| `sios ants share` | Share your last kept improvement (Full ants) |
| `sios ants pull` | Sync mirrors, verify (Full ants), apply sealed fixes |
| `sios ants verify [id] [--force] [--now]` | Re-test packets locally (comfort-budget aware) |
| `sios ants mirrors list|add|remove|sync` | Manage and verify git/HTTP(S) mirrors |
| `sios ants relay --port 8765` | Run the minimal stdlib HTTP reference relay |
| `sios ants delete` | Request withdrawal of your contributions (GDPR) |
| `sios ants board` / `sios ants post ...` | Structured bulletin board |
| `sios ants simulate` | Run the mixed-level multi-mirror local swarm simulation |

(`sios hive ...` remains a compatibility alias for all commands above.)

## Honest limitations of v1

- **No public seed mirrors deployed yet:** transport is verified locally with
  multiple git mirrors and a localhost HTTP relay; public GitHub/GitLab/Codeberg
  seed mirrors will be published when SiOS ships its bootable image.
- **Tier proof is not hardware attestation:** the self-benchmark raises the
  bar against casual Sybils, but without TPM/TEE attestation a determined
  attacker could still forge timing JSON.
- **Injection scan is pattern-based:** it catches prompt-spoofing markers,
  control characters, and dangerous shell/Python/network calls, but static
  patterns are never complete; the sandbox and narrow path allowlist remain
  the primary defense.
- **Right to be forgotten:** `sios ants delete` withdraws contributions for
  honest ants, but copies already downloaded by third parties cannot be
  remotely erased.


## Ants v3 Hardening (Transport Encryption, Relays & Volunteer Seeds)

- **Mandatory Noise_XX transport encryption (`src/sios/ants/crypto.py`):**
  All unicast peer-to-peer UDP datagrams use `Noise_XX_25519_ChaChaPoly_SHA256`
  with Ed25519 -> X25519 identity binding, 64-bit sliding-window replay
  protection, and automatic forward-secret session rekeying. Plaintext unicast
  downgrade attempts are rejected immediately and penalized/auto-banned.
- **Exact encrypted Privacy Ledger (`src/sios/ants/ledger.py`):**
  Every outgoing datagram — including Noise handshake frames and AEAD-encrypted
  messages — logs both its validated plaintext content (for PII/schema audit)
  AND exact encrypted wire byte length + SHA-256, proving `unlogged_bytes == 0`.
- **Opt-in zero-knowledge circuit relays (`src/sios/ants/relay_circuit.py`):**
  Disabled by default on user PCs. Volunteer nodes (`sios ants seed --relay`)
  forward only opaque `ANT3` encrypted frames for peers behind strict
  symmetric or carrier-grade NAT, with per-peer rate limits, circuit caps,
  relay reputation, and automatic fallback when hole-punching fails.
- **Volunteer seed & DNS TXT bootstrap (`src/sios/ants/seeds.py`):**
  Optional DNS TXT seed records (`v=ants1;ip=...;port=...;id=...;relay=1`)
  plus k-of-n multi-maintainer signed seed lists (`sios ants seed-sign`).
  Both `DEFAULT_SEED_LIST` and `DEFAULT_DNS_SEEDS` stay empty until public
  rollout. See `docs/ANTS_SEED_OPERATOR.md`.
