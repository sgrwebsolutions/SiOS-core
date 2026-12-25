# ADR 0047: Ask for an App, Get an App

- **Status:** Accepted
- **Date:** 2026-12-25
- **Scope:** `src/sios/apps/`, Goal Engine, CLI, Manual Mode "Your apps" launcher, Helper

## Context

Users often ask for small, personal tools ("a timer that beeps every 25 min", "track my fuel expenses", "convert HEIC photos to JPG", "an app to read PDFs aloud") or standard software ("something to cut my videos"). Installing bloated or mismatched apps is frustrating, while raw unconstrained LLM codegen is unsafe and brittle on weak offline models.

## Decision

1. **Proven Apps First (`src/sios/apps/finder.py`):**
   - Always searches curated proven Linux/Flatpak/web apps first and proposes the best 1–2 with a plain one-line *why* (e.g. LosslessCut or Kdenlive for cutting videos).
   - Recommends building a custom mini-app when no exact proven app fits or the need is small/tailored.

2. **7 High-Quality Breath Evolved Templates (`src/sios/apps/templates.py`):**
   - `timer`, `converter`, `tracker`, `viewer`, `recorder`, `file_batch`, `dashboard`.
   - Works 100% offline with weak models: local LLMs (`qwen2.5:3b`) only fill validated JSON parameters (title, accent color, fields/interval/extensions, permissions), with deterministic EN/FR/RU NLP fallback.
   - Each generated app ships `app.py` (Breath evolved GTK4 UI + `--smoke` / `--cli` modes), auto-generated `test_app.py`, a custom iridescent `icon.svg`, and `manifest.json`.

3. **Declared Permissions & Mandatory `bwrap` Sandbox Verification (`src/sios/apps/maker.py`):**
   - Permissions (`files`, `network`, `mic`) are declared explicitly on the spec and shown to the user.
   - Before registration, every generated or edited app must pass: (1) static safety gate (`check_script_safety`), (2) `py_compile`, (3) auto-generated `test_app.py`, and (4) `app.py --smoke` inside `bwrap` (`--unshare-net` unless granted, isolated tmpfs, no access to user `$HOME`).

4. **Versioned Iteration, Rollback & Opt-In Signed Ants Sharing:**
   - Editing an app ("change color to green", "add column station") archives `versions/vN/`, triggers a Rewind snapshot, re-verifies in `bwrap`, and bumps the version; `sios apps rollback` restores any prior version.
   - Sharing to Ants requires explicit user consent (`allow_share=True`), signs the bundle digest, records in `PrivacyLedger`, and imported bundles NEVER auto-run without passing SHA-256 + static safety + local `bwrap` sandbox verification first.

## Consequences

- Even a weak offline PC can go from a plain-language sentence to a tested, sandboxed Breath evolved mini-app in ~100 ms (template path) or a few seconds (`qwen2.5:3b`).
