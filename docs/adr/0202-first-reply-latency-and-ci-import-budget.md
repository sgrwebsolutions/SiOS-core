# ADR 0202: First rules-chat reply latency and stable CLI import-time checks (Upgrade 130)

## Status

Accepted (1 Jan 2027).

## Context

Upgrade 128 made `sios.core` exports lazy, so the dialogue and security modules
load on the first chat reply instead of at router import. On the weak VM
(2 vCPU, 2 GiB, TCG) the first rules-chat reply measured after the router import
was 1769.5 ms, against 1627.4 ms before Upgrade 128. Router import itself stayed
faster (about 243 ms against about 600 ms).

Separately, `tests/test_wine_spaces_u125.py::test_static_invariants_and_import_speed`
failed on the first CI attempt (runs 53066549825, 53068171908, 53072527567).
The failing samples were all above 45 ms (best of 3: 63.7, 54.2, 66.6).
`import sios.cli` still loads only `sios` and `sios.cli` (62 modules) on both
4705ef6 and 4faf95a, and takes about 8 ms on the host. The failures were machine
speed and contention, not a heavier import.

## Decision

Do not add a background warmup thread. The frozen benches start a fresh child
process for each sample, so a warmup in the long-lived glass bar cannot change
that first-reply metric, and a thread would add idle wakeups.

Instead, defer imports that the first reply does not need:

- The security guard loads on first use from dialogue state, assistant context,
  multilingual fast path, task chain, task planner, everyday tasks, human
  shortcuts and the compatibility runner. The secret-path mention check loads
  the guard only when a token looks like a path. The watchdog imports the
  permission broker only for type checking. Ants settings import signing only
  inside `identity()`.
- Standard-library modules that the disk-space reply does not use (`uuid`,
  `difflib`, `secrets`, `mimetypes`, `subprocess`, `zipfile`, `tarfile`,
  `urllib.parse`, `shutil`) load on first use. Disk space uses the same
  `os.statvfs` formula as `shutil.disk_usage`.
- Where tests patch `module.subprocess`, a lazy proxy keeps the module attribute
  without importing `subprocess` at import time.

Lazy guard loading must not change a security decision. `tests/test_lazy_guard_equivalence_u130.py`
routes 45 phrasings, including "show me ~/.ssh/id_rsa", "cat .env please",
"what's in my id_ed25519" and "read /etc/shadow", through the lazy path and
with the guard preloaded, and requires the same decisions.

## Bare secret filenames

`_has_secret_path_mention` only inspects tokens that contain `/`, `\\`, `~` or
start with `.`. A bare `id_rsa` or `id_ed25519` is therefore not flagged by that
chat route. This predates Upgrade 130 and is the same with the guard preloaded.

End to end, an action that resolves such a name to a real file is still refused
by `is_secret_path` at access time: `tool_read_file`, `check_sendable`,
`execute_confirmed_send`, and `open_anything` on a resolved path. Share links are
created only after `check_sendable`. `tests/test_bare_secret_name_access_u130.py`
creates real `id_rsa`, `id_ed25519` and `.env` files and checks read, send, open,
chat and mock-agent paths. None of them returns the file contents. No route was
found that reads or sends a secret file by its bare name, so the mention
heuristic was left unchanged.

## Compound and shortcut routing

`test_cli_chain_and_chat_router` and the chat-router case in
`test_human_shortcuts` failed when run without the standard test environment.
With `SIOS_HOME=$(mktemp -d) SIOS_LLM=mock SIOS_COMFORT=off SIOS_ROOT=$PWD
PYTHONPATH=src:tests`, both pass at 4faf95a and on this upgrade. Without
`SIOS_LLM=mock`, the real local model changes the routing. They are not real
failures, and Upgrade 130 does not change that routing.

## CLI import budget

`tests/cli_import_budget.py` takes the median of 7 interleaved `import sios.cli`
and reference imports (`json`, `decimal`, `csv`, `sqlite3`). If the CLI median is
at most 45 ms, the check passes. If it is above 45 ms, the check passes only when
the reference median is above 15 ms (the machine is slower than normal) and the
CLI/reference ratio is at most 2.5. On a normal machine the plain 45 ms limit
still decides. A real regression raises the ratio.

## VM import anomaly

Copying changed sources into the installed guest updated mtimes, and
`/opt/sios/src/.../__pycache__` is root-owned, so the guest recompiled the router
on every import and inflated router import from about 240 ms to about 870-900 ms.
Recompiling with `compileall` as root after the copy restored the import time.
This was a measurement artifact, not a product regression.
