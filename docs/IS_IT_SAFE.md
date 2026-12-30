# Is SiOS safe?

Here's how SiOS protects your computer and your privacy, and where this beta still has limits.

## What "self-improving" means

If SiOS notices it handles a task badly, it tries a small fix in a **sandbox**: an isolated test area separate from your real system. It runs tests, compares the results, and keeps the fix only if it's better. Every saved change is recorded, and you can roll it back.

## What protects your PC

- The core parts (starting up, chat, voice, the screen interface, the installer, and self-improvement itself) can't be changed by self-improvement or by other users. They change only through official releases.
- All other self-improvements are tested in the sandbox first. SiOS saves a copy before applying one and automatically restores it if the change makes things worse.

## Sharing improvements through Ants

Ants is an optional network where SiOS computers share improvements directly with each other. It is **off by default**, and you can turn it off anytime.

- **What is shared:** test results (scores, timing, and whether a fix worked), a broad hardware category (weak, mid or strong PC), and the small fixes themselves after removing personal details. Never your personal files, chats, audio or other personal data. You can also choose to only receive fixes.
- **How a fix earns trust:** other computers retest it themselves. In this beta, an improvement needs approval from computers in all three hardware categories, excluding the computer that proposed it. Your PC tests it again before using it.
- **Newer checks, not yet connected:** we also built checks that adapt to the network's size. With few testers, they need two PCs of different hardware categories plus approval from a project maintainer (a person who runs the project), making it harder for one person running several virtual machines to fake approval. As the network grows, they require more computers. They also send a fix to about 10% of PCs first and undo it automatically if it causes problems. These newer checks are in the code but don't yet control normal Ants updates.

## Check what left your PC

The weekly privacy receipt lists what your PC sent and where. Ask SiOS "what did my PC share this week?" or run `sios privacy receipt`. Run `sios privacy verify` to check that the receipt hasn't been altered.

## This is still a beta

- The beta is **not digitally signed**. The USB maker checks the download against the official release's **checksum** (a fingerprint that shows the file is identical to the published one) and stops if they don't match.
- We've tested mostly in virtual machines, not on many real PCs.
- **Back up your files before installing.** No software can promise it will never fail.

## Want the details?

- [Self-improvement](SELF_IMPROVEMENT.md) · [Rewind](REWIND.md) · [Safe updates](SAFE_SIGNED_UPDATES.md)
- [Ants verification](HIVE.md) · [Ants technical guide](ANTS.md) · [Verification design](adr/0186-ants-adaptive-verification-quorum.md)
- [Privacy receipt](PRIVACY_PROOF.md) · [Voice privacy](VOICE_PRIVACY.md)
- [How to test the beta](TESTING.md) · [Security threat model](THREAT_MODEL.md)
