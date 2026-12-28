# ADR 0159 — Deeper Local AI (Upgrade 83)

- **Status:** Accepted
- **Date:** 2026-12-28
- **Scope:** `src/sios/agent.py`, `src/sios/tools.py`, `src/sios/toolkit.py`, `src/sios/llm.py`, `src/sios/comfort/toolpick.py`, `src/sios/memory/{adaptive,legacy}.py`, `src/sios/apps/{forge,forge_builders}.py`, `src/sios/core/{personal_recipes,chat_router,pending_confirm}.py`, `src/sios/ui/native_chat.py`

## Context
SiOS already had local AI building blocks (`Agent`, `OllamaLLM`, `AdaptiveMemoryStore`, `AppForge`, `personal_recipes`, and `comfort.placement`), but several real integration gaps prevented them from feeling like a cohesive, adaptive personal OS in native Breath chat:
1. Unscripted file tasks (`summarize`, `count PDFs`, `batch rename`) lacked focused tools in `toolpick` and clean reply sanitization/wall-clock bounds in `Agent`.
2. `AdaptiveMemoryStore` stored facts and preferences, but `context_summary()` omitted `fact` items, `forget` in chat did not clear `AdaptiveMemoryStore`, and `Agent` did not always scope `memory_context()` to `base_dir`.
3. "Ask for an app, get an app" requests were not wired from native chat to `AppForge`, and `"build me a habit tracker app"` was hijacked by `_route_habits`.
4. Personal recipes lacked explicit save/delete chat routing and lacked hard safety rejection against protected core files and secret paths.
5. `OllamaLLM` defaulted to a fixed `num_ctx=8192` and `timeout=180s` regardless of hardware tier when comfort placement was inactive.

## Decision
Connect and harden the existing subsystems end-to-end without introducing disconnected utilities:
1. **Unscripted tasks & Agent hardening:** Add bounded, secret-safe `count_files`, confirmation-gated undoable `batch_rename`, and `personal_recipe` tools; add `is_secret_path()` guards to `tool_disk_usage`; expand `comfort.toolpick` so small local models receive a compact, relevant tool subset; sanitize `Agent` replies to strip `<tool_call>`/`<think>`/raw JSON and enforce bounded wall-clock turn limits with graceful fallback.
2. **Adaptive preference memory:** Add `AdaptiveMemoryStore.forget_matching()`, include `fact` and `preference` items in `context_summary()` with secret-path filtering, unify `legacy.forget/recall/memory_context` across both stores with `base_dir`, and wire `_route_forget` + secret-path rejection in `_route_remember`.
3. **Ask for an app, get an app:** Wire `_route_app_forge` (placed ahead of `_route_habits` and scoped so notes/backups/checkpoints are never hijacked) to `pending_confirm` actions `app_forge_build` and `app_forge_open`, using `AppForge` (static safety check, `bwrap` sandbox verification, Ed25519 signing, Rewind checkpoint, zero-root install, and verified `launch_app()`), plus a dedicated Tip Calculator offline builder.
4. **Reusable personal recipes:** Add `validate_recipe_safety()` rejecting protected core files (`protected_manifest.json`, `src/sios/`, system paths), `is_secret_path()`, secrets, `sudo`, `eval`/`exec`, and shell injection in both `save_recipe()` and `run_recipe()`; wire save/list/run/delete and mutating-run confirmation into `chat_router` and `pending_confirm`.
5. **Hardware-tiered local LLM tuning:** Add `HardwareLLMProfile` and `hardware_llm_profile()` producing distinct bounded `num_ctx`, `num_thread`, `num_predict`, `timeout_s`, `keep_alive`, `num_gpu`, and jargon-free `plain_summary` for weak, mid, and strong hardware, wired into `OllamaLLM` and `hardware_info`.

## Security & Privacy Invariants
- Zero `sudo`, zero `shell=True`, zero `eval()`/`exec()`, zero external CDNs, zero `innerHTML` with API data.
- `is_secret_path()` enforced across file tools, memory injection, app launch, and personal recipe validation.
- Destructive/mutating agent actions remain confirmation-gated (fail closed when no UI is available) with undo/Rewind snapshots.
- Protected core files remain immutable to self-written apps and personal recipes.
