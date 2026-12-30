# Ants (formerly The Hive) — How Verification Works

SiOS's optional peer-to-peer sharing network is called **Ants** (originally built as "Hive"; `sios hive ...` still works as an alias for `sios ants ...`).
It is **off by default** and opt-in. Nothing leaves your computer unless you turn Ants on.

For the full technical reference, see **[docs/ANTS.md](ANTS.md)** and **[ADR 0186](adr/0186-ants-adaptive-verification-quorum.md)** and **[ADR 0188](adr/0188-adaptive-verification-live-ants-path.md)** (how it is wired into the live update path).

## How improvements get verified (Adaptive Quorum)

When a tester shares a small improvement (a skill, prompt, or `lab/` tweak), other Ants computers re-test it in their own sandbox. An improvement is only **sealed** (trusted to apply) once enough independent machines confirm it actually helps and **zero** machines report harm.

Because a brand-new network has only a handful of testers while a mature network has hundreds, the bar scales automatically with the live network size (counting only distinct, reputation-aged computers seen recently):

| Network stage | Active computers | What it takes to seal a fix | Why |
|---|---|---|---|
| **Bootstrap** | Under ~20 | At least **2 independent computers** on **2 different hardware classes** (weak / mid / strong), **0 harm reports**, **plus a maintainer co-signature** | Lets early testers verify fixes quickly while stopping one person with 3 VMs from faking a consensus |
| **Growing** | ~20–200 | **All 3 hardware classes** (weak, mid, strong), at least **2 computers per class**, from **diverse network prefixes**, **0 harm reports** | Spreads trust across real hardware and networks |
| **Mature** | Over 200 (sustained diversity) | **Percentage-based quorum** + network prefix diversity, **0 harm reports**, **no maintainer co-sign needed** for small non-core fixes | Fully community-verified once the network is large enough |

The phase thresholds include **hysteresis** (so the network doesn't flap back and forth) and **automatic step-down**: if the network shrinks or an attack/split-view is detected, SiOS immediately steps back to a stricter phase (all the way to Bootstrap with maintainer co-sign on an attack).

## Per-tier safety

A seal applies **only to the hardware classes that verified it**.
For example, if weak and mid laptops confirm a fix during Bootstrap, weak and mid machines can use it — strong desktops wait until a strong machine confirms it too.

## Staged rollout and automatic rollback

Even after an improvement is sealed:
1. Only about **10%** of matching computers try it first.
2. It widens (10% → 50% → 100%) only if their post-apply measurements do not regress.
3. If a computer sees a regression after applying, it **automatically rolls back** using the local snapshot journal and halts wider rollout.

## What data is shared (and what is never shared)

If you opt in to Ants, verification reports contain **only**:
- Test scores (before/after)
- Timing (milliseconds)
- Coarse hardware class (`weak`, `mid`, or `strong`)
- Whether it worked (`pass` / `fail`)

**Never shared:** your files, chats, usernames, paths, or any personal identifier beyond your anonymous node key. Everything sent is logged locally and summarized in your **Weekly Privacy Receipt**.

## Protected core never changes through Ants

Core parts of SiOS — **boot, chat, voice, UI, installer, and self-improvement** — can **never** be changed by Ants packets, even in the Mature phase. They only ever change through maintainer threshold-signed releases (see [docs/SAFE_SIGNED_UPDATES.md](SAFE_SIGNED_UPDATES.md)).

## Connected to real Ants updates

Since Upgrade 113, these adaptive checks decide real Ants updates: incoming packets, sealing, applying, staged rollout, automatic rollback, `sios ants status`, the Control Center Ants & Power tab, and the weekly privacy receipt. The older rule (confirmation from weak, mid and strong hardware) is kept only as a fallback for the rare case where the network stage cannot be determined, and that fallback never seals anything.

**Maintainer keys are not set up yet.** Maintainer approval in the Bootstrap stage needs maintainer keys, which will be created in a later key ceremony. Until then, Bootstrap approves **no** Ants improvements, so your computer will not apply fixes from other Ants computers. `sios ants status` says so plainly. Ants stays off by default.

Full ants also share the small improvements they kept (small add-ons and lab tweaks, scrubbed of personal details), not only test results. Receive-only ants share nothing.
