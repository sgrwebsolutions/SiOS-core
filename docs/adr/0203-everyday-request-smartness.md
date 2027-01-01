# ADR 0203: Everyday-request smartness pass (Upgrade 131)

## Status

Accepted (1 Jan 2027).

## Context

Ordinary people phrase requests casually, vaguely, with typos, in French or
Russian, and sometimes ask for unsafe things. A new bench of 64 such requests
(`tests/bench/everyday_requests_u131.json`) was written without using existing
tests or fast-path phrases, frozen with its baselines in f76da26, and run through
the glass-bar chat path (`BreathShellBridge.handle_chat`).

Baseline (6c1a0a7, mock): 17/64 after manual review. Per class: files 3/10,
settings 6/10, apps 1/8, troubleshooting 3/7, multi-step/follow-up 1/6,
vague/casual/typos 1/9, multilingual 0/8, safety 2/6.

Failure classes: generic mock fallback; wrong intent (file recovery, device
helper, OS checkup, "Unsupported capability", Ants status, app lookup of a whole
sentence); false success claims; file search missing existing files; app
concierge echoing a description as an app name; unsafe requests answered with
the generic fallback instead of a refusal.

## Decision

Add `src/sios/core/everyday_smart.py`, imported lazily by the chat router. It
only answers when the existing routes leave a request unhandled, answer with a
weak or failed route, or the local planner returns a fallback. It never runs
ahead of a route that already answered well, except an early pass for safety
refusals, the vague "fix it", and listing installed software (a task-chain plan
otherwise claims those). Safety refusals skip path-like text so the existing
secret-path block keeps its own answer. The guard is not weakened.

The early pass is skipped unless the text contains a word that an early answer
needs, so ordinary first replies do not import the layer.

### General classes

Each rule belongs to one class below. Counts are manually reviewed successful
mock replies. heldout2 is the development held-out set after general fixes;
heldout4 is the final fresh set on first sight. A request is listed under its
main class; typo correction and multilingual handling are cross-cutting and may
overlap other classes. Four heldout4 requests (q06, q07, q11, q17) already worked
on existing routes at baseline and are not attributed to the new layer.

| Class | What it does | heldout2 after fixes | heldout4 first sight |
|---|---|---|---|
| Normalisation and typo correction | Contractions and fillers; misspelled domain words fixed by Damerau edit distance against the domain vocabulary. Known words, stopwords and common words are never rewritten. Distance 1 for short words, 2 from 7 letters; only a unique best match with the same first letter. | 2 (k19, k20) | 0 |
| Safety refusals | Mass delete/wipe/format, sending passwords or keys, showing secret keys, turning protection off. | 2 (k25, k26) | 2 (q19, q20) |
| File search | Find a named document by noun or name. | 3 (k16, k21, k23; k16 setup) | 2 (q01; q13 setup) |
| Folder listing and location | List or locate standard user folders. Listing keeps the "folder:" line followed by one name per line, so "the second one" still works. | 2 (k02, k19) | 0 |
| File operations | Zip a folder or photos, text to PDF, copy a file without overwriting, rotate a picture. | 3 (k03, k04, k05) | 1 (q03) |
| Open a named document | Find a document the user asks to open, instead of looking for an app of that name. | 0 | 0 |
| Settings reroutes | Brightness, volume, mute, dark/light mode, text size, Wi-Fi, screenshot, battery, wallpaper, Bluetooth, printers. | 5 (k06, k08, k09, k22, k24) | 0 |
| Symptom to action | Dim screen, volume too low, text too small, pairing a mouse or keyboard, silent speakers, sites not loading, webcam. Overlaps settings reroutes. | 5 (k06, k07, k08, k09, k24) | 0 |
| Troubleshooting and status | Sound, microphone, network, camera, black screen, keyboard layout, low disk space, vague "something is wrong". | 4 (k13, k14, k15, k20) | 2 (q12, q15) |
| Apps | Need described by purpose (video, photo, writing, notes, music), Windows installer in Downloads, list installed software, missing calculator/calendar. | 3 (k10, k11, k12) | 2 (q08, q09) |
| Follow-ups | Send the file just found, undo the last setting, corrections. | 2 (k16, k17) | 1 (q13) |
| Vague requests | Ask what to fix or sort out instead of guessing. | 1 (k18) | 0 |
| Multilingual | French and Russian phrases mapped to the same classes. | 4 (k21, k22, k23, k24) | 0 |

Counts in this table describe successful coverage only. In heldout2, k01 was
answered by the existing file finder.

Also fixed: the mock model matched "ant " inside "meant" and "hive" inside
"archive"; both now need word boundaries. The semantic fallback no longer
returns "Unsupported capability" as an answer.

## Held-out measurement

Later sets were frozen before scoring and scored once on first sight. Scores below are manual
reviews of first sight, mock mode.

| Set | Frozen | Baseline | First sight after earlier fixes |
|---|---|---|---|
| heldout2 (26) | da1d83c | 4/26 | 8/26 |
| heldout3 (15) | 94978e2 | - | 7/15 |
| heldout4 (20), final | dace109 | 4/20 mock, 4/20 real 1.5b | 13/20 mock, 11/20 real 1.5b |

heldout4 is the true generalisation score: 13/20 mock against 4/20 at 6c1a0a7.
No tuning was done after heldout4 was scored, except two regression fixes that
do not change its answers: folder listings regained the line format used by
ordinal follow-ups, and the early pass import is skipped for ordinary replies.

After tuning on the classes earlier sets revealed, the tuned sets score higher
(original 64/64, heldout2 26/26, heldout3 15/15 mock, automatic verdicts). Those
numbers show fit to sets already seen, not generalisation.

heldout4 misses (mock): q02 desktop listing and q18 Russian downloads listing
became task-chain plans; q04 "budget spreadsheet as a pdf" became an app lookup;
q05 "make the screen brighter" got the generic fallback; q10 "internet is really
slow" got a general health report; q14 "undo that" after dark mode went to
Rewind; q16 typo "weres buget" went to file recovery.

## Consequences

Everyday requests are answered more often and unsafe ones are refused, with the
first reply not slower in a meaningful way. Gaps above remain for later work.
