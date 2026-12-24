# ADR 0012: The Hive — opt-in sharing of improvements with proof of verification

## Status

Accepted (Hive v0, local simulation)

## Context

The user wants every SiOS install to be able to help the whole project
improve, like a resilient network, while sharing only what is needed to
improve and nothing else. Improvements from strangers must never become a
threat to security, privacy or the user's computer.

## Decision

- Each install ("bee") may opt in. The Hive is off by default, joining
  needs explicit confirmation, leaving is one switch, and local mode stays
  offline.
- Bees share signed, content-addressed **improvement packets** that hold a
  lab/skill change, its scores and a coarse hardware class. Packets are
  scrubbed locally. Bees are pull-only.
- Packets go into a public append-only, hash-chained Merkle log that can be
  mirrored anywhere (a folder or git mirror in v0).
- A receiver checks the log, signature, scope (lab/ and skills/ only),
  privacy and untrusted text, then re-tests in its own sandbox against its
  local scoreboard.
- An improvement is **sealed** only when independent bees on weak, mid and
  strong hardware confirm it improves things and none finds it harmful
  (proof of verification). A bee still re-tests a sealed cell locally and
  uses it only if it helps this machine. Applied cells are journaled for
  undo.
- Core changes are never Hive packets; they need a multi-maintainer
  k-of-n signed release (stub in v0).
- Reputation, rate limits and the tier-diverse quorum limit Sybil and
  poisoning attacks. A structured bulletin board replaces free-form chat.

## Consequences

- Improvements spread between machines without trusting any single bee,
  server or owner.
- Every received change goes through the same sandbox, measure and
  rollback gate as local self-improvement.
- v0 proves the rules on one machine. Hive v1 adds real transport
  (git/HTTPS mirrors, later peer-to-peer), multi-mirror consistency checks
  and stronger identity.
