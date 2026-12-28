# ADR 0153: Native GTK4 Breath Conversation Polish & Smooth Glass Rendering (Upgrade 77)

- **Status**: Accepted
- **Date**: 2026-12-28

## Context
Upgrade 76 unified the native GTK4 Breath desktop with the shared `chat_router` and `mode_bridge` pipeline, but several user-facing rough edges remained on the native desktop:
1. `Agent` fallback was initialized with `never_confirm`, causing any confirm-level Agent tool call to fail automatically.
2. Every non-manual reply forced `go_home()`, discarding the user's current view (Manual or Hybrid).
3. Replies were truncated at 320 characters on screen and 240 characters for TTS speech.
4. Mode-switch detection matched broad substrings (`my files`, `show files`, `open desktop`, `manual mode`), hijacking normal file requests like `organize my files`.
5. An empty Agent reply reported `Done.` even when nothing happened.
6. Pre-rendered Breath glass frames used Pillow `FASTOCTREE` quantization without working RGBA dithering, producing visible color banding on Weak PCs and CPU-fallback frames.
7. Voice input did not propagate `input_style='voice'`, requests had no calm inline working indicator, pending proposals lacked Yes/No buttons, and Hybrid mode was visually indistinguishable from Talk mode.

## Decision
- **GUI Confirmation Bridge (`NativeConfirmBridge`)**: Added a thread-safe, bounded-timeout confirmation bridge in `src/sios/ui/native_chat.py` wired into `BreathApp`. Normal Agent confirmations display a plain-English question with Yes/No buttons and accept natural typed/spoken yes/no replies, failing closed on timeout, window close, or a new unrelated request. High-risk, privileged, and taint-gated prompts route directly to the out-of-band `NativeApprovalVerifier` GTK4 dialog (never inline chat yes/no, never stdin).
- **View Preservation & Distinct Hybrid Mode**: `_run_agent_prompt` preserves the user's current screen (Talk, Hybrid, or Manual) unless an explicit mode-switch action is returned. Manual mode renders replies in a dismissible banner without jumping home. Hybrid mode displays a subtle frosted-glass quick-launch dock (`Files`, `Apps`, `Windows`, `Terminal`, `Settings`) while Talk mode remains uncluttered.
- **Full Scrollable Replies & Sentence-Aware Speech**: Wrapped `reply_lbl` in a `Gtk.ScrolledWindow` below the glass bar (never covering it) showing the full reply text, and added `prepare_speech_text()` to speak complete sentences or word boundaries without mid-word truncation.
- **Strict Mode Switching & Honest Empty Replies**: Replaced broad substring checks with anchored `detect_mode_switch_intent()`, letting file requests reach `chat_router`. Empty Agent replies now explain honestly that no response was returned and nothing was changed.
- **Voice Continuity & Calm Working State**: `_submit_voice_text` routes through `_submit_prompt_text(..., input_style='voice')` into `handle_native_chat` and `route_chat_message`, recording `input_style='voice'`. A calm inline `Working on that…` pill is shown while requests run.
- **Smooth Breath Glass Rendering**: Weak-PC `glass_lite` mode now loads the pristine full-RGBA still sprites (`home.png`, `ready.png`, `work_shell.png`, `work_liquid.png`) directly (1 image, zero extra RAM, zero banding). `tools/render_glass_frames.py` now applies Bayer 4x4 ordered dithering before `FASTOCTREE` quantization and all 4 animated frame loops were re-rendered.

## Consequences
- Native desktop users can complete multi-step Agent and router tasks with natural Yes/No replies or button clicks without weakening any Audit 1–5 out-of-band security controls.
- Both Weak-PC static glass and CPU-animated glass frames are free of posterization banding.
