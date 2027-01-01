# Is SiOS safe?

How SiOS protects your computer and privacy, and this beta's limits.

## What "self-improving" means

If SiOS notices it handles a task badly, it tries a small fix in a **sandbox**: an isolated test area separate from your real system. It runs tests, compares the results, and keeps the fix only if it's better. Every saved change is recorded and can be rolled back.

## What protects your PC

- The core parts (starting up, chat, voice, the screen interface, the installer, and self-improvement itself) can't be changed by self-improvement or by other users. They change only through official releases.
- All other self-improvements are tested in the sandbox first. SiOS saves a copy before applying one and automatically restores it if the change makes things worse.

## Sharing improvements through Ants

Ants is an optional network where SiOS computers share improvements directly with each other. It is **off by default**, and you can turn it off anytime.

- **What is shared:** if you opt in at the "full" level, your PC shares the small improvements it kept (only small add-ons and lab tweaks, after removing personal details) and test results (scores, timing, whether a fix worked, and its hardware category (weak, mid or strong)). Never your personal files, chats, audio or other personal data. At the "receive" level you only receive fixes and share nothing.
- **How a fix earns trust:** other computers retest it themselves, and your PC tests it again before using it. A fix is only used on the hardware categories that confirmed it.
- **Checks that adapt to network size:** with few testers, a fix needs two PCs of different hardware categories plus approval from a project maintainer, so one person running several virtual machines can't fake approval. As the network grows, more computers are required. A fix goes to about 10% of matching PCs first, then 50%, then everyone, and is undone automatically if it causes problems.
- **Current limit:** maintainer approval needs maintainer keys, and those don't exist yet. Until they do, the small-network stage approves **no** Ants fixes, so your PC won't apply improvements from other Ants computers. `sios ants status` says this plainly.

## Check what left your PC

The weekly privacy receipt lists what your PC sent. Ask SiOS "what did my PC share this week?" or run `sios privacy receipt`. Run `sios privacy verify` to check that the receipt hasn't been altered.

## SiOS 0.2.5 is still a beta

- The beta is **not digitally signed**. The USB maker checks the download against the official release's **checksum** (a fingerprint that shows the file is identical to the published one) and stops if they don't match.
- Testing has been mostly in virtual machines. The voice changes have not been tested with a real microphone yet.
- **Back up your files before installing.** No software can promise it will never fail.

## Want the details?

- [Self-improvement](SELF_IMPROVEMENT.md) · [Rewind](REWIND.md) · [Safe updates](SAFE_SIGNED_UPDATES.md)
- [Ants verification](HIVE.md) · [Ants technical guide](ANTS.md) · [Verification design](adr/0188-adaptive-verification-live-ants-path.md)
- [Privacy receipt](PRIVACY_PROOF.md) · [Voice privacy](VOICE_PRIVACY.md)
- [Download 0.2.5 beta](https://github.com/sgrwebsolutions/SiOS-core/releases/tag/v0.2.5-beta) · [How to test the beta](TESTING.md) · [Security threat model](THREAT_MODEL.md)
