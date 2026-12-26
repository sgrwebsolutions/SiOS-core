# ADR 0088: Breath Evolved Lazy-Loading, Graceful Disconnect Handling & Headless Chrome Reliability

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

The Breath Evolved Control Center drawer had grown to eleven tabs. Opening it (or pressing Refresh) eagerly fetched live data for almost every tab at once, which is wasteful on weak hardware. Browsers that cancelled a response mid-write could also produce noisy disconnect tracebacks from the local HTTP server, and Headless Chrome tests occasionally raced page navigation or clicked Verify before a backup run had finished.

## Decision

1. **Lazy tab loading (`src/sios/ui/web/control_center.js`):**
   - Added a `TAB_LOADERS` map. Opening the drawer loads only the currently active tab, and switching tabs loads only that tab's endpoints, and only while the drawer is open.
   - The drawer **Refresh** button reloads only the active tab (`refreshActiveTab`).
   - `runBackupNow` fetches `/api/backup/status` first when the lazy Backup tab has not yet supplied the default source folder, so a fast click still opens the confirmation modal.
   - Default Breath Evolved glass canvas and closed drawer are unchanged. Zero `innerHTML` on API data and zero external CDNs.

2. **Horizontal tab bar (`control_center.css`):**
   - The tab strip is a single horizontally scrollable row (`flex-wrap: nowrap`, `overflow-x: auto`) so desktop, tablet, and mobile keep a clean bar without page-level horizontal overflow.

3. **Graceful client disconnects (`src/sios/ui/web_shell.py`):**
   - Response body writes go through `_write_body`, which catches `BrokenPipeError`, `ConnectionResetError`, and `ConnectionAbortedError` and closes the connection quietly.
   - `_QuietThreadingHTTPServer.handle_error` suppresses tracebacks for those same disconnect errors and still reports real server errors.

4. **Headless Chrome CDP reliability (`tests/test_breath_live_panels.py`):**
   - Socket timeout and CDP target discovery deadline raised to 30s.
   - WebSocket reader reassembles fragmented frames, answers pings, ignores pongs, and reports a clean error on close frames.
   - Chrome starts in its own session; `_stop_chrome` closes the CDP socket and terminates the whole process group.
   - `Page.navigate` waits until the previously tagged document is gone and the requested URL has finished loading, confirmed by a second read, so tests no longer inspect the previous page.
   - The live-panels test now visits Privacy, Local Apps, and Ants & Power instead of expecting every tab to load when the drawer opens.

5. **Unified all-tabs smoke test (`tests/test_control_center_all_tabs.py`):**
   - Boots the live shell and, across 1440x900, 1024x768, and 390x844, opens the Control Center with Ctrl+K, clicks every tab, checks each tab activates with live non-error content, checks that opening and switching do not fetch unrelated tab endpoints, checks Refresh reloads only the active tab, checks Escape closes the drawer, and asserts 0 console errors, 0 page errors, and 0 horizontal overflow.

## Verification

- Targeted Control Center Chrome tests, `bash scripts/test.sh`, USB Maker `go test`, and `bash tools/e2e/run.sh`, run sequentially.
- Python 3.10 AST compatibility across `src/sios/`.
