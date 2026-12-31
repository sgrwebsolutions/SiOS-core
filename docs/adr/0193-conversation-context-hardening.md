# ADR 0193: Conversation context hardening

## Status

Accepted (Upgrade 119).

## Context

Upgrade 118 (ADR 0192) added conversational corrections and short-term context. Review of that work found five gaps:

1. When the normal router replied that it "couldn't find" a referenced file, or when "the other one" meant the Documents folder, the context module launched `xdg-open` itself. That skipped the checks the normal opener applies, so a refusal was not final.
2. "send that to Alex" asked for a yes, but no pending action was stored, so a following "yes", "do it", "no" or "cancel" was treated as unrelated.
3. "no, the other one" after opening a folder used a fixed Downloads/Documents pair, and folder listings were not recorded as choices.
4. The context lived in one process only, so the desktop and web processes did not share it, and clearing with no SiOS home given wiped every home in that process.
5. Correction and reference phrases were English only.

## Decision

1. **Fail-closed opens.** Every referenced file or folder is opened by routing `open <absolute path>` through the same chat router and opener used for a typed request. If the router refuses, blocks, cannot find, or only proposes the target, that reply is returned unchanged and nothing is launched. The module no longer imports `subprocess` or names `xdg-open`. A regression test checks this.
2. **Real pending follow-ups.** "send that to Alex" (English, French or Russian) stores one bounded pending action for that SiOS home, expiring after 120 seconds. A later "yes" or "do it" (typed or spoken, including French and Russian yes/no words) confirms it once; "no", "cancel" and the equivalent words cancel it; an unrelated request drops it; asking again replaces it instead of adding a second one. SiOS has no way to send a file to another person, so after "yes" it says so honestly, says nothing was sent, and points to the local Safe Share options (a privacy check or a share bundle that stays on this PC). While a risky action from the normal confirmation flow is waiting for yes/no, that question keeps priority.
3. **Alternatives from recorded results.** Folder listings such as "list files in documents" are recorded as candidates, in the order shown. "the second one" and "no, the other one" use those candidates. After a folder is opened, the sibling standard folders that really exist next to it are recorded; "the other one" opens the only other one, or asks which folder when there are several. The fixed Downloads/Documents pair is gone.
4. **Shared, private, scoped context.** The bounded turns (at most 8, 10 minute TTL) and the pending follow-up are mirrored to `dialogue_recent.json` inside that SiOS home, created with mode 0600 and updated under a file lock, so desktop and web processes of the same home share them. Secret-looking requests and paths are still not recorded. Clearing, including when a conversation ends or the user says "bye", removes only the current SiOS home's context, never every home. The file is deleted when the context is cleared or empty.
5. **French and Russian.** Short French and Russian follow-ups are translated to the English forms the existing rules match, for example "en fait mets 30%", "annule ça", "ouvre-le", "l'autre", "le deuxième", "envoie ça à Alex", and "вообще-то сделай 30%", "отмени это", "открой его", "нет, другой", "второй", "отправь это Alex".

## Consequences

- A refusal by the normal opener is final for references.
- Confirmations of a send are real, single-use and bounded, and never claim a file was sent.
- The short-term context is now written to a private local file. It stays on the PC, is limited in size and lifetime, and is removed when the conversation ends.
- Limits: the French and Russian coverage is a fixed set of common phrasings, not full language understanding; SiOS still cannot send files to people; sharing works between processes that use the same SiOS home on the same machine.
