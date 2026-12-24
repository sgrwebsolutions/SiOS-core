# ADR 0013: Open anything

## Status

Accepted (milestone 3)

## Context

The user wants to say "open this" and have SiOS find the best way by
itself, using Linux apps when they exist and Wine or alternatives when
they do not, without IT hassle and without bare errors.

## Decision

- Detect the target by magic bytes plus extension, or as an app name.
- Try a saved local recipe, or a sealed Hive recipe for this target, first.
- Then walk a ladder: installed app, native distro package, known Linux
  equivalent, Wine in a per-app prefix (inside bubblewrap when available),
  then a web version or alternative explained in one friendly sentence.
- Verify each attempt (window appeared, process alive, clean exit, or a
  headless check) and fall through on failure.
- Trusted installs happen without step-by-step prompts and are journaled
  for undo. Downloaded programs ask once.
- Mac files get an honest explanation and the closest alternative.
- Recipes are declarative data and can be shared as Hive `recipe` packets
  through the existing scrubbing, signing, verification and quorum.

## Consequences

- Common files and apps open without the user knowing about packages,
  Wine or file types.
- Failures become friendly alternatives instead of errors.
- Working recipes spread through the Hive, so later users skip trial and
  error.
