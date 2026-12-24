# ADR 0019 — Liquid-glass form renderer (GPU shader + pre-rendered fallback)

- **Status:** Accepted
- **Date:** 2026-12-24
- **Stage:** 5b (restore the "Breath evolved" glass form)

## Context
The stage 5 UI drew a flat Cairo "peanut". The owner rejected it and asked for the
original look: a glossy, iridescent, peach-to-lavender liquid-glass organic form
with several soft lobes that keeps slowly morphing. The form must look the same on
strong PCs and on weak or GPU-less PCs, must never make a weak machine struggle,
and must never take a shape that reads as phallic.

## Decision
1. **One look, two renderers (`sios.ui.glasswidget.GlassFormView`).**
   - **`gl` (GPU):** a `Gtk.GLArea` runs the GLSL fragment shader
     `ui/assets/glass/glass.frag`. The shader warps and lights the baked sprites
     (`home.png`, `ready.png`, `work_shell.png`, `work_liquid.png`) live. In the
     working state it fills the glass shell with liquid up to a progress level and
     gives the surface a slosh. Samples outside the sprite are forced transparent,
     so edge texels never smear into streaks.
   - **`frames` (CPU):** a pre-rendered loop of the same animation
     (`ui/assets/glass/frames/{home,ready,working,liquid}`, 96 frames per form),
     drawn with Cairo/GdkPixbuf at 12 fps. The working state composites the liquid
     loop under the shell with a Cairo clip at the progress level.
   - The frames are stored as 256-colour palette PNGs with per-entry alpha and
     dithering. That brings the loops down from about 41 MB (RGBA PNG) to about
     6.9 MB. WebP was not used because the ISO image ships neither Pillow nor a
     GdkPixbuf WebP loader. `tools/render_glass_frames.py` regenerates the frames.
2. **Renderer choice and safety.** `SIOS_GLASS_RENDERER=auto|gl|frames`
   (default `auto`). Auto picks `gl` only when a DRM GPU exists (`/dev/dri`).
   Any GL error at realize or render time switches to frames at once. A marker
   file is written before the GL context is created. If the process dies during
   GL init, the next start skips GL once, so a broken driver can never keep the UI
   from starting.
3. **Motion budget.** The animation follows the comfort budget (ADR 0011). Full
   motion redraws at 15 fps and reduced motion at 10 fps. In minimal motion
   (quiet mode, or under 3 GB RAM) the form is a **static frame at 0 fps**: no
   animation timer runs, and the GL path draws with time fixed at 0.
4. **Shape rule.** The form stays compact and balanced, with an aspect ratio
   between 0.8 and 1.25 and several rounded lobes. It must never stretch into a
   tall, narrow or phallic silhouette or split into two stacked balls.
   `sios.ui.glassform.check_shape_safety` checks the procedural shape over time,
   and `check_artwork_shapes` checks the shipped sprites and frames.
   `tests/test_glassform_stage5b.py` enforces both, plus the renderer choice and
   the GL crash fallback.
5. **Controls.** On the ready screen, **Play now** is a translucent glass pill in
   the same peach-to-lavender tones. In Manual mode the **Settings** button is
   vertically centred next to **Terminal**.

## Measured (QEMU-less Xvfb :11, 8 vCPU, software GL/llvmpipe, 1920x1200)
| Path | Screen | CPU (UI process) | RSS | Delivered fps |
|---|---|---|---|---|
| gl (llvmpipe) | home / ready | about 26–28% | about 212 MB | about 15 |
| gl (llvmpipe) | working | about 34% | about 213 MB | about 15 |
| frames | home / ready | about 17–19% | about 300 MB | about 12 |
| frames | working | about 22% | about 407 MB | about 15 |
| quiet (0 fps) | home, both paths | 0.0% | 210 / 298 MB | 0 (static) |

## Consequences
- The UI shows the glossy multi-lobed glass form on every PC, with or without a GPU.
- The CPU fallback costs about 7 MB of assets and more RAM, because it decodes
  the frame loops into memory.
- No real hardware GPU was tested. On this box the GL path runs on llvmpipe.
